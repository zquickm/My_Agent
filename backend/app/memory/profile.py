"""全局用户画像保存在单个纯 Markdown 文件中，按原文局部更新。"""
from codecs import BOM_UTF8
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from app.memory.files import Conflict, atomic_write, checked, run_locked

DIRECTORY = Path.home() / ".my_agent" / "memory"
# 项目主题名只能以小写字母开头，保留此键用于共用事件里的画像变更。
PROFILE_KEY = "@profile"
SOFT_LIMIT = 6 * 1024
HARD_LIMIT = 8 * 1024
# 为手动编辑超限的文件保留精简空间，避免无界读取。
READ_LIMIT = 32 * 1024


@dataclass(frozen=True)
class Profile:
    content: str
    revision: str | None

    def snapshot(self) -> dict:
        return {"content": self.content, "revision": self.revision}

    @property
    def size(self) -> int:
        return len(self.content.encode("utf-8"))

    @property
    def warning(self) -> str:
        if self.size > HARD_LIMIT:
            return "用户画像已超过 8 KiB，只能缩减内容。"
        if self.size >= SOFT_LIMIT:
            return "用户画像已达到 6 KiB，请优先合并、精简已有内容。"
        return ""


def replace_text(content: str, old_string: str, new_string: str) -> str:
    """仅空画像允许空匹配，删除时传入空的新文本。保留缩进和空行。"""
    if not content and not old_string:
        return new_string
    if not old_string:
        raise ValueError("请提供要替换的原文")
    start = content.find(old_string)
    if start < 0:
        raise ValueError("用户画像中没有这段原文，请核对最新内容")
    # 从下一字符继续检查，避免漏掉重叠的匹配。
    if content.find(old_string, start + 1) >= 0:
        raise ValueError("原文匹配多处，请补充相邻文本使其唯一")
    return content[:start] + new_string + content[start + len(old_string):]


class UserMemory:
    def __init__(self, directory: Path | None = None):
        self.directory = directory or DIRECTORY
        self.path = self.directory / "USER.md"

    async def read(self) -> Profile:
        profile, _ = await run_locked(self.directory, self._read)
        return profile

    async def update(self, old_string: str, new_string: str, *, revision: str | None) -> Profile:
        """调用方必须传入读取时的版本，文件不存在时传入 None。"""
        return await run_locked(self.directory, self._update, old_string, new_string, revision)

    async def save(self, content: str, *, revision: str | None) -> Profile:
        """工作台保存整篇画像时沿用相同的版本检查和容量限制。"""
        return await run_locked(self.directory, self._update, None, content, revision)

    def _read(self) -> tuple[Profile, bool]:
        """同时读取正文和文件头，版本以原始字节计算。"""
        for folder in (self.directory.parent, self.directory):
            checked(folder)
            if folder.exists() and not folder.is_dir():
                raise ValueError("用户画像目录不可用")
        checked(self.path)
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(READ_LIMIT + 1)
        except FileNotFoundError:
            return Profile("", None), False
        if len(raw) > READ_LIMIT:
            raise ValueError("USER.md 超过 32 KiB，请先手动精简")
        return Profile(raw.decode("utf-8-sig"), sha256(raw).hexdigest()), raw.startswith(BOM_UTF8)

    def _update(self, old_string: str | None, new_string: str, revision: str | None) -> Profile:
        # 重读、版本校验、局部替换和落盘都在同一把目录锁内完成。
        current, has_bom = self._read()
        if current.revision != revision:
            raise Conflict("用户画像已变化，请读取最新内容后重试")
        content = new_string if old_string is None else replace_text(current.content, old_string, new_string)
        if content == current.content:
            return current
        if content.startswith("\ufeff"):
            raise ValueError("用户画像正文开头不能包含字节顺序标记")
        size = len(content.encode("utf-8"))
        if size > HARD_LIMIT and size >= current.size:
            raise ValueError("用户画像不能超过 8 KiB，请先精简内容")
        # 保留编辑器写入的 UTF-8 文件头，容量限制只计算正文。
        text = "\ufeff" + content if has_bom else content
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, text)
        return Profile(content, sha256(text.encode("utf-8")).hexdigest())
