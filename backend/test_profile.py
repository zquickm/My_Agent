"""在临时目录中验证用户画像读写，不接触真实的 USER.md。"""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.memory.files import Conflict
from app.memory.profile import HARD_LIMIT, READ_LIMIT, SOFT_LIMIT, Profile, UserMemory


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = UserMemory(self.root / "memory")

    async def test_create_edit_delete_and_reuse(self):
        book = self.book
        self.assertEqual(await book.read(), Profile("", None))
        self.assertFalse(book.directory.exists())
        text = "# 用户画像\n\n- 中文注释\n  - 解释命令\n"
        first = await book.update("", text, revision=None)
        self.assertEqual(book.path.read_bytes(), text.encode())
        self.assertEqual(await book.read(), first)
        changed = await book.update("  - 解释命令\n", "  - 解释每条命令\n", revision=first.revision)
        self.assertEqual(changed.content, "# 用户画像\n\n- 中文注释\n  - 解释每条命令\n")
        deleted = await book.update("  - 解释每条命令\n", "", revision=changed.revision)
        self.assertEqual(deleted.content, "# 用户画像\n\n- 中文注释\n")
        empty = await book.update(deleted.content, "", revision=deleted.revision)
        self.assertEqual(empty.content, "")
        self.assertIsNotNone(empty.revision)
        with self.assertRaises(Conflict):
            await book.update("", "过期创建", revision=None)
        restored = await book.update("", "新画像", revision=empty.revision)
        self.assertEqual(await book.read(), restored)

    async def test_invalid_match_and_noop(self):
        first = await self.book.update("", "甲甲甲\n乙\n乙", revision=None)
        for old in ["", "缺失", "乙", "甲甲"]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                await self.book.update(old, "替换", revision=first.revision)
        with patch("app.memory.profile.atomic_write") as write:
            same = await self.book.update("甲甲甲", "甲甲甲", revision=first.revision)
            write.assert_not_called()
        self.assertEqual(first, same)
        self.assertEqual(await self.book.read(), first)

    async def test_utf8_budget(self):
        first = await self.book.update("", "中" * (SOFT_LIMIT // 3 - 1), revision=None)
        self.assertFalse(first.warning)
        soft = await self.book.update(first.content, first.content + "中", revision=first.revision)
        self.assertEqual(soft.size, SOFT_LIMIT)
        self.assertTrue(soft.warning)
        full = await self.book.update(soft.content, soft.content + "x" * (HARD_LIMIT - SOFT_LIMIT),
                                      revision=soft.revision)
        self.assertEqual(full.size, HARD_LIMIT)
        with self.assertRaises(ValueError):
            await self.book.update(full.content, full.content + "x", revision=full.revision)
        self.assertEqual(await self.book.read(), full)

    async def test_oversized_manual_edit_can_only_shrink(self):
        self.book.directory.mkdir()
        self.book.path.write_bytes(b"a" * HARD_LIMIT + b"xyz")
        large = await self.book.read()
        self.assertIn("8 KiB", large.warning)
        with self.assertRaises(ValueError):
            await self.book.update("xyz", "abc", revision=large.revision)
        smaller = await self.book.update("xyz", "xy", revision=large.revision)
        self.assertEqual(smaller.size, HARD_LIMIT + 2)
        self.book.path.write_bytes(b"a" * (READ_LIMIT + 1))
        with self.assertRaises(ValueError):
            await self.book.read()

    async def test_concurrent_updates(self):
        for initial in ["", "旧偏好"]:
            original = await self.book.read()
            if initial:
                original = await self.book.update(original.content, initial, revision=original.revision)
            results = await asyncio.gather(*(
                UserMemory(self.book.directory).update(initial, value, revision=original.revision)
                for value in ["偏好甲", "偏好乙"]
            ), return_exceptions=True)
            self.assertEqual(sum(isinstance(r, Conflict) for r in results), 1)
            self.assertIn(await self.book.read(), results)

    async def test_manual_edit_and_invalid_encoding(self):
        initial = await self.book.update("", "原文", revision=None)
        self.book.path.write_bytes("原文\r\n手工追加".encode("utf-8-sig"))
        with self.assertRaises(Conflict):
            await self.book.update("原文", "新文", revision=initial.revision)
        manual = await self.book.read()
        self.assertEqual(manual.content, "原文\r\n手工追加")
        edited = await self.book.update("原文", "新文", revision=manual.revision)
        self.assertEqual(self.book.path.read_bytes(), "新文\r\n手工追加".encode("utf-8-sig"))
        self.assertEqual(await self.book.read(), edited)
        self.book.path.write_bytes(b"\xff")
        with self.assertRaises(UnicodeError):
            await self.book.update("", "新文", revision=None)
        self.assertEqual(self.book.path.read_bytes(), b"\xff")

    async def test_failed_replace_preserves_file(self):
        first = await self.book.update("", "原文", revision=None)
        with patch("app.memory.files.os.replace", side_effect=OSError("替换失败")):
            with self.assertRaises(OSError):
                await self.book.update("原文", "新文", revision=first.revision)
        self.assertEqual(await self.book.read(), first)
        self.assertEqual(list(self.book.directory.iterdir()), [self.book.path])

    async def test_hard_link_rejected(self):
        outside = self.root / "outside.md"
        outside.write_bytes(b"original")
        self.book.directory.mkdir()
        os.link(outside, self.book.path)
        with self.assertRaises(ValueError):
            await self.book.read()
        with self.assertRaises(ValueError):
            await self.book.update("", "新文", revision=None)
        self.assertEqual(outside.read_bytes(), b"original")
