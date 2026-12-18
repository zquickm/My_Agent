"""离线测试使用临时目录、真实数据库和模拟模型，不读取用户对话或调用外部接口。"""

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
from fastapi import HTTPException
import httpx2
from fastapi.testclient import TestClient

with patch.dict(os.environ, LLM_API_KEY="offline-test"):
    from app import llm, loop, models, plugins, store
    from app.agent_manager import AgentManager
    from app.main import app
    from app.memory import profile, project
    from app.session import SessionLog, to_llm_messages


async def ten_tool_steps(messages, schemas, *, model=None, reasoning_effort=None):
    """连续发起十轮工具调用，再给出最终回答。"""
    step = sum(m["role"] == "tool" for m in messages)
    if step < 10:
        call = llm.ToolCall(f"step_{step}", "text_stats", {"text": str(step)})
        yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
        return
    yield llm.LLMChunk(text="已完成十轮")
    yield llm.LLMChunk(finish="stop")


async def fake(messages, schemas, *, model=None, reasoning_effort=None):
    """模拟主智能体依次创建、等待、汇总，子智能体只接收本会话内容。"""
    last = messages[-1]
    if not any(s["function"]["name"] == "spawn_agent" for s in schemas):
        if last["content"] == "阻塞":
            await asyncio.Event().wait()
        if last["content"] == "违规调用":
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("x", "spawn_agent", {})])
            return
        text = "|".join(m["content"] for m in messages if m["role"] == "user")
        yield llm.LLMChunk(text=f"{model}/{messages[0]['content'].splitlines()[0]}/{text}")
    elif last["role"] == "user":
        if last["content"] == "并行后忘记等待":
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                llm.ToolCall(key, "spawn_agent", {"role": "explorer", "task": task})
                for key, task in [("one", "材料甲"), ("two", "材料乙")]
            ])
            return
        if last["content"] == "普通调用":
            call = llm.ToolCall("a", "text_stats", {"text": "abc"})
        elif last["content"] == "懒加载":
            call = llm.ToolCall("a", "load_skill", {"name": "text-summary"})
        else:
            call = llm.ToolCall("a", "spawn_agent", {"role": "explorer", "task": "只看这段"})
        yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
        return
    elif last["tool_call_id"] == "two":
        yield llm.LLMChunk(text="不应展示的提前回答")
    elif last["tool_call_id"].startswith("call_"):
        yield llm.LLMChunk(text="汇总：" + "、".join(json.loads(m["content"])["answer"] for m in messages[-2:]))
    elif last["tool_call_id"] == "a" and "agent_id" in last["content"]:
        child = json.loads(last["content"])["agent_id"]
        yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("b", "wait_agent", {"agent_id": child})])
        return
    else:
        yield llm.LLMChunk(text="汇总：" + last["content"])
    yield llm.LLMChunk(finish="stop")


class Fixture:
    def configure(self):
        self.enterContext(patch.dict(models.catalog.models, {
            f"local-{i}": models.ModelConfig(name="测试") for i in (1, 2)
        }))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        roles = base / "agents"
        self.path = roles / "explorer" / "AGENT.md"
        self.path.parent.mkdir(parents=True)
        self.write_role("1")
        self.general = roles / "general-purpose" / "AGENT.md"
        self.general.parent.mkdir()
        self.general.write_text(
            '---\nname: general-purpose\ndescription: 通用\nversion: "1"\n---\n通用提示',
            encoding="utf-8",
        )
        for module, key, value in (
            (project, "BASE", base / "projects"),
            (profile, "DIRECTORY", base / "memory"),
            (store, "DEFAULT_PROJECT", base),
            (store, "DB_PATH", base / "offline.db"),
            (plugins, "AGENT_DIR", roles),
            (llm, "stream_completion", fake),
            (llm, "summarize_title", AsyncMock(return_value="测试")),
        ):
            monkey = patch.object(module, key, value)
            monkey.start()
            self.addCleanup(monkey.stop)
        self.addCleanup(plugins.close_plugins)

    def write_role(self, version):
        self.path.write_text(
            f'---\nname: explorer\ndescription: 分析\nversion: "{version}"\nmodel: local-{version}\n---\n提示{version}',
            encoding="utf-8",
        )


