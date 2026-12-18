"""验证角色来源、分叉快照、工具边界与技能实际加载行为。"""

import asyncio
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from test_subagents import Fixture
from app import llm, loop, plugins, store, tools, workspace
from app.agent_manager import AgentManager
from app.agents import AgentSpec, TemporaryAgent
from app.main import app, stream_turn
from app.session import SessionLog


class Capabilities(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.create_session(1, "chat")
        await plugins.refresh_tools()
        self.base = self.path.parents[2] / "project"
        self.base.mkdir()
        (self.base / "main.py").write_text("第一行\nprint(123)\n", encoding="utf-8")
        token = workspace.project_root.set(self.base)
        self.addCleanup(workspace.project_root.reset, token)

    async def test_interrupt_explicit_skill(self):
        entered = asyncio.Event()

        async def load(entry):
            entered.set()
            await asyncio.Event().wait()

        manager = AgentManager("chat")
        log = SessionLog("chat")
        await log.append("user_message", content="概括")

        async def collect():
            return [json.loads(frame[6:]) async for frame in stream_turn(log, manager, "text-summary")]

        with patch.object(plugins, "read_skill_body", load), patch.object(llm, "stream_completion") as model:
            async with asyncio.timeout(5):
                reader = asyncio.create_task(collect())
                await entered.wait()
                self.assertTrue(manager.interrupt("main", manager.run_id))
                frames = await reader
            model.assert_not_called()
        start, end = [e["payload"] for e in frames if e["type"].startswith("skill_")]
        self.assertEqual(start["call_id"], end["call_id"])
        self.assertEqual(end["status"], "interrupted")
        self.assertEqual(frames[-1]["payload"]["status"], "interrupted")

    async def test_read_search_and_arithmetic(self):
        names = {t.name for t in plugins.entries("skill")}
        self.assertTrue({"code-review", "calculation-check", "project-overview"} <= names)
        self.assertIn("main.py", await tools.execute("list_directory", {}))
        text = await tools.execute("read_file", {"path": "main.py", "start_line": 2})
        self.assertEqual(text, "2: print(123)")
        self.assertIn("main.py:2:", await tools.execute("search_file", {"query": "PRINT"}))
        self.assertEqual(await tools.execute("calculate", {"expression": "-(0.1 + 0.2) * 10"}), "-3.0")
        for expr in ("1/0", "2**100", "print(0)", "1//2"):
            self.assertIn("工具执行出错", await tools.execute("calculate", {"expression": expr}))

    async def test_project_boundary(self):
        external = self.base.parent / "outside.txt"
        external.write_text("不能返回", encoding="utf-8")
        for name in (".env", "secrets.txt", "SKILL.md", "AGENT.md", "database.db"):
            (self.base / name).write_text("不能返回", encoding="utf-8")
        os.link(external, self.base / "link.txt")
        for name in ("../outside.txt", str(external), "link.txt", "main.py:extra", ".env",
                     "secrets.txt", "SKILL.md", "AGENT.md", "database.db", r"..\outside.txt"):
            with self.subTest(name=name):
                result = await tools.execute("read_file", {"path": name})
                self.assertIn("工具执行出错", result)
        self.assertNotIn("不能返回", await tools.execute("search_file", {"query": "不能返回"}))
        self.assertEqual(await tools.execute("list_directory", {}), "main.py")

    async def test_temporary_and_inheritance(self):
        role = TemporaryAgent(
            name="checker", description="核算", prompt="仅核算",
            tools=["calculate", "read_file"], disabled_skills=["code-review"],
        )
        manager = AgentManager("chat", temporary_agents=(role,))
        self.addAsyncCleanup(manager.close)
        manager.parent_spec = AgentSpec("主角色", disallowed_tools=frozenset({"read_file"}),
                                        disabled_skills=frozenset({"project-overview"}))
        seen = []

        async def child(messages, schemas, *, model=None, reasoning_effort=None):
            seen.append((messages, {s["function"]["name"] for s in schemas}))
            last = messages[-1]
            if last["role"] == "user":
                name = "code-review" if last["content"] == "拒绝" else "calculation-check"
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("k", "load_skill", {"name": name})])
            elif last["tool_call_id"] == "k" and "未找到" not in last["content"]:
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("c", "calculate", {"expression": "3*4"})])
            else:
                yield llm.LLMChunk(text=last["content"])
                yield llm.LLMChunk(finish="stop")

        with patch.object(llm, "stream_completion", child):
            launch = json.loads(await manager.call("spawn_agent", {"role": "checker", "task": "核算"}))
            target = {"agent_id": launch["agent_id"]}
            self.assertEqual(json.loads(await manager.call("wait_agent", target))["answer"], "12")
            self.assertEqual(seen[0][1], {"calculate", "load_skill"})
            self.assertNotIn("code-review", seen[0][0][0]["content"])
            self.assertNotIn("project-overview", seen[0][0][0]["content"])
            self.assertIn("百分比变化要标明分母", seen[1][0][-1]["content"])
            await manager.call("send_message", {**target, "message": "拒绝"})
            self.assertIn("未找到", json.loads(await manager.call("wait_agent", target))["answer"])
        with self.assertRaises(ValueError):
            await store.load_child("chat", target["agent_id"])
        self.assertNotIn("checker", AgentManager("chat").roles)
        self.assertIsNone(plugins.get("agent", "checker"))

    async def test_parallel_project_roots(self):
        other = self.base.parent / "other"
        other.mkdir()
        (other / "main.py").write_text("独立目录", encoding="utf-8")

        async def read(directory):
            workspace.project_root.set(directory)
            return await tools.execute("read_file", {"path": "main.py"})

        a, b = await asyncio.gather(read(self.base), read(other))
        self.assertIn("第一行", a)
        self.assertEqual(b, "1: 独立目录")


