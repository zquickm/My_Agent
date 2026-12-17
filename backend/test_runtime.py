"""通过临时数据库和可控的模拟模型验证后台运行协议。"""

import asyncio
import json
import threading
import unittest
from unittest.mock import patch

import anyio
import httpx2

from test_subagents import Fixture
from app import llm, plugins, runtime, store, tools
from app.main import app, execute_run
from app.session import SessionLog, to_llm_messages
from app.checkpointer import Checkpointer
from app.compaction import history_version


class Background(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await plugins.refresh_tools()
        self.enterContext(patch.object(app.state, "plugin_gate", plugins.Gate(), create=True))
        self.client = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test",
        ))
        self.addAsyncCleanup(runtime.shutdown)
        await store.create_session(1, "a")

    async def send(self, text, sid="a"):
        response = await self.client.post("/api/runs", json={"session_id": sid, "content": text})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    async def control(self, action, item="", owner=None, sid="a"):
        response = await self.client.post(f"/api/sessions/{sid}/control", json={
            "action": action, "owner": owner or runtime.sessions[sid].owner, "seq": 3, "message_id": item,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @property
    def rt(self):
        return runtime.sessions["a"]

    async def until(self, check):
        async with asyncio.timeout(6):
            while not check():
                await asyncio.sleep(0.01)

    async def test_edit_replaces_suffix_only(self):
        for text in ("保留", "改写", "移除"):
            await self.send(text)
            await self.until(lambda: self.rt.task is None)
        history = await store.load_events("a")
        users = [e for e in history if e.type == "user_message"]
        children = [e.agent for e in history if e.type == "subagent_start"]
        self.assertEqual(len(children), 3)
        prefix = [e for e in history if e.seq < users[1].seq - 1]
        key = ("a", "main")
        parent = None
        for end in [prefix[-1].seq, history[-1].seq]:
            record = dict(parent_summary_id=parent, start_seq=1, end_seq=end,
                          history_version=history_version(SessionLog("a", history).events, end),
                          summary="保留摘要" if not parent else "过期摘要", model="deepseek-flash",
                          input_tokens=1000, output_tokens=5)
            parent = await store.save_summary(key, record)
            self.assertTrue(await store.finish_summary(key, parent, apply=True))

        seen = []

        async def model(messages, *args, **kwargs):
            seen.extend(messages)
            yield llm.LLMChunk(text="新回复", finish="stop")

        url = "/api/sessions/a/rewrite"
        edit = dict(seq=users[1].seq, last_user_ts=users[-1].ts, content="新问题")
        with patch.object(llm, "stream_completion", model):
            result = await self.client.post(url, json=edit)
            self.assertEqual(result.status_code, 202, result.text)
            await self.until(lambda: self.rt.task is None)
        after = await store.load_events("a")
        self.assertEqual(after[:len(prefix)], prefix)
        self.assertEqual([e.payload["content"] for e in after if e.type == "user_message"], ["保留", "新问题"])
        self.assertEqual([m["content"] for m in seen if m["role"] == "user"][-1], "新问题")
        self.assertIn("保留摘要", seen[1]["content"])
        self.assertNotIn("过期摘要", str(seen))
        self.assertEqual(sum(e.type == "turn_start" for e in after), 2)
        self.assertEqual((await store.load_child("a", children[0]))[0], "explorer")
        for child in children[1:]:
            with self.assertRaises(ValueError):
                await store.load_child("a", child)
        self.assertEqual((await self.client.post(url, json=edit)).status_code, 409)
        self.assertEqual(after, await store.load_events("a"))

    async def test_regenerate_preserves_skill_and_settings(self):
        async def model(messages, *args, **kwargs):
            yield llm.LLMChunk(text="完成", finish="stop")

        with patch.object(llm, "stream_completion", model):
            request = dict(session_id="a", content="/text-summary 原问题", model="deepseek-v4-pro", reasoning_effort="off")
            self.assertEqual((await self.client.post("/api/runs", json=request)).status_code, 202)
            await self.until(lambda: self.rt.task is None)
            for content in [None, "新问题"]:
                history = await store.load_events("a")
                user = next(e for e in history if e.type == "user_message")
                body = dict(seq=user.seq, last_user_ts=user.ts)
                if content:
                    body["content"] = content
                result = await self.client.post("/api/sessions/a/rewrite", json=body)
                self.assertEqual(result.status_code, 202, result.text)
                await self.until(lambda: self.rt.task is None)
                after = await store.load_events("a")
                [message] = [e.payload for e in after if e.type == "user_message"]
                self.assertNotEqual(message["run_id"], user.payload["run_id"])
                self.assertEqual(message["content"], "/text-summary " + (content or "原问题"))
                self.assertEqual(message["skill"], "text-summary")
                self.assertEqual(sum(e.type == "skill_start" for e in after), 1)
                [agent] = [e.payload for e in after if e.type == "agent_start"]
                self.assertEqual((agent["model"], agent["reasoning_effort"]), ("deepseek-v4-pro", "off"))
                self.assertEqual(after[-2].payload["status"], "completed")
                self.assertEqual((await store.list_sessions())[0]["title"], content or "测试")
                self.assertEqual(llm.summarize_title.await_count, 1)

    async def test_rewrite_rejects_busy_invalid_and_stale_requests(self):
        url = "/api/sessions/a/rewrite"
        await self.send("普通调用")
        await self.until(lambda: self.rt.task is None)
        history = await store.load_events("a")
        user = next(e for e in history if e.type == "user_message")
        body = dict(seq=user.seq, last_user_ts=user.ts)
        for change, status in [({"content": " "}, 422), ({"seq": 1}, 409), ({"last_user_ts": 0}, 409)]:
            self.assertEqual((await self.client.post(url, json=body | change)).status_code, status)
        self.assertEqual(history, await store.load_events("a"))
        release = asyncio.Event()

        async def model(*args, **kwargs):
            await release.wait()
            yield llm.LLMChunk(text="结束", finish="stop")

        with patch.object(llm, "stream_completion", model):
            await self.send("处理中")
            self.assertEqual((await self.client.post(url, json=body)).status_code, 409)
            await self.control("pause")
            await self.send("排队中")
            self.assertEqual((await self.client.post(url, json=body)).status_code, 409)
            release.set()
            await self.control("resume")
            await self.until(lambda: self.rt.task is None)

    async def test_pause_and_steer_while_thread_pool_busy(self):
        """线程一直被占用时也能挂起，恢复后跳过已过时的操作。"""
        pool = anyio.to_thread.current_default_thread_limiter()
        module = plugins.get("tool", "text_stats").payload
        self.enterContext(patch.object(module, "EXCLUSIVE_RESOURCE", "test", create=True))
        resource = tools.resource_lock("text_stats")
        original = pool.total_tokens
        pool.total_tokens = 1
        pool.acquire_nowait()

        async def model(messages, *args, **kwargs):
            if messages[-1]["content"] == "读取":
                call = llm.ToolCall("t", "text_stats", {"text": "abc"})
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
            else:
                yield llm.LLMChunk(text="结束", finish="stop")

        with patch.object(llm, "stream_completion", model):
            try:
                await self.send("读取")
                await self.until(lambda: pool.statistics().tasks_waiting == 1)
                self.assertTrue(resource.locked())
                await self.control("pause")
                await self.until(lambda: self.rt.state()["status"] == "paused")
                self.assertEqual(pool.statistics().tasks_waiting, 0)
                self.assertFalse(resource.locked())
                await self.control("resume")
                await self.until(lambda: pool.statistics().tasks_waiting == 1)
                msg = (await self.send("不用读取"))["queue"][0]
                await self.control("steer", msg["id"])
                await self.until(lambda: not self.rt.task)
                self.assertFalse(resource.locked())
                events = await store.load_events("a")
                self.assertEqual([e.payload["status"] for e in events if e.type == "tool_result"], ["skipped"])
            finally:
                pool.release()
                pool.total_tokens = original

    async def test_shared_processor_wait_interrupt_steer_and_failure(self):
        """占用共享处理器时，等待者不占线程，其他工具仍可运行。"""
        entered, release = threading.Event(), threading.Event()
        calls = []
        module = plugins.get("tool", "sam3_segment").payload
        pool = anyio.to_thread.current_default_thread_limiter()
        for sid in ("b", "c"):
            await store.create_session(1, sid, excluded=("a", "b"))

        def infer(args):
            calls.append((args.prompt, args.confidence_threshold))
            if args.prompt == "first":
                entered.set()
                release.wait(15)
                raise RuntimeError("模拟推理失败")
            return args.prompt

        async def model(messages, *args, **kwargs):
            last = messages[-1]
            text = last["content"]
            if last["role"] == "tool" or text == "取消旧计划":
                yield llm.LLMChunk(text="完成", finish="stop")
                return
            if text == "统计":
                call = llm.ToolCall("t", "text_stats", {"text": "abc"})
            else:
                call = llm.ToolCall("t", module.NAME, {
                    "image_path": text + ".png", "prompt": text,
                    "confidence_threshold": 0.2 if text == "first" else 0.8,
                })
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])

        with patch.object(llm, "stream_completion", model), patch.object(module, "run", infer):
            try:
                await self.send("first", "b")
                await self.until(entered.is_set)
                first = await self.send("stop")
                await self.until(lambda: self.rt.dispatch_waiters)
                self.assertEqual(pool.borrowed_tokens, 1)
                await self.control("pause")
                await self.until(lambda: "main" in self.rt.parked)
                await self.control("resume")
                await self.until(lambda: self.rt.dispatch_waiters)
                url = "/api/sessions/a/agents/main/runs/" + first["run_id"] + "/interrupt"
                self.assertEqual((await self.client.post(url)).status_code, 204)
                await self.until(lambda: not self.rt.task)
                await self.send("skip")
                await self.until(lambda: self.rt.dispatch_waiters)
                msg = (await self.send("取消旧计划"))["queue"][0]
                await self.control("steer", msg["id"])
                await self.until(lambda: not self.rt.task)
                events = await store.load_events("a")
                self.assertFalse(any(e.type == "operation_start" and e.payload["kind"] == "tool" for e in events))
                self.assertEqual([e.payload["status"] for e in events if e.type == "tool_result"],
                                 ["interrupted", "skipped"])
                await self.send("last")
                await self.until(lambda: self.rt.dispatch_waiters)
                await self.send("统计", "c")
                await self.until(lambda: not runtime.sessions["c"].task)
                self.assertEqual([e.payload["failed"] for e in await store.load_events("c")
                                  if e.type == "tool_result"], [False])
                self.assertEqual(calls, [("first", 0.2)])
            finally:
                release.set()
            await self.until(lambda: not self.rt.task and not runtime.sessions["b"].task)
            self.assertEqual(calls, [("first", 0.2), ("last", 0.8)])
            self.assertEqual([e.payload["failed"] for e in await store.load_events("b")
                              if e.type == "tool_result"], [True])
            self.assertEqual(pool.borrowed_tokens, 0)

    async def test_parallel_projects_pause_restart_and_read(self):
        """四个会话并发写日志和检查点，重启后分别读取所属项目的同名文件。"""
        projects = {}
        for label, pair in (("甲", "bc"), ("乙", "de")):
            root = store.DB_PATH.parent / label
            root.mkdir()
            (root / "note.txt").write_text(label, encoding="utf-8")
            project = await store.register_project(root)
            for sid in pair:
                await store.create_session(project["id"], sid, excluded=tuple(projects))
                projects[sid] = label
        entered, release = set(), asyncio.Event()
        readers = threading.Barrier(len(projects), timeout=5)
        module = plugins.get("tool", "read_file").payload
        read = module.run

        def concurrent_read(args):
            readers.wait()
            return read(args)

        async def model(messages, *args, **kwargs):
            sid = messages[-1]["content"]
            if messages[-1]["role"] == "user":
                entered.add(sid)
                await release.wait()
                call = llm.ToolCall("same-id", "read_file", {"path": "note.txt"})
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
            else:
                yield llm.LLMChunk(text=sid, finish="stop")

        with patch.object(llm, "stream_completion", model), patch.object(module, "run", concurrent_read):
            states = await asyncio.gather(*(self.send(s, s) for s in projects))
            await self.until(lambda: entered == set(projects))
            await asyncio.gather(*(self.control("pause", sid=s) for s in projects))
            release.set()
            await self.until(lambda: all("main" in runtime.sessions[s].parked for s in projects))
            saved = dict(await Checkpointer.load_all())
            self.assertEqual(saved.keys(), projects.keys())
            for sid, state in zip(projects, states, strict=True):
                self.assertEqual(saved[sid]["owner"], state["run_id"])
                self.assertEqual(saved[sid]["last_seq"], (await store.load_events(sid))[-1].seq)
            await runtime.shutdown()
            await runtime.restore_sessions(execute_run)
            await asyncio.gather(*(self.control("resume", sid=s) for s in projects))
            await self.until(lambda: all(not runtime.sessions[s].task for s in projects))
            self.assertEqual(await Checkpointer.load_all(), [])
            for sid, label in projects.items():
                history = await store.load_events(sid)
                self.assertEqual([e.seq for e in history], list(range(1, len(history) + 1)))
                self.assertEqual([e.payload["content"] for e in history if e.type == "user_message"], [sid])
                self.assertEqual([e.payload["output"] for e in history if e.type == "tool_result"], ["1: " + label])
                self.assertEqual([e.payload["status"] for e in history if e.type == "turn_end"], ["completed"])

    async def test_pause_steer_parallel_and_replay(self):
        entered, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def model(messages, *args, **kwargs):
            text = messages[-1]["content"]
            requests.append(text)
            if text == "开始":
                entered.set()
                await release.wait()
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall(str(i), "text_stats", {"text": "abc"}) for i in range(2)
                ])
            else:
                yield llm.LLMChunk(text="完成" + text, finish="stop")

        with patch.object(llm, "stream_completion", model):
            stream = runtime.subscribe()
            await anext(stream)
            first = await self.send("开始")
            await asyncio.wait_for(entered.wait(), 5)
            await stream.aclose()
            self.assertEqual((await self.control("pause"))["status"], "pausing")
            await self.send("补充")
            queue = (await self.send("下一轮"))["queue"]
            await self.control("steer", queue[0]["id"])
            await self.control("remove", (await self.send("删除"))["queue"][-1]["id"])
            release.set()
            await self.until(lambda: self.rt.state()["status"] == "paused")
            history = await store.load_events("a")
            self.assertEqual(sum(e.type == "tool_result" for e in history), 0)
            self.assertEqual(requests, ["开始"])
            self.assertEqual((await self.client.delete("/api/sessions/a")).status_code, 409)
            self.assertEqual(app.state.plugin_gate.active, 0)
            await store.create_session(1, "b")
            await self.send("并行", "b")
            await self.until(lambda: not runtime.sessions["b"].task)
            self.assertEqual(requests, ["开始", "并行"])
            stream = runtime.subscribe()
            snapshot = json.loads((await anext(stream))[6:])["snapshot"]["a"]
            self.assertEqual(snapshot["freeze_seq"], 3)
            self.assertEqual(snapshot["run_id"], first["run_id"])
            await stream.aclose()
            await self.control("resume")
            await self.until(lambda: self.rt.task is None)
            history = await store.load_events("a")
            self.assertEqual(requests, ["开始", "并行", "补充", "下一轮"])
            self.assertEqual([e.payload["status"] for e in history if e.type == "tool_result"],
                             ["skipped", "skipped"])
            self.assertEqual([m["content"] for m in to_llm_messages(history) if m["role"] == "user"],
                             ["开始", "补充", "下一轮"])
            self.assertEqual([e.payload["step"] for e in history if e.type == "step_end"], [1, 2, 1])
            self.assertEqual([e.payload["run_id"] for e in history if e.type == "user_steer"], [first["run_id"]])
            self.assertEqual(sum(e.type == "turn_end" for e in history), 2)
            stale = await self.client.post("/api/sessions/a/control", json={
                "action": "pause", "owner": first["owner"],
            })
            self.assertEqual(stale.status_code, 409)

    async def test_pause_during_final_answer_and_cancel_pause(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def model(*args, **kwargs):
            yield llm.LLMChunk(text="上半段")
            entered.set()
            await release.wait()
            yield llm.LLMChunk(text="下半段", finish="stop")

        with patch.object(llm, "stream_completion", model):
            await self.send("任务")
            await asyncio.wait_for(entered.wait(), 5)
            await self.control("pause")
            await self.control("resume")
            self.assertTrue(self.rt.ready.is_set())
            await self.control("pause")
            await self.send("排队")
            release.set()
            await self.until(lambda: not self.rt.task)
            self.assertEqual(self.rt.state()["status"], "paused")
            self.assertEqual(len(self.rt.next_turn), 1)
            await self.control("resume")
            await self.until(lambda: not self.rt.task)
            self.assertEqual(sum(e.type == "turn_end" for e in await store.load_events("a")), 2)

    async def test_interrupt_parked_turn_keeps_queue(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def model(*args, **kwargs):
            entered.set()
            await release.wait()
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("a", "text_stats", {"text": "x"})])

        with patch.object(llm, "stream_completion", model):
            first = await self.send("任务")
            await asyncio.wait_for(entered.wait(), 5)
            await self.control("pause")
            await self.send("排队")
            release.set()
            await self.until(lambda: "main" in self.rt.parked)
            url = "/api/sessions/a/agents/main/runs/" + first["run_id"] + "/interrupt"
            self.assertEqual((await self.client.post(url)).status_code, 204)
            await self.until(lambda: not self.rt.task)
            self.assertEqual(len(self.rt.next_turn), 1)
            self.assertIsNone(self.rt.freeze_seq)
            self.assertFalse(self.rt.ready.is_set())
            self.assertEqual([e.payload["status"] for e in await store.load_events("a") if e.type == "turn_end"],
                             ["interrupted"])

    async def test_pause_parent_waiting_for_child(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def model(messages, schemas, **kwargs):
            last = messages[-1]
            parent = any(s["function"]["name"] == "spawn_agent" for s in schemas)
            if parent and last["role"] == "user":
                call = llm.ToolCall("spawn", "spawn_agent", {"role": "explorer", "task": "子任务"})
            elif parent and last["tool_call_id"] == "spawn":
                child = json.loads(last["content"])["agent_id"]
                call = llm.ToolCall("wait", "wait_agent", {"agent_id": child})
            elif not parent and last["role"] == "user":
                entered.set()
                await release.wait()
                call = llm.ToolCall("tool", "text_stats", {"text": "xy"})
            else:
                yield llm.LLMChunk(text="已完成", finish="stop")
                return
            yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])

        with patch.object(llm, "stream_completion", model):
            await self.send("父任务")
            await asyncio.wait_for(entered.wait(), 5)
            await self.until(lambda: self.rt.waiting)
            await self.control("pause")
            release.set()
            await self.until(lambda: self.rt.state()["status"] == "paused")
            self.assertTrue(self.rt.children)
            self.assertEqual(self.rt.children, self.rt.parked)
            await self.restart()
            await self.control("resume")
            await self.until(lambda: not self.rt.task)
            history = await store.load_events("a")
            self.assertEqual([e.payload["status"] for e in history if e.type == "subagent_end"], ["completed"])

    async def test_pause_clock_and_hot_reload(self):
        async def unused(*args):
            pass

        rt = runtime.Runtime("x", unused)
        rt.ready.clear()

        async def worker():
            async with asyncio.timeout(0.3) as timer:
                await rt.checkpoint("child", timer)

        async with plugins.snapshot(app.state.plugin_gate):
            job = asyncio.create_task(worker())
            self.write_role("2")
            async with app.state.plugin_gate.refresh():
                await plugins.refresh_tools()
            self.assertEqual(plugins.get("agent", "explorer").version, "1")
            await asyncio.sleep(0.4)
            rt.ready.set()
            await job
        self.assertEqual(plugins.get("agent", "explorer").version, "2")

    async def test_steer_at_final_answer(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def model(messages, *args, **kwargs):
            seen.append(messages[-1]["content"])
            entered.set()
            await release.wait()
            yield llm.LLMChunk(text="答复", finish="stop")

        with patch.object(llm, "stream_completion", model):
            await self.send("原始问题")
            await asyncio.wait_for(entered.wait(), 5)
            for text in ("补充一", "补充二"):
                queue = (await self.send(text))["queue"]
                await self.control("steer", queue[-1]["id"])
            release.set()
            await self.until(lambda: not self.rt.task)
            history = await store.load_events("a")
            self.assertEqual([e.payload["content"] for e in history if e.type == "user_steer"], ["补充一", "补充二"])
            self.assertEqual(seen, ["原始问题", "补充二"])
            self.assertEqual(sum(e.type == "turn_end" for e in history), 1)

    async def restart(self):
        owner = self.rt.owner
        await runtime.shutdown()
        await runtime.restore_sessions(execute_run)
        self.assertEqual(self.rt.owner, owner)
        self.assertEqual(self.rt.state()["status"], "paused")
        self.assertIsNone(self.rt.task)
        self.assertFalse(self.rt.problem)

    async def test_resume_mid_batch_after_restart(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls, models = [], []

        async def tool(name, args, **kwargs):
            calls.append(args["text"])
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return "返回" + args["text"]

        async def model(messages, *args, **kwargs):
            models.append(messages)
            if len(models) == 1:
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall(i, "text_stats", {"text": i}) for i in ("甲", "乙")
                ])
            else:
                yield llm.LLMChunk(text="完成", finish="stop")

        with patch.object(llm, "stream_completion", model), patch.object(tools, "execute", tool):
            first = await self.send("任务")
            await asyncio.wait_for(entered.wait(), 5)
            await self.control("pause")
            await self.send("排队")
            self.assertEqual(self.rt.state()["status"], "pausing")
            release.set()
            await self.until(lambda: self.rt.state()["status"] == "paused")
            self.assertEqual(calls, ["甲"])
            await self.restart()
            self.assertEqual(self.rt.state()["queue"][0]["content"], "排队")
            self.assertEqual(self.rt.run_id, first["run_id"])
            await self.control("resume")
            await self.until(lambda: not self.rt.task)
            self.assertEqual(calls, ["甲", "乙"])
            self.assertEqual([m["content"] for m in models[1] if m["role"] == "tool"], ["返回甲", "返回乙"])
            self.assertEqual(len(models), 3)
            history = await store.load_events("a")
            starts = [e.payload["operation_id"] for e in history if e.type == "operation_start"]
            ends = [e.payload["operation_id"] for e in history if e.type == "operation_end"]
            self.assertEqual(len(starts), 5)
            self.assertEqual(starts, ends)
            self.assertEqual(await Checkpointer.load_all(), [])

    async def test_steer_during_tool(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen, called = [], []

        async def tool(name, args, **kwargs):
            called.append(args)
            entered.set()
            await release.wait()
            return "已核验"

        async def model(messages, *args, **kwargs):
            seen.append(messages)
            if len(seen) == 1:
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall(i, "text_stats", {"text": i}) for i in ("a", "b")
                ])
            else:
                yield llm.LLMChunk(text="收到", finish="stop")

        with patch.object(llm, "stream_completion", model), patch.object(tools, "execute", tool):
            await self.send("检查")
            await asyncio.wait_for(entered.wait(), 5)
            msg = (await self.send("只分析"))["queue"][0]
            await self.control("steer", msg["id"])
            release.set()
            await self.until(lambda: not self.rt.task)
            self.assertEqual(called, [{"text": "a"}])
            self.assertEqual(seen[1][-3]["content"], "已核验")
            self.assertEqual(json.loads(seen[1][-2]["content"])["status"], "not_executed")
            self.assertEqual(seen[1][-1]["content"], "只分析")

    async def test_unconfirmed_operation_never_runs_again(self):
        entered = asyncio.Event()

        async def model(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
            yield llm.LLMChunk(finish="stop")

        with patch.object(llm, "stream_completion", model):
            await self.send("开始")
            await asyncio.wait_for(entered.wait(), 5)
            await runtime.shutdown()
            await runtime.restore_sessions(execute_run)
            self.assertTrue(self.rt.problem)
            response = await self.client.post("/api/sessions/a/control", json={
                "action": "resume", "owner": self.rt.owner,
            })
            self.assertEqual(response.status_code, 409)
            self.assertIsNone(self.rt.task)
            url = "/api/sessions/a/agents/main/runs/" + self.rt.owner + "/interrupt"
            self.assertEqual((await self.client.post(url)).status_code, 204)
            await self.until(lambda: not self.rt.task)
            self.assertEqual(await Checkpointer.load_all(), [])

    async def test_resume_after_step_with_skill_and_frozen_text(self):
        started, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def model(messages, *args, **kwargs):
            seen.append(messages)
            if len(seen) == 1:
                yield llm.LLMChunk(text="先查看目录")
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall("s", "load_skill", {"name": "project-overview"}),
                    llm.ToolCall("t", "list_directory", {}),
                ])
            else:
                yield llm.LLMChunk(text="总结", finish="stop")

        async def tool(*args, **kwargs):
            started.set()
            await release.wait()
            return "2"

        with patch.object(llm, "stream_completion", model), patch.object(tools, "execute", tool):
            await self.send("检查项目")
            await asyncio.wait_for(started.wait(), 5)
            await self.control("pause")
            release.set()
            await self.until(lambda: self.rt.state()["status"] == "paused")
            await self.restart()
            self.assertEqual(self.rt.freeze_seq, 3)
            await self.control("resume")
            await self.until(lambda: not self.rt.task)
            self.assertEqual(len(seen), 2)
            self.assertIn("list_directory", seen[1][-2]["content"])
            self.assertEqual(seen[1][-1]["content"], "2")
            history = await store.load_events("a")
            self.assertEqual([e.payload["step"] for e in history if e.type == "step_start"], [1, 2])
            self.assertEqual(sum(e.type == "agent_start" for e in history), 1)
            self.assertEqual(sum(e.type == "tool_call" for e in history), 2)
