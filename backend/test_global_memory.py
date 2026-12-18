"""用临时工作区验证全局画像、跨项目只读访问和历史回放。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from test_subagents import Fixture
from test_memory import NOTE
from app import llm, store
from app.agents import AgentSpec
from app.compaction import compactions
from app.context_manager import Budget, ContextManager
from app.main import app
from app.memory import manager
from app.memory.profile import UserMemory
from app.memory.project import ProjectMemory
from app.message_builder import public_history
from app.session import SessionLog
from app.workspace import project_root

ON = store.MemorySettings(True, True)


class MemoryTools(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.create_session(1, "chat")
        self.addCleanup(project_root.reset, project_root.set(store.DEFAULT_PROJECT))
        self.addAsyncCleanup(compactions.cancel)
        self.log = SessionLog("chat")
        self.user = UserMemory()
        self.local = ProjectMemory(store.DEFAULT_PROJECT)
        self.other = ProjectMemory(store.DEFAULT_PROJECT / "资料库")
        self.other.root.mkdir()
        self.pid = (await store.register_project(self.other.root))["id"]

    async def context(self, settings=ON):
        schemas = manager.schemas(AgentSpec("主角色"), settings)
        ctx = ContextManager(self.log, None, None, "测试", schemas, settings)
        await ctx.load()
        return ctx

    async def test_switch_combinations_and_scopes(self):
        await self.user.save("全局偏好", revision=None)
        await self.log.append("user_message", content="任务")
        for enabled, search in [(False, False), (False, True), (True, False), (True, True)]:
            ctx = await self.context(store.MemorySettings(enabled, search))
            fields = {s["function"]["name"]: s["function"]["parameters"]["properties"] for s in ctx.schemas}
            self.assertEqual(len(fields), 6 + enabled + search)
            self.assertEqual("update_global_memory" in fields, enabled)
            self.assertEqual("list_projects" in fields, search)
            self.assertEqual("scope" in fields["search_project_memory"], search)
            self.assertEqual("project_id" in fields["read_project_memory"], search)
            self.assertNotIn("project_id", fields["update_project_memory"])
            self.assertEqual("全局偏好" in str(ctx.build()[0]), enabled)
            if not search:
                self.assertTrue((await ctx.memory.invoke(ctx, "read_project_memory",
                                                         dict(project_id=self.pid, name="plan")))["failed"])
        self.assertNotIn("全局偏好", self.log.events[-1].model_dump_json())

    async def test_cross_search_never_writes_remote_index(self):
        self.local.change("plan", NOTE, None)
        self.other.change("plan", NOTE | dict(content="异步算法的内部示例"), None)
        self.other.change("other", NOTE | dict(needs_review=True), None)
        index = self.other.directory / "MEMORY.md"
        index.unlink()
        await self.log.append("user_message", content="寻找相关经验")
        ctx = await self.context()
        self.assertNotIn("资料库", str(ctx.build()[0]))

        async def call(tool, **args):
            result = await ctx.memory.invoke(ctx, tool, args)
            self.assertFalse(result["failed"], result)
            return json.loads(result["output"])

        projects = await call("list_projects")
        self.assertEqual(projects[-1], {"id": self.pid, "name": "资料库"})
        self.assertEqual(len(await call("search_project_memory", query="异步")), 1)
        rows = await call("search_project_memory", query="异步", scope="all")
        self.assertEqual({r["project_id"] for r in rows}, {1, self.pid})
        self.assertEqual(len(rows), 2)
        self.assertNotIn("内部示例", str(rows))
        remote = await call("search_project_memory", query="内部示例", project_id=self.pid)
        self.assertEqual(remote[0]["project_name"], "资料库")
        self.assertEqual((await call("read_project_memory", name="plan"))["content"], NOTE["content"])
        read = await call("read_project_memory", name="plan", project_id=self.pid)
        self.assertIn("内部示例", read["content"])
        for tool, args in [
            ("read_project_memory", dict(project_id=999, name="plan")),
            ("read_project_memory", dict(project_id=self.pid, name="other")),
            ("search_project_memory", dict(project_id=self.pid, query="异步", scope="all")),
            ("update_project_memory", dict(project_id=self.pid, name="plan", expected_version=1, content="覆盖")),
        ]:
            self.assertTrue((await ctx.memory.invoke(ctx, tool, args))["failed"])
        self.assertFalse(index.exists())
        self.assertEqual(self.other.read("plan").version, 1)

    async def test_explicit_project_id_revocation_and_fork(self):
        await self.user.save("画像私有内容", revision=None)
        local = self.local.change("plan", NOTE | dict(content="本地主题正文"), None)
        self.other.change("plan", NOTE | dict(content="外部参考正文"), None)
        await self.log.append("user_message", content="分别查阅两边的记忆")
        ctx = await self.context()
        for pid in [1, self.pid]:
            name = "read_project_memory"
            args = dict(project_id=pid, name="plan")
            await self.log.append("tool_call", call_id=str(pid), name=name, arguments=args)
            result = await ctx.memory.invoke(ctx, name, args)
            await self.log.append("tool_result", call_id=str(pid), name=name, **result)
        await self.log.append("agent_end")
        self.local.change("plan", None, local.revision)
        await self.log.append("user_message", content="本地已撤销")
        ctx = await self.context()
        history = str(ctx.build()[0])
        self.assertIn("外部参考正文", history)
        self.assertNotIn("本地主题正文", history)
        self.assertIn("画像私有内容", history)
        child = SessionLog("fork", self.log.events, child=True)
        fork = ContextManager(child, None, None, "子角色", [])
        await fork.load()
        for secret in ("外部参考正文", "本地主题正文", "画像私有内容"):
            self.assertNotIn(secret, str(fork.build()[0]))
        self.assertTrue((await fork.memory.invoke(fork, "list_projects", {}))["failed"])

    async def test_conflict_and_resume_keep_observed_revision(self):
        original = await self.user.save("甲\n", revision=None)
        await self.log.append("user_message", content="调整画像")
        await self.context()
        await self.user.save("甲\n乙\n", revision=original.revision)
        self.log = SessionLog("chat", await store.load_events("chat"))
        self.log.resuming = True
        ctx = await self.context()
        args = dict(old_string="甲\n", new_string="  丙\n")
        conflict = await ctx.memory.invoke(ctx, "update_global_memory", args)
        self.assertTrue(conflict["failed"])
        self.assertIn("乙", str(conflict["memory_update"]))
        self.assertEqual((await self.user.read()).content, "甲\n乙\n")
        saved = await ctx.memory.invoke(ctx, "update_global_memory", args)
        self.assertFalse(saved["failed"])
        self.assertEqual((await self.user.read()).content, "  丙\n乙\n")

    async def test_external_and_tool_updates_survive_compaction(self):
        summary = self.enterContext(patch.object(llm, "summarize_history",
                                                  AsyncMock(return_value=("任务交接", None))))
        original = await self.user.save("画像甲", revision=None)
        await self.log.append("user_message", content="首轮" * 300)
        first = (await self.context()).build()[0]
        await self.log.append("agent_end")
        await self.user.save("画像乙", revision=original.revision)
        self.local.change("plan", NOTE, None)
        user = await self.log.append("user_message", content="第二轮")
        ctx = await self.context()
        second = ctx.build()[0]
        self.assertEqual(second[:len(first)], first)
        self.assertIn("画像乙", second[-2]["content"])
        self.assertIn(NOTE["title"], second[-2]["content"])
        self.assertNotIn("画像乙", user.model_dump_json())
        args = dict(old_string="画像乙", new_string="画像丙")
        name = "update_global_memory"
        await self.log.append("tool_call", call_id="edit", name=name, arguments=args)
        result = await ctx.memory.invoke(ctx, name, args)
        await self.log.append("tool_result", call_id="edit", name=name, **result)
        live = ctx.build()[0]
        self.assertNotIn("画像丙", str(public_history(self.log.events)))
        end = (await self.log.append("agent_end")).seq
        self.log = SessionLog("chat", await store.load_events("chat"))
        await self.log.append("user_message", content="近期任务")
        third = (await self.context()).build()[0]
        self.assertEqual(third[:len(live)], live)
        self.assertEqual(str(third).count("画像丙"), 1)
        await self.log.append("agent_end")
        await self.user.save("画像丁", revision=(await self.user.read()).revision)
        await self.log.append("user_message", content="新任务")
        ctx = await self.context()
        ctx.budget = Budget(800, 300, 600, 1, 12000)
        before = ctx.build()[0]
        self.assertTrue(await ctx.apply())
        self.assertEqual(ctx.previous["end_seq"], end)
        prefix = summary.await_args.args[0][:-1]
        self.assertEqual(before[:len(prefix)], prefix)
        baseline = await store.memory_snapshot(self.log.scope, end)
        self.assertEqual(baseline["profile"]["content"], "画像丙")
        self.assertEqual(list(baseline["index"]), ["plan"])
        after = ctx.build()[0]
        self.assertNotIn("画像甲", str(after))
        self.assertEqual(str(after).count("画像丁"), 1)
        self.log = SessionLog("chat", await store.load_events("chat"))
        self.assertEqual((await self.context()).build()[0], after)


class MemoryApi(Fixture, unittest.TestCase):
    def test_editor_and_chat_integration(self):
        self.configure()
        calls = []

        async def simulate(messages, schemas, **kwargs):
            calls.append((messages, [s["function"]["name"] for s in schemas]))
            if len(calls) == 1:
                args = {"old_string": "简洁", "new_string": "分条说明"}
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[llm.ToolCall("x", "update_global_memory", args)])
            else:
                yield llm.LLMChunk(text="完成", finish="stop")

        path = "/api/settings/memory"
        profile = path + "/profile"
        with TestClient(app) as client, patch.object(llm, "stream_completion", simulate):
            def send(sid, text):
                r = client.post("/api/chat", json=dict(session_id=sid, content=text))
                self.assertEqual(r.status_code, 200)
                self.assertNotIn('"type":"error"', r.text)
                return r.text

            def session():
                return client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]

            self.assertEqual(client.get(profile).json(), {"revision": None, "content": ""})
            item = client.put(profile, json=dict(content="简洁\n", revision=None)).json()
            client.patch(path, json=dict(global_memory=True, cross_project_search=True))
            sid = session()
            send(sid, "记住我的通用偏好")
            self.assertIn("简洁", str(calls[0][0]))
            self.assertIn("list_projects", calls[0][1])
            saved = client.get(profile).json()
            self.assertEqual(saved["content"], "分条说明\n")
            self.assertEqual(client.put(profile, json=item).status_code, 409)
            self.assertEqual(client.put(profile, json=saved | dict(content="长" * 3000)).status_code, 422)
            send(session(), "新会话")
            self.assertIn("分条说明", str(calls[-1][0]))
            client.patch(path, json=dict(global_memory=False, cross_project_search=False))
            client.put(profile, json=saved | dict(content="新偏好"))
            send(sid, "旧会话")
            self.assertIn("分条说明", str(calls[-1][0]))
            self.assertNotIn("新偏好", str(calls[-1][0]))
            self.assertNotIn("list_projects", calls[-1][1])
            self.assertNotIn("update_global_memory", calls[-1][1])
            send(session(), "关闭后新会话")
            self.assertNotIn("新偏好", str(calls[-1][0]))
            client.patch(path, json=dict(global_memory=True))
            self.assertNotIn("新偏好", send(sid, "重新打开"))
            self.assertIn("新偏好", str(calls[-1][0]))
            self.assertNotIn("新偏好", client.get(f"/api/sessions/{sid}/events").text)
