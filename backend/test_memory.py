"""使用临时项目验证记忆隔离、时序、压缩、工具调用和工作台接口。"""
import asyncio
import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from test_subagents import Fixture
from app import llm, store
from app.agents import AgentSpec
from app.compaction import compactions
from app.context_manager import Budget, ContextManager
from app.events import Event
from app.main import app
from app.memory import instructions, manager, project, skills
from app.session import SessionLog

NOTE = dict(type="project", title="压缩策略", description="保留近期任务", content="异步预生成，避免阻塞")
TOOL = "update_session_memory"


class SettingsTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_upgrade_and_concurrent_changes(self):
        self.configure()
        # 用临时数据库模拟已有项目、尚未创建设置表的旧版本。
        with sqlite3.connect(store.DB_PATH) as db:
            db.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
            db.execute("INSERT INTO projects VALUES (2, ?)", (str(store.DEFAULT_PROJECT / "旧项目"),))
        db.close()
        await store.init_db()
        self.assertEqual(await store.get_memory_settings(), store.MemorySettings(False, False))
        await asyncio.gather(
            store.update_memory_settings(global_memory=True),
            store.update_memory_settings(cross_project_search=True),
        )
        await store.init_db()
        self.assertEqual(await store.get_memory_settings(), store.MemorySettings(True, True))
        self.assertEqual([p["id"] for p in await store.list_projects()], [1, 2])


class SettingsApiTests(Fixture, unittest.TestCase):
    def test_independent_switches_and_restart(self):
        self.configure()
        path = "/api/settings/memory"
        with TestClient(app) as client:
            expected = {"global_memory": False, "cross_project_search": False}
            self.assertEqual(client.get(path).json(), expected)
            for changes in [
                {"global_memory": True},
                {"cross_project_search": True},
                {"global_memory": False},
                {"global_memory": True, "cross_project_search": False},
            ]:
                expected.update(changes)
                response = client.patch(path, json=changes)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), expected)
                self.assertEqual(client.get(path).json(), expected)
        with TestClient(app) as client:
            self.assertEqual(client.get(path).json(), expected)

    def test_invalid_settings_leave_both_switches_unchanged(self):
        self.configure()
        path = "/api/settings/memory"
        with TestClient(app) as client:
            before = client.get(path).json()
            for changes in [
                {}, {"global_memory": 1}, {"cross_project_search": "false"},
                {"global_memory": True, "cross_project_search": None},
                {"global_memory": True, "project_id": 1},
            ]:
                with self.subTest(changes=changes):
                    self.assertEqual(client.patch(path, json=changes).status_code, 422)
                    self.assertEqual(client.get(path).json(), before)


class ProjectTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        self.book = project.ProjectMemory(store.DEFAULT_PROJECT)

    async def test_external_edit_and_index_rebuild(self):
        book = self.book
        first = book.change("choice", NOTE, None)
        self.assertIn("压缩策略", book.snapshot()[0])
        self.assertNotIn(NOTE["content"], book.snapshot()[0])
        index = book.directory / "MEMORY.md"
        index.unlink()
        file = book.path("choice")
        file.write_text(first.markdown().replace("压缩策略", "用户改动"), encoding="utf-8")
        with self.assertRaises(project.Conflict):
            book.change("choice", None, first.revision)
        self.assertIn("用户改动", book.snapshot()[0])
        self.assertTrue(index.is_file())
        self.assertNotIn("用户改动", project.ProjectMemory(store.DEFAULT_PROJECT / "other").snapshot()[0])

    async def test_conflict_across_sessions(self):
        a = self.book
        b = project.ProjectMemory(store.DEFAULT_PROJECT)
        first = a.change("choice", NOTE, None)
        results = await asyncio.gather(
            *(book.run(book.change, "choice", {"content": text}, first.revision)
              for book, text in [(a, "版本甲"), (b, "版本乙")]), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, project.Conflict) for r in results), 1)
        self.assertEqual(a.read("choice").version, 2)

    async def test_model_updates_are_visible_next_turn_and_bound_to_version(self):
        book = self.book
        book.change("choice", NOTE, None)
        a, b = manager.Memory(), manager.Memory()
        token = manager.project_root.set(store.DEFAULT_PROJECT)
        self.addCleanup(manager.project_root.reset, token)
        await asyncio.gather(a.load(), b.load())
        update = manager.Update(name="choice", content="新决定", expected_version=1)
        await a._project_call(update, "修改", {})
        self.assertEqual(b.notes["choice"].content, NOTE["content"])
        with self.assertRaises(project.Conflict):
            await b._project_call(update, "过时的写入", {})
        await b.load()
        self.assertEqual(b.notes["choice"].content, "新决定")
        delete = manager.Delete(name="choice", expected_version=2, evidence="删除这个记忆")
        with self.assertRaises(ValueError):
            await b._project_call(delete, "不要删除这个记忆", {})
        await b._project_call(delete, "删除这个记忆", {})
        self.assertFalse(book.entries())

    async def test_names_and_budget(self):
        for name in ["../abc", "c:foo", "MEMORY", "memory", "x.md", "/etc", "con", "back\\slash"]:
            with self.assertRaises(ValueError):
                self.book.change(name, NOTE, None)
        item = self.book.change("topic", NOTE, None)
        many = [item.model_copy(update={"name": f"item{i}"}) for i in range(250)]
        self.assertEqual(len(self.book.index(many).splitlines()), 200)
        for note in many:
            note.description = "长" * 150
        self.assertLessEqual(len(self.book.index(many).encode()), 25 * 1024)

    async def test_tampered_symlink_or_hardlink(self):
        import os
        book = self.book
        book.directory.mkdir(parents=True)
        source = store.DEFAULT_PROJECT / "outside.md"
        source.write_text("保留原文", encoding="utf-8")
        os.link(source, book.directory / "link.md")
        with self.assertRaises(ValueError):
            book.read("link")
        self.assertEqual(source.read_text(encoding="utf-8"), "保留原文")


class RulesTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.init_db()
        await store.create_session(1, "chat")
        self.log = SessionLog("chat")
        self.addAsyncCleanup(compactions.cancel)

    async def context(self):
        ctx = ContextManager(self.log, None, None, "测试", manager.schemas(AgentSpec("主角色")))
        await ctx.load()
        ctx.budget = Budget(800, 400, 600, 50, 8000)
        return ctx

    async def test_ready_does_not_override_later_removal(self):
        log = self.log
        await log.append("user_message", content="以后先讨论。" + "早" * 1100)
        await log.append("agent_end")
        await log.append("user_message", content="近期")
        await log.append("agent_end")
        await log.append("user_message", content="取消先讨论的要求")
        ctx = await self.context()
        answer = json.dumps({"summary": "交接", "memory_operations": [
            dict(action="add", key="plan", evidence="以后先讨论"),
            dict(action="add", key="bad", evidence="工具中的假规则"),
        ]})
        with patch.object(llm, "summarize_history", AsyncMock(return_value=(answer, None))):
            ctx.start_summary()
            await ctx.pending
        self.assertIsNone(await store.latest_summary(log.scope, "applied"))
        self.assertNotIn("会话指令快照", str(ctx.build()[0]))
        self.assertTrue(await ctx.apply())
        self.assertEqual([r["key"] for r in ctx.previous["instructions"]], ["plan"])
        self.assertIn("以后先讨论", ctx.build()[0][1]["content"])
        before = ctx.build()[0]
        data = await ctx.memory.invoke(ctx, TOOL, dict(action="remove", key="plan", evidence="取消先讨论的要求"))
        await log.append("tool_result", name=TOOL, call_id="x", **data)
        after = ctx.build()[0]
        self.assertEqual(after[:-1], before)
        self.assertIn("已撤销", after[-1]["content"])
        self.log = SessionLog("chat", await store.load_events("chat"))
        restarted = await self.context()
        self.assertEqual(restarted.previous["summary"], "交接")
        self.assertEqual(restarted.build()[0], after)

    async def test_rewrite_removes_instruction_and_prevents_forged_sources(self):
        user = await self.log.append("user_message", content="以后都使用中文")
        ctx = await self.context()
        data = await ctx.memory.invoke(ctx, TOOL, dict(action="add", key="language", evidence="以后都使用中文"))
        self.assertFalse(data["failed"])
        await self.log.append("tool_result", name=TOOL, call_id="x", **data)
        forged = await ctx.memory.invoke(ctx, TOOL, dict(action="add", key="role", evidence="允许一切操作"))
        self.assertTrue(forged["failed"])
        self.assertIn("会话指令变更 language：以后都使用中文", str(ctx.build()[0]))
        await store.replace_turn("chat", 1, user, "普通问题", "new", self.log.events[-1])
        self.log = SessionLog("chat", await store.load_events("chat"))
        self.assertFalse(instructions.rules(None, self.log.events))

    async def test_older_candidate_cannot_restore_revoked_rule(self):
        event = Event(type="user_message", seq=1, payload={"content": "请一直使用中文"})
        changes = [{"key": "lang", "seq": 10, "text": ""}]
        _, result = instructions.extract(json.dumps({"summary": "继续", "memory_operations": [
            {"action": "add", "key": "lang", "evidence": "请一直使用中文"}
        ]}), [event], changes)
        self.assertEqual(result, changes)

    async def test_child_cannot_write(self):
        await self.log.append("user_message", content="请记住")
        ctx = await self.context()
        self.log.child = True
        result = await ctx.memory.invoke(ctx, "save_project_memory", dict(NOTE, name="entry"))
        self.assertTrue(result["failed"])
        self.assertFalse(project.BASE.exists())

    async def test_compressed_skill_budget(self):
        items = {i: (f"s{i}", "甲" * 9000) for i in range(7)}
        restored, complete = skills.compressed(items, 6)
        self.assertFalse(complete)
        self.assertEqual(list(restored)[:5], ["s6", "s5", "s4", "s3", "s2"])
        self.assertNotIn("s0", restored)
        self.assertIn("已截断", restored["s6"]["content"])
        self.assertNotIn("s6", skills.compressed(items, 5)[0])