class Runtime(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.create_session(1, "chat")
        await plugins.refresh_tools()
        self.m = AgentManager("chat", limit=2)
        self.addAsyncCleanup(self.m.close)

    async def spawn(self, task):
        return json.loads(await self.m.call("spawn_agent", {"role": "explorer", "task": task}))

    async def control(self, name, child, **extra):
        return json.loads(await self.m.call(name, {"agent_id": child, **extra}))

    async def test_parent_and_child_can_exceed_eight_tool_steps(self):
        log = SessionLog("chat")
        await log.append("user_message", content="连续统计")
        with patch.object(llm, "stream_completion", ten_tool_steps):
            async for _ in loop.run_turn(log, manager=self.m):
                pass
            results = [e for e in log.events if e.type == "tool_result"]
            self.assertEqual(len(results), 10)
            self.assertTrue(all(not e.payload["failed"] for e in results))
            self.assertEqual(log.events[-1].payload["content"], "已完成十轮")
            child = (await self.spawn("连续统计"))["agent_id"]
            result = await self.control("wait_agent", child)
            self.assertEqual(result["answer"], "已完成十轮")

    async def test_explicit_tool_step_limit(self):
        log = SessionLog("chat")
        await log.append("user_message", content="连续统计")
        with patch.object(llm, "stream_completion", ten_tool_steps), patch.object(loop, "MAX_TOOL_STEPS", 2):
            with self.assertRaisesRegex(RuntimeError, "已达到本轮工具调用上限"):
                async for _ in loop.run_turn(log, manager=self.m):
                    pass
        self.assertEqual(sum(e.type == "tool_result" for e in log.events), 2)

    async def test_child_error_and_private_context(self):
        with patch.object(llm, "stream_completion", ten_tool_steps), patch.object(loop, "MAX_TOOL_STEPS", 1):
            with self.assertLogs("app.agent_manager", level="ERROR"):
                child = (await self.spawn("统计"))["agent_id"]
                result = await self.control("wait_agent", child)
                self.assertIn("上限（1 轮）", result["message"])

        async def reply(messages, schemas, *, model=None, reasoning_effort=None):
            yield llm.LLMChunk(text="正常回答", finish="stop", reasoning_content="内部标记")

        log = SessionLog("chat")
        await log.append("user_message", content="历史")
        with patch.object(llm, "stream_completion", reply):
            async for _ in loop.run_turn(log):
                pass
            await log.append("agent_end")
            launch = json.loads(await self.m.call("spawn_agent", {"task": "分支", "mode": "fork"}))
            child = launch["agent_id"]
            result = await self.control("wait_agent", child)
            self.assertNotIn("内部标记", str(result))
            _, history = await store.load_child("chat", child)
            messages = to_llm_messages(history)
            self.assertEqual([m.get("reasoning_content") for m in messages if m["role"] == "assistant"],
                             ["内部标记", "内部标记"])
            self.assertNotIn("内部标记", str([e.model_dump() for e in history]))

    async def test_parallel_limit_interrupt_and_close(self):
        a = (await self.spawn("阻塞"))["agent_id"]
        b = (await self.spawn("阻塞"))["agent_id"]
        await asyncio.sleep(0)
        self.assertEqual((await self.spawn("超限"))["status"], "error")
        self.assertEqual((await self.control("send_message", a, message="抢占"))["status"], "error")
        self.assertEqual((await self.control("interrupt_agent", a))["status"], "interrupted")
        with self.assertRaises(ValueError):
            await store.load_child("chat", a)
        job = self.m.jobs[b]
        await self.m.close()
        self.assertTrue(job.cancelled())

    async def test_isolated_and_followup_after_reload(self):
        a = (await self.spawn("甲"))["agent_id"]
        b = (await self.spawn("乙"))["agent_id"]
        self.assertEqual((await self.control("wait_agent", a))["answer"], "local-1/提示1/甲")
        self.assertEqual((await self.control("wait_agent", b))["answer"], "local-1/提示1/乙")
        await self.m.close()
        self.write_role("2")
        await plugins.refresh_tools({self.path})
        self.m = AgentManager("chat")
        self.addAsyncCleanup(self.m.close)
        await self.control("send_message", a, message="丙")
        self.assertEqual((await self.control("wait_agent", a))["answer"], "local-2/提示2/甲|丙")
        other = AgentManager("other")
        self.addAsyncCleanup(other.close)
        result = await other.call("send_message", {"agent_id": a, "message": "越界"})
        self.assertEqual(json.loads(result)["status"], "error")
        self.assertEqual(await store.load_events("chat"), [])
        await store.delete_session("chat")
        with self.assertRaises(ValueError):
            await store.load_child("chat", a)

    async def test_shipped_roles_and_root(self):
        with patch.object(plugins, "AGENT_DIR", Path(__file__).resolve().parent / "agents"):
            await plugins.refresh_tools()
            manager = AgentManager("chat")
            self.addAsyncCleanup(manager.close)
            self.assertEqual(set(manager.roles), {"explorer", "worker", "general-purpose"})
            self.assertIs(manager.roles["general-purpose"], plugins.get("agent", "general-purpose"))
            fields = manager.schemas()[0]["function"]["parameters"]["properties"]
            self.assertEqual(fields["mode"]["enum"], ["spawn", "fork"])
            self.assertNotIn("fork", fields["role"]["enum"])
            self.assertIsNotNone(plugins.get("agent", "default"))
            self.assertEqual(len(manager.schemas()), 4)
            launch = await manager.call("spawn_agent", {"role": "worker", "task": "整理内容"})
            child = json.loads(launch)["agent_id"]
            result = json.loads(await manager.call("wait_agent", {"agent_id": child}))
            self.assertIn("整理内容", result["answer"])
            self.assertEqual(result["status"], "completed")

    async def test_general_reload_and_removal(self):
        self.general.write_text(
            '---\nname: general-purpose\ndescription: 通用\nversion: "2"\n---\n新提示',
            encoding="utf-8",
        )
        await plugins.refresh_tools({self.general})
        manager = AgentManager("chat")
        self.addAsyncCleanup(manager.close)
        target = json.loads(await manager.call("spawn_agent", {"task": "总结"}))
        self.assertEqual((target["role"], target["mode"]), ("general-purpose", "spawn"))
        result = await manager.call("wait_agent", {"agent_id": target["agent_id"]})
        self.assertIn("新提示", result)
        self.general.unlink()
        await plugins.refresh_tools({self.general})
        params = AgentManager("chat").schemas()[0]["function"]["parameters"]
        self.assertIn("role", params["required"])
        self.assertNotIn("default", params["properties"]["role"])

    async def test_fork_resume_and_reject_old_role(self):
        parent = SessionLog("chat")
        await parent.append("user_message", content="原文")
        launch = json.loads(await self.m.call("spawn_agent", {"role": "explorer", "mode": "fork", "task": "分析"}))
        child = launch["agent_id"]
        self.assertEqual((await self.control("wait_agent", child))["answer"], "local-1/提示1/原文|分析")
        await parent.append("user_message", content="后续父消息")
        await self.control("send_message", child, message="继续")
        self.assertEqual((await self.control("wait_agent", child))["answer"], "local-1/提示1/原文|分析|继续")
        invalid = json.loads(await self.m.call("spawn_agent", {"role": "fork", "task": "旧请求"}))
        self.assertEqual(invalid["status"], "error")

    async def test_timeout(self):
        self.m.timeout = 0.05
        child = (await self.spawn("阻塞"))["agent_id"]
        result = await self.control("wait_agent", child)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("0.05 秒", result["message"])

    async def test_live_interrupt_scoped_to_one_run(self):
        progress = []

        async def observe(event):
            progress.append(event)

        self.m.observer = observe
        current = await self.spawn("阻塞")
        other = await self.spawn("并行")
        await asyncio.sleep(0)
        child = current["agent_id"]
        self.assertFalse(self.m.interrupt(child, other["run_id"]))
        self.assertTrue(self.m.interrupt(child, current["run_id"]))
        self.assertEqual((await self.control("wait_agent", child))["status"], "interrupted")
        self.assertEqual((await self.control("wait_agent", other["agent_id"]))["status"], "completed")
        self.assertEqual({e.agent: e.payload["status"] for e in progress if e.type == "subagent_end"},
                         {child: "interrupted", other["agent_id"]: "completed"})

    async def test_child_result_is_final_while_publishing_end(self):
        ending = asyncio.Event()
        release = asyncio.Event()
        statuses = []

        async def observe(event):
            if event.type == "subagent_end":
                statuses.append(event.payload["status"])
                ending.set()
                await release.wait()

        self.m.observer = observe
        run = await self.spawn("已完成")
        child = run["agent_id"]
        try:
            await asyncio.wait_for(ending.wait(), timeout=5)
            accepted = self.m.interrupt(child, run["run_id"])
            self.m.cancel_children()
        finally:
            release.set()
        result = await self.control("interrupt_agent", child)
        self.assertFalse(accepted)
        self.assertEqual(statuses, ["completed"])
        self.assertEqual(result["status"], statuses[0])
        self.assertIn("已完成", result["answer"])

    async def test_forbidden_tool(self):
        with patch("app.tools.execute") as execute, self.assertLogs("app.agent_manager", level="ERROR"):
            child = (await self.spawn("违规调用"))["agent_id"]
            self.assertEqual((await self.control("wait_agent", child))["status"], "error")
            execute.assert_not_called()

    async def test_unknown_role_and_extra_fields(self):
        invalid = await self.m.call("spawn_agent", {"mode": "other", "task": "非法模式"})
        self.assertEqual(json.loads(invalid)["status"], "error")
        for args in ({"role": "default", "task": "递归"}, {"role": "explorer", "task": "测试", "tools": ["x"]}):
            self.assertEqual(json.loads(await self.m.call("spawn_agent", args))["status"], "error")

    async def test_bad_update_and_removal(self):
        self.path.write_text("无效文件", encoding="utf-8")
        with self.assertLogs("app.plugins", level="ERROR"):
            await plugins.refresh_tools({self.path})
        self.assertEqual(plugins.get("agent", "explorer").version, "1")
        self.path.unlink()
        await plugins.refresh_tools({self.path})
        self.assertIsNone(plugins.get("agent", "explorer"))

    async def test_stop_during_tool(self):
        """验证停止时等待已开始的同步工具完成，跳过后续工具，并保持落库与推送一致。"""
        from app.main import interrupt_agent, stream_turn

        entered = asyncio.Event()
        release = asyncio.Event()
        executed = []

        async def model(*args, **kwargs):
            yield llm.LLMChunk(text="部分回答")
            yield llm.LLMChunk(
                finish="tool_calls",
                tool_calls=[
                    llm.ToolCall(key, "text_stats", {"text": key})
                    for key in ("a", "b")
                ],
            )

        async def tool(name, arguments, **kwargs):
            executed.append(arguments["text"])
            entered.set()
            await release.wait()
            return "已完成"

        log = SessionLog("chat")
        await log.append("user_message", content="开始")

        async def collect():
            return [
                json.loads(frame[6:])
                async for frame in stream_turn(log, self.m, None)
            ]

        with patch.object(llm, "stream_completion", model), patch.object(loop.tools, "execute", tool):
            async with asyncio.timeout(5):
                reader = asyncio.create_task(collect())
                try:
                    await entered.wait()
                    with self.assertRaises(HTTPException) as mismatch:
                        await interrupt_agent("chat", "main", "旧轮次")
                    self.assertEqual(mismatch.exception.status_code, 409)
                    self.assertFalse(self.m.stopping)

                    first = await interrupt_agent("chat", "main", self.m.run_id)
                    second = await interrupt_agent("chat", "main", self.m.run_id)
                    self.assertEqual((first.status_code, second.status_code), (204, 204))
                    self.assertTrue(self.m.stopping)
                finally:
                    release.set()
                frames = await reader

        self.assertEqual(executed, ["a"])
        events = await store.load_events("chat")
        self.assertEqual(frames, [event.model_dump() for event in events[1:]])
        results = [event["payload"] for event in frames if event["type"] == "tool_result"]
        self.assertEqual(results[0]["output"], "已完成")
        self.assertEqual(results[1]["status"], "interrupted")
        self.assertTrue(results[1]["failed"])
        self.assertEqual(frames[-1]["type"], "agent_end")
        self.assertEqual(frames[-1]["payload"], {"status": "interrupted", "reason": "user"})


class Api(Fixture, unittest.TestCase):
    def test_stream_protocol_and_mixed_batch(self):
        self.configure()
        requests = []

        async def chunks(first):
            for fragment in ["内部", "标记"]:
                delta = SimpleNamespace(content=None, reasoning_content=fragment, tool_calls=[])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])
            calls = []
            if first:
                for i, (name, args) in enumerate([("load_skill", {"name": "project-overview"}),
                                                   ("list_directory", {"path": "."})]):
                    fn = SimpleNamespace(name=name, arguments=json.dumps(args))
                    calls.append(SimpleNamespace(index=i, id=str(i), function=fn))
            delta = SimpleNamespace(content="正在处理" if first else "完成", tool_calls=calls)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason="tool_calls" if first else "stop")])

        async def create(**kwargs):
            requests.append(kwargs["messages"])
            return chunks(len(requests) == 1)

        with TestClient(app) as client, patch.object(llm, "stream_completion", real_stream), \
                patch.object(llm.client.chat.completions, "create", create):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            for content in ["执行", "继续"]:
                response = client.post("/api/chat", json={"session_id": sid, "content": content})
                self.assertNotIn("内部标记", response.text)
                self.assertNotIn("reasoning_content", response.text)
            history = client.get(f"/api/sessions/{sid}/events")
            self.assertNotIn("内部标记", history.text)
            results = [e["payload"] for e in history.json() if e["type"] == "tool_result"]
            self.assertEqual([r["failed"] for r in results], [False, False])
            self.assertEqual(len(requests), 3)
            self.assertEqual(requests[1][-3]["reasoning_content"], "内部标记")
            self.assertEqual(len(requests[1][-3]["tool_calls"]), 2)
            self.assertEqual([m["reasoning_content"] for m in requests[2] if m["role"] == "assistant"],
                             ["内部标记", "内部标记"])

    def test_collect_missing_results(self):
        self.configure()
        with TestClient(app) as client:
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            response = client.post("/api/chat", json={"session_id": sid, "content": "并行后忘记等待"})
            self.assertNotIn("不应展示的提前回答", response.text)
            events = client.get(f"/api/sessions/{sid}/events").json()
            automatic = [e["payload"]["name"] for e in events if e["payload"].get("source") == "runtime"]
            self.assertEqual(automatic, ["wait_agent", "wait_agent"])
            output = "".join(e["payload"]["content"] for e in events if e["type"] == "text_delta")
            self.assertIn("材料甲", output)
            self.assertIn("材料乙", output)
            self.assertNotIn("提前回答", output)
            self.assertEqual(events[-1]["type"], "done")

    def test_stream_and_watch(self):
        import time
        self.configure()
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/agents").json()[0]["version"], "1")
            self.write_role("2")
            for _ in range(60):
                if client.get("/api/agents").json()[0]["version"] == "2":
                    break
                time.sleep(0.1)
            self.assertEqual(client.get("/api/agents").json()[0]["version"], "2")
            for content, expected in [
                ("主会话材料", "local-2/提示2/只看这段"), ("普通调用", "3"), ("懒加载", "先调用 text_stats"),
            ]:
                sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
                response = client.post("/api/chat", json={"session_id": sid, "content": content})
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(events[-1]["type"], "done")
                self.assertFalse(any(e["type"] == "error" for e in events), events)
                output = "".join(e["payload"]["content"] for e in events if e["type"] == "text_delta")
                self.assertIn(expected, output)
                self.assertNotIn("主会话材料", output)
                self.assertEqual(client.get(f"/api/sessions/{sid}/events").json(), events)
            self.assertEqual(len(client.get("/api/sessions").json()), 3)