class Delegation(Fixture, unittest.TestCase):
    def test_child_reads_bound_project(self):
        self.configure()
        root = self.path.parents[2] / "bound"
        root.mkdir()
        (root / "note.txt").write_text("已绑定项目", encoding="utf-8")

        async def simulate(messages, schemas, *, model=None, reasoning_effort=None):
            names = {s["function"]["name"] for s in schemas}
            last = messages[-1]
            if last["role"] == "user":
                if "spawn_agent" in names:
                    call = llm.ToolCall("start", "spawn_agent", {"role": "explorer", "task": "读文件"})
                else:
                    call = llm.ToolCall("read", "read_file", {"path": "note.txt"})
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
            elif last["tool_call_id"] == "start":
                target = {"agent_id": json.loads(last["content"])["agent_id"]}
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("wait", "wait_agent", target)])
            else:
                yield llm.LLMChunk(text=last["content"], finish="stop")

        with patch.object(store, "DEFAULT_PROJECT", root), TestClient(app) as client, patch.object(llm, "stream_completion", simulate):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            response = client.post("/api/chat", json={"session_id": sid, "content": "委派读取"})
            self.assertIn("1: 已绑定项目", response.text)
            self.assertNotIn('"type":"error"', response.text)
            live = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            self.assertEqual(live, client.get(f"/api/sessions/{sid}/events").json())
            progress = [e for e in live if e["type"].startswith("subagent_")]
            self.assertEqual([e["type"] for e in progress], [
                "subagent_start", "subagent_tool_call", "subagent_tool_result",
                "subagent_text_delta", "subagent_end",
            ])
            self.assertEqual(len({e["payload"]["run_id"] for e in progress}), 1)
            self.assertEqual(progress[-1]["payload"]["status"], "completed")
            self.assertEqual(progress[1]["payload"]["name"], "read_file")
            self.assertEqual(progress[2]["payload"]["output"], "1: 已绑定项目")
            self.assertLess(progress[-1]["seq"], next(
                e["seq"] for e in live if e["type"] == "tool_result" and e["payload"]["name"] == "wait_agent"
            ))

    def test_manual_skill_summary_only(self):
        self.configure()
        with TestClient(app) as client:
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            response = client.post("/api/chat", json={"session_id": sid, "content": "/text-summary 普通调用"})
            history = client.get(f"/api/sessions/{sid}/events").json()
            marks = [e for e in history if e["type"].startswith("skill_")]
            self.assertEqual([e["type"] for e in marks], ["skill_start", "skill_end"])
            self.assertEqual(marks[0]["payload"]["name"], "text-summary")
            self.assertTrue(marks[0]["payload"]["version"])
            self.assertNotIn("先调用 text_stats", response.text)

    def test_manual_skill_before_model_and_stable_prefix(self):
        self.configure()
        requests = []
        body = "跨轮恢复但不写入公开事件的技能正文"

        async def simulate(messages, schemas, **kwargs):
            requests.append((messages, schemas))
            if len(requests) == 2:
                call = llm.ToolCall("repeat", "load_skill", {"name": "text-summary"})
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[call])
            else:
                yield llm.LLMChunk(text="已完成", finish="stop")

        with TestClient(app) as client, patch.object(llm, "stream_completion", simulate), \
                patch.object(plugins, "read_skill_body", return_value=body) as read, \
                patch.object(loop, "MAX_TOOL_STEPS", 1):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            for payload in ({"content": "前文"}, {"content": "概括", "skill": "text-summary"},
                            {"content": "下一轮"}):
                response = client.post("/api/chat", json={"session_id": sid, **payload})
                self.assertNotIn('"type":"error"', response.text)
                self.assertNotIn(body, response.text)
            history = client.get(f"/api/sessions/{sid}/events").json()
            self.assertNotIn(body, json.dumps(history, ensure_ascii=False))
            self.assertEqual(read.await_count, 1)

        self.assertEqual(len(requests), 4)
        first, manual, retry, following = [messages for messages, _ in requests]
        self.assertEqual(manual[:len(first)], first)
        self.assertEqual(manual[-1]["role"], "user")
        self.assertIn(body, manual[-1]["content"])
        self.assertNotIn(body, manual[0]["content"])
        self.assertEqual(retry[:len(manual)], manual)
        self.assertEqual(retry[-1]["tool_call_id"], "repeat")
        self.assertEqual(sum(m["content"].count(body) for m in retry), 1)
        self.assertEqual(following[:len(retry)], retry)
        self.assertEqual(sum(m["content"].count(body) for m in following), 1)
        self.assertTrue(all(schemas == requests[0][1] for _, schemas in requests))
        self.assertIn("load_skill", {s["function"]["name"] for s in requests[0][1]})
        starts = [e["payload"] for e in history if e["type"] in {"skill_start", "tool_call"}]
        self.assertEqual([p["source"] for p in starts], ["user", "model"])

    def test_manual_skill_read_failure_stops_before_model(self):
        self.configure()
        with TestClient(app) as client, patch.object(llm, "stream_completion") as model, \
                patch.object(plugins, "read_skill_body", side_effect=OSError("私有路径")):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            response = client.post("/api/chat", json={"session_id": sid, "content": "/text-summary abc"})
            self.assertIn("正文读取失败", response.text)
            self.assertNotIn("私有路径", response.text)
            model.assert_not_called()

    def test_fork_general_and_temporary_scope(self):
        self.configure()
        observed = {}
        offered = []
        tasks = [{"role": "explorer", "mode": "fork"}, {}, {"role": "editor", "mode": "fork"},
                 {"role": "explorer", "mode": "spawn"}]

        async def simulate(messages, schemas, *, model=None, reasoning_effort=None):
            catalog = {s["function"]["name"]: s["function"] for s in schemas}
            if "spawn_agent" not in catalog:
                observed[messages[-1]["content"]] = messages
                yield llm.LLMChunk(text="结果", finish="stop")
                return
            offered.append(catalog["spawn_agent"]["parameters"]["properties"]["role"]["enum"])
            if messages[-1]["content"] == "委派":
                calls = [llm.ToolCall(str(i), "spawn_agent", dict(role, task=f"任务{i}"))
                         for i, role in enumerate(tasks)]
                yield llm.LLMChunk(finish="tool_calls", tool_calls=calls)
                return
            yield llm.LLMChunk(text="结束", finish="stop")

        with TestClient(app) as client, patch.object(llm, "stream_completion", simulate):
            roles = {item["name"]: item["source"] for item in client.get("/api/agents").json()}
            self.assertEqual(roles["general-purpose"], "preset")
            self.assertNotIn("fork", roles)
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            client.post("/api/chat", json={"session_id": sid, "content": "前文"})
            req = {"session_id": sid, "content": "委派", "temporary_agents": [
                {"name": "editor", "description": "润色", "prompt": "仅润色"},
            ]}
            response = client.post("/api/chat", json=req)
            self.assertNotIn('"type":"error"', response.text)
            self.assertIn("editor", offered[-1])
            self.assertNotIn("fork", offered[-1])
            self.assertTrue(observed["任务0"][0]["content"].startswith("提示1"))
            self.assertEqual([m["content"] for m in observed["任务0"][1:]], ["前文", "结束", "委派", "任务0"])
            self.assertEqual(len(observed["任务1"]), 2)
            self.assertTrue(observed["任务2"][0]["content"].startswith("仅润色"))
            self.assertEqual([m["content"] for m in observed["任务2"][1:]], ["前文", "结束", "委派", "任务2"])
            self.assertEqual(len(observed["任务3"]), 2)
            client.post("/api/chat", json={"session_id": sid, "content": "下一轮"})
            self.assertNotIn("editor", offered[-1])
            req["temporary_agents"][0]["name"] = "fork"
            self.assertIn("临时角色名称重复", client.post("/api/chat", json=req).text)

    def test_manual_disabled_skill(self):
        self.configure()
        path = self.path.parents[1] / "default" / "AGENT.md"
        path.parent.mkdir()
        path.write_text('---\nname: default\ndescription: 主角色\nversion: "1"\ndisabled_skills: [text-summary]\n---\n主角色', encoding="utf-8")
        with TestClient(app) as client, patch.object(plugins, "read_skill_body") as load:
            self.assertNotIn("text-summary", {s["name"] for s in client.get("/api/skills").json()})
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            for payload in ({"content": "/text-summary abc"}, {"skill": "text-summary", "content": "abc"}):
                response = client.post("/api/chat", json={"session_id": sid, **payload})
                self.assertIn("未知技能", response.text)
            load.assert_not_called()
