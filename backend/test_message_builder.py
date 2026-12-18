"""在临时项目中核对主请求、历史回放和摘要的消息边界。"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_subagents import Fixture
from test_memory import NOTE
from app import llm, plugins, store
from app.compaction import SUMMARY_PROMPT, compactions
from app.context_manager import Budget, ContextManager
from app.memory.project import ProjectMemory
from app.session import SessionLog
from app.workspace import project_root


class Replay(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        await store.init_db()
        await store.create_session(1, "chat")
        self.addCleanup(project_root.reset, project_root.set(store.DEFAULT_PROJECT))
        self.addAsyncCleanup(compactions.cancel)
        self.book = ProjectMemory(store.DEFAULT_PROJECT)
        self.rules = store.DEFAULT_PROJECT / "AGENTS.md"
        self.rules.write_text("规则甲", encoding="utf-8")
        self.log = SessionLog("chat")
        self.summary = self.enterContext(patch.object(llm, "summarize_history",
                                                      AsyncMock(return_value=("交接", None))))

    async def context(self, *, permitted=True):
        ctx = ContextManager(self.log, None, None, "系统", [{"type": "function", "function": {"name": "load_skill"}}])
        await ctx.load({"paper": SimpleNamespace(version="新版本")} if permitted else {})
        ctx.budget = Budget(800, 300, 600, 1, 12000)
        return ctx

    async def restart(self):
        self.log = SessionLog("chat", await store.load_events("chat"))

    async def turn(self, content):
        await self.log.append("user_message", content=content)

    async def finish(self):
        await self.log.append("text_delta", content="处理")
        await self.log.append("text_delta", content="完毕")
        await self.log.append("agent_end")

    async def test_external_updates_freeze_until_apply_and_restore_at_cutoff(self):
        await self.turn("第一轮" * 200)
        ctx = await self.context()
        first = ctx.build()[0]
        await self.finish()
        self.rules.write_text("规则乙", encoding="utf-8")
        note = self.book.change("plan", NOTE, None)
        await self.restart()
        await self.turn("历史任务")
        second = (await self.context()).build()[0]
        self.assertEqual(second[:len(first)], first)
        self.assertIn(NOTE["title"], second[-2]["content"])
        self.assertEqual(second[-1]["content"], "历史任务")
        self.assertNotIn("规则乙", str(second))
        self.assertNotIn(NOTE["title"], self.log.events[-1].model_dump_json())
        await self.finish()
        end = self.log.events[-1].seq
        self.book.change("plan", {"title": "后续变更"}, note.revision)
        await self.turn("保留的近期任务")
        recent = (await self.context()).build()[0]
        self.assertEqual(recent[:len(second)], second)
        await self.finish()
        await self.turn("当前任务")
        ctx = await self.context()
        main = ctx.build()[0]
        ctx.start_summary()
        await ctx.pending
        summary = self.summary.await_args.args[0]
        self.assertEqual(summary[:-1], main[:len(summary) - 1])
        self.assertEqual(summary[-1]["content"], SUMMARY_PROMPT)
        self.assertNotIn("后续变更", str(summary))
        self.assertEqual(ctx.build()[0], main)
        self.assertIsNone(await store.memory_snapshot(self.log.scope, end))
        self.assertTrue(await ctx.apply())
        after = ctx.build()[0]
        self.assertIn("规则乙", str(after))
        self.assertEqual(str(after).count("后续变更"), 1)
        self.assertGreater(str(after).find("后续变更"), str(after).find("交接"))
        self.assertEqual(ctx.previous["end_seq"], end)
        saved = await store.memory_snapshot(self.log.scope, end)
        self.assertIn(NOTE["title"], saved["index"]["plan"]["line"])
        self.rules.write_text("规则丙", encoding="utf-8")
        await self.restart()
        self.assertEqual((await self.context()).build()[0], after)
        await store.delete_session("chat")
        self.assertIsNone(await store.memory_snapshot(self.log.scope, end))
        self.assertIsNone(await store.memory_snapshot(self.log.scope, 0))

    async def test_skill_projection_cache_and_permission_revocation(self):
        await self.turn("写论文" * 200)
        ctx = await self.context()
        await self.log.append("tool_call", name="load_skill", call_id="x",
                              version="旧版本", arguments={"name": "paper"})
        result = await self.log.append("tool_result", name="load_skill", call_id="x",
                                       output="已加载", skill_body="私有正文")
        self.assertNotIn("私有正文", result.model_dump_json())
        live = ctx.build()[0]
        await self.finish()
        await self.turn("下一轮")
        await self.finish()
        await self.turn("当前任务")
        await self.restart()
        with patch.object(plugins, "read_skill_body", AsyncMock(side_effect=AssertionError)):
            ctx = await self.context()
        with patch.object(ctx.builder, "build_turn", wraps=ctx.builder.build_turn) as render:
            main, count = ctx.build()
            self.assertEqual(main[:len(live)], live)
            self.assertEqual(main[len(live) - 1]["role"], "tool")
            self.assertGreater(count.breakdown["skills"], 0)
            await self.log.append("user_steer", content="补充")
            await self.log.append("skill_start", call_id="x", name="paper", version="旧版本")
            await self.log.append("skill_end", call_id="x", name="paper", skill_body="私有正文")
            amended = ctx.build()[0]
            self.assertEqual(amended[:len(main)], main)
            self.assertEqual(str(amended).count("私有正文"), 1)
            self.assertTrue(amended[-1]["content"].startswith("补充"))
            ctx.start_summary()
            await ctx.pending
            self.assertEqual(render.call_count, 2)
        prefix = self.summary.await_args.args[0][:-1]
        self.assertEqual(prefix, main[:len(prefix)])
        self.assertIn("私有正文", str(prefix))
        self.assertTrue(await ctx.apply())
        compacted = ctx.build()[0]
        self.assertEqual(str(compacted).count("私有正文"), 1)
        await self.restart()
        self.assertEqual((await self.context()).build()[0], compacted)
        denied = await self.context(permitted=False)
        self.assertIsNone(denied.previous)
        self.assertNotIn("私有正文", str(denied.build()[0]))

    async def test_deletion_discards_unsafe_candidate_and_redacts_previous_results(self):
        note = self.book.change("plan", NOTE, None)
        await self.turn("早期" * 300)
        await self.context()
        await self.log.append("tool_call", call_id="a", name="read_project_memory", arguments={"name": "plan"})
        await self.log.append("tool_result", call_id="a", name="read_project_memory", output=note.content)
        await self.finish()
        await self.turn("近期")
        await self.finish()
        await self.turn("当前")
        ctx = await self.context()
        self.summary.return_value = (note.content, None)
        ctx.start_summary()
        await ctx.pending
        self.assertTrue(await ctx.apply())
        await self.finish()
        self.book.change("plan", None, note.revision)
        await self.turn("删除后")
        clean = await self.context()
        self.assertIsNone(clean.previous)
        messages = str(clean.build()[0])
        self.assertNotIn(note.content, messages)
        self.assertNotIn(note.title, messages)
        self.assertIn("已移除", messages)

    async def test_standalone_summary_does_not_forward_private_content(self):
        await self.turn("任务" * 300)
        await self.log.append("skill_start", call_id="x", name="paper", version="旧版本")
        await self.log.append("skill_end", call_id="x", name="paper", skill_body="私有内容")
        await self.finish()
        await self.turn("近期")
        await self.finish()
        await self.turn("当前")
        ctx = await self.context()
        ctx.start_summary(standalone=True)
        await ctx.pending
        transcript = json.dumps(self.summary.await_args.args[0], ensure_ascii=False)
        self.assertNotIn("规则甲", transcript)
        self.assertNotIn("私有内容", transcript)