real_stream = llm.stream_completion


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_auto_wait_and_model_context_are_distinct(self):
        messages = [
            {"role": "assistant", "content": "", "reasoning_content": "内部标记", "_context_scope": llm.context_scope(models.catalog.default_model),
             "tool_calls": [{"id": "spawn"}]},
            {"role": "tool", "tool_call_id": "spawn", "content": "已启动"},
            {"role": "assistant", "content": "", "_runtime": True, "tool_calls": [{"id": "auto"}]},
            {"role": "tool", "tool_call_id": "auto", "content": "已收取"},
        ]

        async def completed():
            delta = SimpleNamespace(content="汇总", tool_calls=[])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason="stop")])

        with patch.object(llm, "BASE_URL", "https://api.deepseek.com"), \
                patch.object(llm.client.chat.completions, "create", AsyncMock(return_value=completed())) as mock:
            async for _ in real_stream(messages, [{"type": "function"}]):
                pass
            sent = mock.await_args.kwargs["messages"]
            self.assertEqual(sent[0]["reasoning_content"], "内部标记")
            self.assertEqual(sent[2]["reasoning_content"], "")
            self.assertNotIn("reasoning_content", sent[3])

    async def test_no_retry_for_missing_history(self):
        request = httpx2.Request("POST", "https://api.deepseek.com/chat/completions")
        error = llm.BadRequestError("reasoning_content must be passed back", body=None,
                                    response=httpx2.Response(400, request=request))
        messages = [{"role": "assistant", "content": "旧回答"}, {"role": "user", "content": "继续"}]
        with patch.object(llm, "BASE_URL", "https://api.deepseek.com"), \
                patch.object(llm.client.chat.completions, "create", AsyncMock(side_effect=error)) as mock:
            with self.assertRaises(llm.BadRequestError):
                async for _ in real_stream(messages, [{"type": "function"}]):
                    pass
            self.assertEqual(mock.await_count, 1)
            self.assertNotIn("reasoning_content", mock.await_args.kwargs["messages"][0])
            self.assertNotIn("reasoning_content", messages[0])


