"""在临时数据库和模拟接口上验证压缩策略，不依赖真实模型。"""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2

from test_subagents import Fixture, TestClient, app, llm, models, real_stream, store
from app import tools
from app.compaction import SUMMARY_PREFIX, SUMMARY_PROMPT, Snapshot, compactions, generate, retry_delay
from app.context_manager import Budget, ContextManager, compression_end
from app.session import SessionLog
from app.token_counter import TokenCounter, Usage, encode, estimate_text


class Counting(unittest.TestCase):
    def test_model_limits(self):
        conf = models.get_model("deepseek-flash").context
        policy = models.catalog.compaction
        self.assertEqual(Budget.calculate(conf, policy), Budget(256000, 195840, 217600, 32000, 850000))
        small = conf.model_copy(update=dict(context_window=64000, max_input_tokens=45000))
        self.assertEqual(Budget.calculate(small, policy).compact, 45000)
        self.assertEqual(Budget.calculate(small, policy).hard, 45000)
        self.assertEqual(estimate_text("字a🙂"), 2)
        self.assertIsNone(Usage.read(dict(prompt_tokens=-1, completion_tokens=1)))

    def test_cache_hit_fields(self):
        counts = dict(prompt_tokens=100, completion_tokens=50)
        self.assertEqual(Usage.read(counts), Usage(100, 50))
        details = SimpleNamespace(cached_tokens=75)
        self.assertEqual(Usage.read(SimpleNamespace(**counts, prompt_tokens_details=details)), Usage(100, 50, 75))
        self.assertEqual(Usage.read(dict(**counts, prompt_tokens_details={"cached_tokens": 100})), Usage(100, 50, 100))
        self.assertEqual(Usage.read(dict(**counts, prompt_cache_hit_tokens=0)), Usage(100, 50, 0))
        for invalid in (-1, 101, True, "12"):
            self.assertEqual(Usage.read(dict(**counts, prompt_cache_hit_tokens=invalid)), Usage(100, 50))

    def test_calibration_requires_exact_prefix(self):
        counter = TokenCounter()
        prompt = [{"role": "user", "content": "测试"}]
        base = counter.measure("模型", [], prompt, ["current_task"])
        counter.calibrate(base, Usage(888, 300))
        self.assertEqual(counter.measure("模型", [], prompt, ["history"]).tokens, 888)
        extra = prompt + [{"role": "assistant", "content": "下一条"}]
        raw = TokenCounter().measure("模型", [], extra, ["history", "history"])
        result = counter.measure("模型", [], extra, ["history", "history"])
        self.assertEqual(result.tokens, 888 + raw.tokens - base.tokens)
        self.assertEqual(result.tokens, sum(result.breakdown.values()))
        for scope, schemas, text in [("切换", [], "测试"), ("模型", [{}], "测试"), ("模型", [], "更改")]:
            self.assertLess(counter.measure(scope, schemas, [{"role": "user", "content": text}], ["history"]).tokens, 888)