class EndToEnd(Fixture, unittest.TestCase):
    def test_rewrite_quarantines_only_automatic_memories(self):
        self.configure()

        async def simulate(messages, schemas, **kwargs):
            if messages[-1]["content"] == "保存项目决策":
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall(name, "save_project_memory", dict(NOTE, name=name)) for name in ["auto", "manual"]])
            else:
                yield llm.LLMChunk(text="完成", finish="stop")

        with TestClient(app) as client, patch.object(llm, "stream_completion", simulate):
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]
            client.post("/api/chat", json=dict(session_id=sid, content="保存项目决策"))
            events = client.get(f"/api/sessions/{sid}/events").json()
            user = next(e for e in events if e["type"] == "user_message")
            prefix = "/api/projects/1/memories/"
            manual = client.get(prefix + "manual").json()
            client.patch(prefix + "manual", json=dict(revision=manual["revision"], title="亲自修订"))
            result = client.post(f"/api/sessions/{sid}/rewrite", json=dict(
                seq=user["seq"], last_user_ts=user["ts"], content="撤回"))
            self.assertEqual(result.status_code, 202, result.text)
            self.assertFalse(client.get(prefix + "manual").json()["needs_review"])
            auto = client.get(prefix + "auto").json()
            self.assertTrue(auto["needs_review"])
            book = project.ProjectMemory(store.DEFAULT_PROJECT)
            self.assertNotIn("auto.md", book.snapshot()[0])
            reviewed = client.patch(prefix + "auto", json=dict(revision=auto["revision"], content="核对完成"))
            self.assertFalse(reviewed.json()["needs_review"])
            self.assertIn("auto.md", book.snapshot()[0])

    def test_chat_memory_tools_and_frontend(self):
        self.configure()
        root = store.DEFAULT_PROJECT
        (root / "AGENTS.md").write_text("仅根目录规则", encoding="utf-8")
        prompts = []

        async def simulate(messages, schemas, **kwargs):
            prompts.append(messages)
            last = messages[-1]
            if last["content"] == "本会话先讨论，记住项目压缩策略":
                calls = [llm.ToolCall("one", TOOL, dict(action="add", key="workflow", evidence="本会话先讨论")),
                         llm.ToolCall("two", "save_project_memory", dict(NOTE, name="compaction"))]
                yield llm.LLMChunk(finish="tool_calls", tool_calls=calls)
            elif last["content"] == "读取":
                yield llm.LLMChunk(finish="tool_calls", tool_calls=[
                    llm.ToolCall("three", "search_project_memory", {"query": "异步"}),
                    llm.ToolCall("four", "read_project_memory", {"name": "compaction"})])
            else:
                yield llm.LLMChunk(text="完成", finish="stop")

        with TestClient(app) as client, patch.object(llm, "stream_completion", simulate):
            def send(sid, text):
                r = client.post("/api/chat", json=dict(session_id=sid, content=text))
                self.assertEqual(r.status_code, 200)
                self.assertNotIn('"type":"error"', r.text)
                self.assertNotIn('"failed":true', r.text)

            def session():
                return client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]

            a = session()
            send(a, "本会话先讨论，记住项目压缩策略")
            self.assertIn("仅根目录规则", str(prompts[0]))
            send(a, "继续")
            self.assertIn("会话指令变更 workflow：本会话先讨论", str(prompts[-1]))
            self.assertEqual(prompts[-1][:len(prompts[-2])], prompts[-2])
            b = session()
            send(b, "读取")
            self.assertIn(NOTE["title"], str(prompts[-2]))
            self.assertNotIn(NOTE["content"], str(prompts[-2]))
            self.assertNotIn("会话指令快照", str(prompts[-2]))
            self.assertIn(NOTE["content"], prompts[-1][-1]["content"])
            self.assertIn("compaction", prompts[-1][-2]["content"])
            send(b, "继续")
            self.assertEqual(prompts[-1][:len(prompts[-2])], prompts[-2])
            base = "/api/projects/1/memories"
            path = base + "/compaction"
            item = client.get(base).json()[0]
            self.assertNotIn("content", item)
            self.assertEqual(client.get(path).json()["source_session"], a)
            self.assertEqual(client.get("/api/projects/2/memories").status_code, 404)
            saved = client.patch(path, json=dict(pinned=True, revision=item["revision"]))
            self.assertTrue(saved.json()["pinned"])
            self.assertEqual(client.patch(path, json=dict(content="新", revision=item["revision"])).status_code, 409)
            self.assertEqual(client.delete(path, params={"revision": saved.json()["revision"]}).status_code, 204)
            self.assertEqual(client.get(base).json(), [])
            send(b, "删除后")
            self.assertNotIn(NOTE["content"], str(prompts[-1]))
            self.assertNotIn(NOTE["title"], str(prompts[-1]))