class ChatInterrupt(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await plugins.refresh_tools()
        self.enterContext(patch.object(app.state, "plugin_gate", plugins.Gate(), create=True))
        await store.create_session(1, "chat")
        self.client = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
        ))

    @asynccontextmanager
    async def stream(self, content: str):
        incoming: asyncio.Queue[dict] = asyncio.Queue()
        outgoing: asyncio.Queue[dict] = asyncio.Queue()
        incoming.put_nowait({
            "type": "http.request",
            "body": json.dumps({"session_id": "chat", "content": content}).encode(),
        })
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/chat",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        chat_task = asyncio.create_task(app(scope, incoming.get, outgoing.put))

        async def until(kind: str, **payload):
            async with asyncio.timeout(5):
                while True:
                    frame = await outgoing.get()
                    if frame["type"] == "http.response.start":
                        self.assertEqual(frame["status"], 200)
                    if frame["type"] != "http.response.body":
                        continue
                    self.assertTrue(frame["body"], f"聊天流提前结束，缺少事件：{kind}")
                    event = json.loads(frame["body"].removeprefix(b"data: "))
                    if event["type"] == kind and all(
                        event["payload"].get(key) == value for key, value in payload.items()
                    ):
                        return event["payload"]

        try:
            yield until
        finally:
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(chat_task, timeout=5)

    async def post_interrupt(self, agent_id: str, run_id: str):
        return await self.client.post(f"/api/sessions/chat/agents/{agent_id}/runs/{run_id}/interrupt")

    async def test_stop_removes_queued_tool_before_slot_is_free(self):
        limiter = anyio.to_thread.current_default_thread_limiter()
        self.addCleanup(setattr, limiter, "total_tokens", limiter.total_tokens)
        limiter.total_tokens = 1
        tool = plugins.get("tool", "text_stats").payload
        with patch.object(tool, "run", return_value="意外执行") as run:
            async with self.stream("普通调用") as read:
                async with limiter:
                    run_id = (await read("agent_start"))["run_id"]
                    await read("tool_call", call_id="a")
                    async with asyncio.timeout(5):
                        while not limiter.statistics().tasks_waiting:
                            await asyncio.sleep(0.01)
                    self.assertEqual((await self.post_interrupt("main", run_id)).status_code, 204)
                    await read("tool_result", call_id="a", status="interrupted")
                    await read("agent_end", status="interrupted", reason="user")
                    await read("done")
                    self.assertEqual(limiter.statistics().tasks_waiting, 0)
            run.assert_not_called()

    async def test_close_error_preserves_stop_but_fails_normal_completion(self):
        started = asyncio.Event()

        class Upstream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                if started.is_set():
                    raise StopAsyncIteration
                started.set()
                await asyncio.Event().wait()

            async def close(self):
                raise OSError("模拟关闭失败")

        with (
            patch.object(llm, "stream_completion", real_stream),
            patch.object(llm.client.chat.completions, "create", AsyncMock(return_value=Upstream())),
        ):
            async with self.stream("停止生成") as read:
                run_id = (await read("agent_start"))["run_id"]
                await asyncio.wait_for(started.wait(), timeout=5)
                with self.assertLogs("app.llm", level="WARNING"):
                    self.assertEqual((await self.post_interrupt("main", run_id)).status_code, 204)
                    await read("agent_end", status="interrupted", reason="user")
                await read("done")
            self.assertNotIn("error", [event.type for event in await store.load_events("chat")])
            with self.assertRaises(OSError):
                async for _ in real_stream([]):
                    pass

    async def test_interrupt_preserves_text_cancels_children_and_allows_followup(self):
        children_running: set[str] = set()
        children_stopped: set[str] = set()
        both_running = asyncio.Event()
        followup_can_finish = asyncio.Event()
        received_followup: list[dict] = []

        async def fake_model(messages, schemas, **_):
            last = messages[-1]
            if not any(schema["function"]["name"] == "spawn_agent" for schema in schemas):
                task = last["content"]
                children_running.add(task)
                if len(children_running) == 2:
                    both_running.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    children_stopped.add(task)
                return

            if last["content"] == "继续":
                received_followup.extend(messages)
                await followup_can_finish.wait()
                yield llm.LLMChunk(text="可以继续", finish="stop")
                return

            if last["role"] == "user":
                yield llm.LLMChunk(text="已输出的文字")
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall(task, "spawn_agent", {"role": "explorer", "task": task})
                    for task in ("甲", "乙")
                ])
                return

            child_id = json.loads(last["content"])["agent_id"]
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                llm.ToolCall("wait", "wait_agent", {"agent_id": child_id}),
            ])

        with patch.object(llm, "stream_completion", fake_model):
            async with self.stream("启动") as read:
                run = (await read("agent_start"))["run_id"]
                await read("tool_call", call_id="wait")
                await asyncio.wait_for(both_running.wait(), timeout=5)

                self.assertEqual((await self.post_interrupt("main", run)).status_code, 204)

                result = await read("tool_result", call_id="wait")
                self.assertEqual(result["status"], "interrupted")
                await read("agent_end", status="interrupted", reason="user")
                await read("done")

            self.assertEqual(children_stopped, {"甲", "乙"})
            events = await store.load_events("chat")
            self.assertIn("已输出的文字", [e.payload.get("content") for e in events])
            self.assertEqual(
                [e.payload["status"] for e in events if e.type == "subagent_end"],
                ["interrupted", "interrupted"],
            )
            self.assertEqual(sum(e.type == "agent_end" for e in events), 1)

            async with self.stream("继续") as read:
                next_run = (await read("agent_start"))["run_id"]
                self.assertNotEqual(run, next_run)
                # 旧轮次 run_id 必须被拒绝，不能误停新一轮。
                self.assertEqual((await self.post_interrupt("main", run)).status_code, 409)
                followup_can_finish.set()

                await read("text_delta", content="可以继续")
                self.assertNotIn("status", await read("agent_end"))
                await read("done")

            calls = [
                call["id"]
                for message in received_followup
                for call in message.get("tool_calls", [])
            ]
            results = [
                message["tool_call_id"]
                for message in received_followup
                if message["role"] == "tool"
            ]
            self.assertEqual(calls, results)

    async def test_interrupt_child_via_unified_endpoint(self):
        child_started = asyncio.Event()

        async def fake_model(messages, schemas, **_):
            last = messages[-1]
            if not any(schema["function"]["name"] == "spawn_agent" for schema in schemas):
                child_started.set()
                await asyncio.Event().wait()
                return
            if last["role"] == "user":
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall("spawn", "spawn_agent", {"role": "explorer", "task": "阻塞"}),
                ])
                return
            if last["tool_call_id"] == "spawn":
                child_id = json.loads(last["content"])["agent_id"]
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall("wait", "wait_agent", {"agent_id": child_id}),
                ])
                return
            yield llm.LLMChunk(text="主任务继续完成", finish="stop")

        with patch.object(llm, "stream_completion", fake_model):
            async with self.stream("单停子任务") as read:
                spawned = json.loads((await read("tool_result", call_id="spawn"))["output"])
                await asyncio.wait_for(child_started.wait(), timeout=5)
                resp = await self.post_interrupt(spawned["agent_id"], spawned["run_id"])
                self.assertEqual(resp.status_code, 204)

                await read("subagent_end", agent_id=spawned["agent_id"], status="interrupted")
                await read("text_delta", content="主任务继续完成")
                self.assertNotIn("status", await read("agent_end"))
                await read("done")

    async def test_disconnect_finishes_interrupted_turn_and_closes_upstream(self):
        upstream_closed = asyncio.Event()

        class Upstream:
            def __init__(self):
                self.first = True

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.first:
                    await asyncio.Event().wait()
                self.first = False
                delta = SimpleNamespace(content="已保存的回答", tool_calls=[])
                return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])

            async def close(self):
                upstream_closed.set()

        async def create(**_):
            return Upstream()

        with (
            patch.object(llm, "stream_completion", real_stream),
            patch.object(llm.client.chat.completions, "create", create),
        ):
            async with self.stream("测试断连") as read:
                await read("text_delta", content="已保存的回答")

        self.assertTrue(upstream_closed.is_set())
        events = await store.load_events("chat")
        self.assertEqual(events[-1].payload, {"status": "interrupted", "reason": "disconnect"})
        self.assertEqual(to_llm_messages(events)[-1]["content"], "已保存的回答")


if __name__ == "__main__":
    unittest.main(verbosity=2)