class History(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.create_session(1, "chat")
        self.addAsyncCleanup(compactions.cancel)
        self.summary = self.enterContext(patch.object(llm, "summarize_history",
                                                      AsyncMock(return_value=("第一版摘要", Usage(700, 10)))))
        self.log = SessionLog("chat")
        for text in ["早期" + "旧" * 800, "最近" + "近" * 200]:
            await self.log.append("user_message", content=text)
            await self.log.append("agent_start")
            await self.log.append("tool_call", call_id="x", name="读取", arguments={}, reasoning_content="内部内容")
            await self.log.append("tool_result", call_id="x", name="读取", output="完整结果" + text[:2])
            await self.log.append("text_delta", content="已完成")
            await self.log.append("agent_end")
        await self.log.append("user_message", content="当前任务")
        await self.log.append("agent_start")

    async def context(self, log=None, *, compact=500):
        ctx = ContextManager(log or self.log, None, None, "提示", [{"name": "读取"}])
        await ctx.load()
        ctx.budget = Budget(600, 300, compact, 100, 5000)
        return ctx

    async def test_explicit_skill_survives_compaction_without_double_counting(self):
        ctx = await self.context()
        await ctx.load({"检查": SimpleNamespace(version="一")})
        body = "本轮私有指令" * 120
        await self.log.append("skill_start", name="检查", call_id="manual")
        await self.log.append("skill_end", name="检查", call_id="manual", failed=False, skill_body=body)
        messages, count = await ctx.prepare_request()
        self.assertIn("第一版摘要", messages[1]["content"])
        self.assertEqual(messages[0]["content"], "提示")
        self.assertTrue(messages[-1]["content"].startswith("当前任务"))
        self.assertEqual(messages[-1]["content"].count(body), 1)
        self.assertEqual(count.tokens, sum(count.breakdown.values()))
        self.assertGreaterEqual(count.breakdown["skills"], estimate_text(body))
        self.assertEqual(ctx.build()[0], messages)
        self.assertNotIn(body, json.dumps(self.summary.await_args.args[0], ensure_ascii=False))
        self.assertEqual(self.log.events[-4].payload["content"], "当前任务")

    async def test_delayed_application_and_restart(self):
        ctx = await self.context(compact=1400)
        before, count = await ctx.prepare_request()
        self.assertGreater(count.tokens, ctx.budget.precompact)
        self.assertEqual(compression_end(ctx.view, 100, ctx.schemas, ctx.model, ctx.effort), 6)
        await ctx.pending
        self.assertIsNotNone(await store.latest_summary(self.log.scope, "ready"))
        self.assertIsNone(await store.latest_summary(self.log.scope, "applied"))
        self.assertEqual((await ctx.prepare_request())[0], before)
        messages = self.summary.await_args.args[0]
        self.assertEqual(messages[-1], {"role": "user", "content": SUMMARY_PROMPT})
        self.assertEqual([m["content"] for m in messages if m["role"] == "tool"], ["完整结果早期"])
        # 仅检查实际历史，摘要提示词本身也会出现“当前任务”一词。
        for private in ("内部内容", "最近", "当前任务"):
            self.assertNotIn(private, json.dumps(messages[:-1], ensure_ascii=False))

        body = "技能正文" * 300
        await self.log.append("tool_call", call_id="x", name="load_skill", arguments={"name": "检查"})
        await self.log.append("tool_result", call_id="x", name="load_skill", output="已加载", skill_body=body)
        events = await store.load_events("chat")
        restarted = await self.context(SessionLog("chat", events), compact=1400)
        await restarted.load({"检查": SimpleNamespace(version="一")})
        after, count = await restarted.prepare_request()
        self.assertIn("第一版摘要", after[1]["content"])
        self.assertTrue(after[2]["content"].startswith("最近"))
        self.assertEqual([m["content"] for m in after if m["role"] == "tool"], ["完整结果最近", body])
        self.assertGreater(count.breakdown["skills"], 800)
        self.assertEqual(after[-3]["content"], "当前任务")
        self.assertGreater(count.tokens, restarted.budget.window)
        self.assertEqual(events, await store.load_events("chat"))
        self.assertEqual(self.summary.await_count, 1)
        self.assertIsNotNone(await store.latest_summary(self.log.scope, "applied"))

    async def test_wait_for_inflight_and_recursive_summary(self):
        release = asyncio.Event()
        started = asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return "候选摘要", None

        self.summary.side_effect = delayed
        ctx = await self.context(compact=1400)
        await ctx.prepare_request()
        await asyncio.wait_for(started.wait(), 2)
        await self.log.append("text_delta", content="正在执行" * 250)
        waiting = asyncio.create_task(ctx.prepare_request())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        release.set()
        self.assertIn("候选摘要", (await waiting)[0][1]["content"])
        self.assertEqual(self.summary.await_count, 1)

        await self.log.append("agent_end")
        await self.log.append("user_message", content="继续")
        self.summary.side_effect = None
        self.summary.return_value = "第二版摘要", None
        next_ctx = await self.context()
        result, _ = await next_ctx.prepare_request()
        self.assertIn("第二版摘要", result[1]["content"])
        transcript = json.dumps(self.summary.await_args.args[0][:-1], ensure_ascii=False)
        self.assertIn("候选摘要", transcript)
        self.assertIn("完整结果最近", transcript)
        self.assertNotIn("早期", transcript)
        self.assertNotIn("正在执行", transcript)
        self.assertEqual(result[-1]["content"], "继续")
        self.assertEqual(next_ctx.previous["parent_summary_id"], ctx.previous["id"])

    async def test_stale_candidate_replaced_and_applied_invalidated(self):
        ctx = await self.context(compact=1400)
        await ctx.prepare_request()
        await ctx.pending
        self.log.events[0].payload["content"] += "改变"
        self.summary.return_value = "新版", None
        ctx = await self.context()
        messages, _ = await ctx.prepare_request()
        self.assertIn("新版", messages[1]["content"])
        self.assertEqual(self.summary.await_count, 2)
        self.log.events[0].payload["content"] = "再改"
        restored = await self.context()
        self.assertIsNone(restored.previous)
        self.assertEqual(restored.build()[0][1]["content"], "再改")

    async def test_failure_is_bounded_and_hard_limit_stops(self):
        self.summary.side_effect = TimeoutError()
        ctx = await self.context()
        with self.assertLogs("app", level="WARNING"):
            messages, count = await ctx.prepare_request()
            await ctx.prepare_request()
        self.assertTrue(messages[1]["content"].startswith("早期"))
        self.assertGreater(count.tokens, ctx.budget.window)
        self.assertEqual(self.summary.await_count, 2)
        with self.assertRaises(llm.TurnError):
            await ctx.check_tools(4999, [llm.ToolCall("x", "读取", {})])
        await self.log.append("text_delta", content="超" * 8000)
        with self.assertRaisesRegex(llm.TurnError, "安全容量"):
            await ctx.prepare_request()
        self.assertIsNone(await store.latest_summary(self.log.scope, "applied"))

    async def test_tool_budget_waits_for_savings_before_execution(self):
        ctx = await self.context()
        ctx.budget = Budget(600, 300, 500, 100, 4500)
        await ctx.check_tools(ctx.build()[1].tokens, [llm.ToolCall("x", "读取", {})])
        self.assertIsNotNone(ctx.previous)
        self.assertEqual(self.summary.await_count, 1)
        with self.assertRaises(llm.TurnError):
            await ctx.check_tools(800, [llm.ToolCall("x", "读取", {})])

    async def test_whole_turn_overflow_and_temporary_summary(self):
        log = SessionLog("child", self.log.events[:12], child=True)
        log.scope = ("chat", "child")
        await log.append("user_message", content="再一次" + "近" * 200)
        await log.append("agent_end")
        await log.append("user_message", content="进行中")
        ctx = await self.context(log)
        self.assertEqual(compression_end(ctx.view, 350, ctx.schemas, ctx.model, ctx.effort), 6)
        self.assertEqual(compression_end(ctx.view, 100, ctx.schemas, ctx.model, ctx.effort), 12)
        messages, _ = await ctx.prepare_request()
        self.assertIn("第一版摘要", messages[1]["content"])
        self.assertIsNone(await store.latest_summary(log.scope, "applied"))
        self.assertIsNone(await store.latest_summary(log.scope, "ready"))

    async def test_cancel_isolation_and_delete(self):
        block = asyncio.Event()

        async def slow(*args, **kwargs):
            await block.wait()
            return "摘要", None

        self.summary.side_effect = slow
        parent = await self.context()
        child_log = SessionLog("child", self.log.events, child=True)
        child_log.scope = ("chat", "child")
        child = await self.context(child_log)
        parent.start_summary()
        child.start_summary()
        await compactions.cancel(*child_log.scope)
        self.assertTrue(child.pending.cancelled())
        self.assertFalse(parent.pending.cancelled())
        block.set()
        await parent.pending
        self.assertIsNone(await store.latest_summary(child_log.scope, "ready"))
        self.assertIsNotNone(await store.latest_summary(self.log.scope, "ready"))
        await store.delete_session("chat")
        self.assertIsNone(await store.latest_summary(self.log.scope, "ready"))
        self.assertFalse(compactions.jobs)


class SummaryProtocol(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(compactions.cancel)
        self.create = AsyncMock(return_value=self.response("交接摘要"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.enterContext(patch.object(llm.client, "with_options", return_value=client))

    @staticmethod
    def response(text, finish="stop", **fields):
        message = SimpleNamespace(content=text, **fields)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)])

    async def context(self, effort="max"):
        log = SessionLog("测试角色", child=True)
        log.scope = ("测试会话", log.session_id)
        model = "deepseek-v4-pro"
        log.context_scope = llm.context_scope(model)
        await log.append("user_message", content="早期任务" * 150)
        await log.append("tool_call", call_id="id", name="probe", arguments={"页码": 1},
                         reasoning_content="同源字段")
        await log.append("tool_result", call_id="id", name="probe", output="工具结果")
        log.context_scope = llm.context_scope("deepseek-flash")
        log.final_reasoning = "其他来源的字段"
        await log.append("text_delta", content="任务完成")
        await log.append("agent_end")
        await log.append("user_message", content="受保护的近期历史")
        await log.append("agent_end")
        await log.append("user_message", content="当前问题")
        schemas = [{"type": "function", "function": {"name": name}} for name in ("probe", "add")]
        ctx = ContextManager(log, model, effort, "原系统提示词", schemas)
        await ctx.load()
        ctx.budget = Budget(400, 250, 300, 50, 5000)
        return ctx

    async def test_matches_main_request_and_freezes_tools(self):
        async def chunks():
            yield SimpleNamespace(choices=[])

        for effort in ("max", "off"):
            with self.subTest(effort=effort):
                ctx = await self.context(effort)
                messages, _ = ctx.build()
                with patch.object(llm.client.chat.completions, "create", AsyncMock(return_value=chunks())) as create:
                    async for _ in real_stream(messages, ctx.schemas, model=ctx.model, reasoning_effort=effort):
                        pass
                main = json.loads(json.dumps(create.await_args.kwargs))
                ctx.start_summary()
                ctx.schemas[0]["function"]["name"] = "热更新"
                await ctx.pending
                params = self.create.await_args.kwargs
                for key in ("model", "tools", "extra_body", "reasoning_effort"):
                    self.assertEqual(params.get(key), main.get(key))
                self.assertEqual(params["messages"][:-1], main["messages"][:-2])
                self.assertEqual(params["messages"][-1], {"role": "user", "content": SUMMARY_PROMPT})
                self.assertEqual(params["messages"][2].get("reasoning_content"),
                                 "同源字段" if effort == "max" else None)
                self.assertNotIn("其他来源的字段", json.dumps(params, ensure_ascii=False))
                self.assertFalse(params["stream"])
                self.assertEqual(params["max_tokens"], 8000)
                for key in ("tool_choice", "purpose", "extra_headers", "stream_options"):
                    self.assertNotIn(key, params)

    async def test_mixed_response_keeps_only_text(self):
        for finish in ("stop", "tool_calls", "function_call"):
            with self.subTest(finish=finish):
                self.create.reset_mock()
                self.create.return_value = self.response(
                    "  ## 进展\n已验证缓存  ", finish, tool_calls=[{"id": "call"}],
                    function_call={"name": "probe"}, reasoning_content="应丢弃的思考",
                )
                ctx = await self.context()
                with patch.object(tools, "execute", AsyncMock()) as execute:
                    await ctx.prepare_request()
                execute.assert_not_awaited()
                self.create.assert_awaited_once()
                self.assertEqual(ctx.previous["summary"], "## 进展\n已验证缓存")

    async def test_tool_only_falls_back_once(self):
        self.create.side_effect = [
            self.response(None, "tool_calls", tool_calls=[{"id": "call"}]),
            self.response("降级后摘要"),
        ]
        ctx = await self.context()
        with patch.object(tools, "execute", AsyncMock()) as execute, self.assertLogs("app", level="WARNING"):
            messages, _ = await ctx.prepare_request()
        execute.assert_not_awaited()
        self.assertIn("降级后摘要", messages[1]["content"])
        self.assertEqual(self.create.await_count, 2)
        fallback = self.create.await_args.kwargs
        self.assertNotIn("tools", fallback)
        self.assertEqual(fallback["reasoning_effort"], "max")
        self.assertTrue(fallback["messages"][0]["content"].startswith(SUMMARY_PROMPT))
        self.assertNotIn("reasoning_content", json.dumps(fallback))

    async def test_invalid_summary_retries_without_tools(self):
        for bad in (self.response("截断", "length"), self.response(None, reasoning_content="仅思考"),
                    self.response("  "), SimpleNamespace(choices=[]), self.response("冗长" * 1200)):
            self.create.reset_mock()
            self.create.side_effect = [bad, self.response("精简版")]
            ctx = await self.context()
            with self.assertLogs("app", level="WARNING"):
                await ctx.prepare_request()
            self.assertEqual(ctx.previous["summary"], "精简版")
            self.assertEqual(self.create.await_count, 2)
            self.assertNotIn("tools", self.create.await_args.kwargs)
            self.assertIn("进一步精简", self.create.await_args.kwargs["messages"][0]["content"])

    async def test_framed_summary_must_save_at_least_one_estimated_token(self):
        ctx = await self.context()
        end = ctx.view.blocks[0].end_seq
        with self.assertRaises(ValueError):
            ctx.view.prefix_until(end + 1)
        snapshot = Snapshot.capture(ctx.log.scope, ctx.history, None, end, ctx.model, True,
                                    view=ctx.view, schemas=ctx.schemas, effort=ctx.effort)
        size = len(encode([{"role": "user", "content": SUMMARY_PREFIX + "交接摘要"}]))
        tokens = (size + 3) // 4
        with self.assertRaises(llm.InvalidSummary):
            await generate(replace(snapshot, original_tokens=tokens))
        result = await generate(replace(snapshot, original_tokens=tokens + 1))
        self.assertEqual(result["summary"], "交接摘要")

    @staticmethod
    def http_error(status, headers=None):
        request = httpx2.Request("POST", "https://example.invalid/chat/completions")
        response = httpx2.Response(status, request=request, headers=headers)
        return llm.APIStatusError("模拟异常", response=response, body=None)

    async def test_transient_error_replays_frozen_request(self):
        for error in (TimeoutError(), llm.APIConnectionError(request=httpx2.Request("POST", "https://example.invalid")),
                      self.http_error(503), self.http_error(429, {"Retry-After": "3"})):
            self.create.reset_mock()
            self.create.side_effect = [error, self.response("重试成功")]
            ctx = await self.context()
            with self.assertLogs("app", level="WARNING"), patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
                ctx.start_summary()
                await asyncio.gather(ctx.pending, return_exceptions=True)
                self.create.assert_awaited_once()
                ctx.schemas[0]["function"]["name"] = "工具已更新"
                await ctx.prepare_request()
                if getattr(error, "status_code", None) == 429:
                    sleep.assert_awaited_once_with(3)
                else:
                    sleep.assert_not_awaited()
            self.assertEqual(self.create.await_count, 2)
            self.assertEqual(self.create.await_args_list[0], self.create.await_args_list[1])
            self.assertEqual(ctx.previous["summary"], "重试成功")

    async def test_no_retry_for_permanent_errors(self):
        for error in (self.http_error(401), self.http_error(402), self.http_error(403)):
            self.create.reset_mock()
            self.create.side_effect = error
            ctx = await self.context()
            original = ctx.build()[0]
            with self.assertLogs("app", level="WARNING"):
                for _ in range(2):
                    self.assertEqual((await ctx.prepare_request())[0], original)
            self.create.assert_awaited_once()
            self.assertIsNone(ctx.previous)

    async def test_cancel_during_rate_limit_delay(self):
        self.assertEqual(retry_delay(self.http_error(429)), 1)
        with patch("app.compaction.time.time", return_value=10):
            error = self.http_error(429, {"Retry-After": "Thu, 01 Jan 1970 00:00:15 GMT"})
            self.assertEqual(retry_delay(error), 5)
        self.create.side_effect = self.http_error(429)
        ctx = await self.context()
        waiting = asyncio.Event()

        async def wait_for_cancel(delay):
            waiting.set()
            await asyncio.Event().wait()

        with self.assertLogs("app", level="WARNING"), patch("asyncio.sleep", wait_for_cancel):
            task = asyncio.create_task(ctx.prepare_request())
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.create.assert_awaited_once()
        self.assertIsNone(ctx.previous)

    async def test_different_failures_share_one_retry(self):
        self.create.side_effect = [self.response("部分输出", "length"), self.http_error(503)]
        ctx = await self.context()
        original = ctx.build()[0]
        with self.assertLogs("app", level="WARNING"):
            for _ in range(2):
                self.assertEqual((await ctx.prepare_request())[0], original)
        self.assertEqual(self.create.await_count, 2)
        self.assertIsNone(ctx.previous)

    async def test_explicit_other_model_never_receives_private_prefix(self):
        ctx = await self.context()
        with patch.object(models.catalog.compaction, "summary_model", "deepseek-flash"):
            await ctx.prepare_request()
        params = self.create.await_args.kwargs
        self.assertEqual(params["model"], "deepseek-flash")
        self.assertNotIn("tools", params)
        for hidden in ("同源字段", "其他来源的字段", "原系统提示词", "当前问题", "受保护的近期历史"):
            self.assertNotIn(hidden, json.dumps(params, ensure_ascii=False))


class Streaming(Fixture, unittest.TestCase):
    def test_compaction_through_chat_api(self):
        self.configure()
        requests = []
        schemas_seen = []
        old_answer = "第一轮原文" * 1400

        async def stream(messages, schemas, **kwargs):
            requests.append(messages)
            schemas_seen.append(schemas)
            yield llm.LLMChunk(text=old_answer if len(requests) == 1 else "已处理")
            yield llm.LLMChunk(finish="stop")

        create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="第一轮交接"), finish_reason="stop")]))
        summary_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with TestClient(app) as client, patch.object(llm, "stream_completion", stream), \
                patch.object(llm.client, "with_options", return_value=summary_client), \
                patch.object(Budget, "calculate", return_value=Budget(5000, 3600, 4000, 200, 30000)):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            for content in ["起点", "保留这一轮", "继续"]:
                response = client.post("/api/chat", json={"session_id": sid, "content": content})
                self.assertNotIn('"type":"error"', response.text)
                self.assertNotIn("第一轮交接", response.text)
            self.assertEqual(len(requests), 3)
            self.assertEqual(requests[1][-2]["content"], old_answer)
            self.assertIn("第一轮交接", requests[2][1]["content"])
            self.assertEqual([m["content"] for m in requests[2][2:]], ["保留这一轮", "已处理", "继续"])
            self.assertEqual(create.await_count, 1)
            params = create.await_args.kwargs
            self.assertTrue(schemas_seen[1])
            self.assertEqual(params["tools"], schemas_seen[1])
            self.assertEqual(params["max_tokens"], 8000)
            self.assertEqual(params["messages"][:-1], requests[1][:-1])
            self.assertEqual(params["messages"][-1], {"role": "user", "content": SUMMARY_PROMPT})
            history = client.get(f"/api/sessions/{sid}/events")
            self.assertIn(old_answer, history.text)
            self.assertNotIn("第一轮交接", history.text)

    def test_usage_after_finish_and_private_calibration(self):
        self.configure()
        requests = []

        async def chunks():
            delta = SimpleNamespace(content="已完成", tool_calls=[])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason="stop")])
            yield SimpleNamespace(choices=[], usage={"prompt_tokens": 50000, "completion_tokens": 80,
                                                     "prompt_cache_hit_tokens": 48000})

        async def create(**kwargs):
            requests.append(kwargs)
            return chunks()

        with TestClient(app) as client, patch.object(llm, "stream_completion", real_stream), \
                patch.object(llm.client.chat.completions, "create", create):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            for content in ["开始", "继续"]:
                response = client.post("/api/chat", json={"session_id": sid, "content": content})
                self.assertNotIn("token_anchor", response.text)
                frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                usage = [e["payload"] for e in frames if e["type"] == "context_usage"]
                self.assertTrue(usage[0]["estimated"])
                self.assertIsNone(usage[0]["cache_hit_tokens"])
                self.assertFalse(usage[1]["estimated"])
                self.assertEqual(usage[1]["prompt_tokens"], 50000)
                self.assertEqual(usage[1]["cache_hit_tokens"], 48000)
                self.assertEqual(usage[1]["used_tokens"], 50080)
                self.assertEqual(sum(usage[1]["breakdown"].values()), 50080)
            self.assertTrue(50000 < usage[0]["used_tokens"] < 50080)
            self.assertTrue(requests[0]["stream_options"]["include_usage"])
            history = client.get(f"/api/sessions/{sid}/events")
            self.assertNotIn("fingerprint", history.text)
            self.assertEqual([e["payload"] for e in history.json() if e["type"] == "context_usage"][-2:], usage)
