"""项目记忆使用独立的 Markdown 主题文件，索引由主题元数据生成。"""
import asyncio
import logging
import os
import stat
import tempfile
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from weakref import WeakValueDictionary

import anyio
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.workspace import visible

BASE = Path.home() / ".my_agent" / "projects"
INDEX_BYTES = 25 * 1024
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Title = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[^\r\n]+$")]
Description = Annotated[str, Field(min_length=1, max_length=240, pattern=r"^[^\r\n]+$")]
Content = Annotated[str, Field(min_length=1, max_length=3000)]
Kind = Literal["user", "feedback", "project", "reference"]
_locks = WeakValueDictionary()
logger = logging.getLogger(__name__)


class Conflict(ValueError):
    pass


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Note(Fields):
    name: Name
    type: Kind
    title: Title
    description: Description
    content: Content
    pinned: bool = False
    needs_review: bool = False
    version: int = Field(default=1, ge=1)
    updated_at: str
    created_at: str
    source_session: str = ""
    source_run: str = ""
    source_seq: int = 0
    revision: str = ""

    def index_entry(self) -> dict:
        return dict(line=f"- [{self.title}]({self.name}.md) · {self.type} · {self.description}\n",
                    revision=self.revision, pinned=self.pinned, updated=self.updated_at)

    def markdown(self) -> str:
        header = self.model_dump(exclude={"content", "revision"})
        return "---\n" + yaml.safe_dump(header, allow_unicode=True, sort_keys=False) + "---\n\n" + self.content + "\n"


def atomic_write(path: Path, text: str):
    """写完再替换，出错时保留原文件并回收临时文件。"""
    file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(file.name)
    try:
        with file:
            file.write(text.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def checked(path: Path):
    """同时拒绝符号链接、Windows 联接点和硬链接。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("记忆目录或文件不能使用链接")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError("记忆文件不可用")


def limited_index(lines: list[str]) -> str:
    size = 0
    for i, line in enumerate(lines[:200]):
        size += len(line.encode())
        if size > INDEX_BYTES:
            return "".join(lines[:i])
    return "".join(lines[:200])


def render_index(entries: dict) -> str:
    names = sorted(entries, key=lambda n: (entries[n]["pinned"], entries[n]["updated"], n), reverse=True)
    text = limited_index([entries[name]["line"] for name in names])
    return "项目记忆索引（仅供参考，详情按文件名去掉 .md 读取）\n" + text if text else ""


class ProjectMemory:
    def __init__(self, root: Path):
        self.root = root
        key = sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()
        self.directory = BASE / key / "memory"

    async def run(self, fn, *args, **kwargs):
        """同一进程的界面和所有会话共享项目锁，阻塞文件操作放在线程执行。"""
        key = (asyncio.get_running_loop(), self.directory)
        lock = _locks.setdefault(key, asyncio.Lock())
        async with lock:
            # 记忆读取发生在推理之前，不能等待可能被长工具占满的默认线程池名额。
            return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs),
                                                  limiter=anyio.CapacityLimiter(1))

    def _check_dir(self):
        for folder in (BASE.parent, BASE, self.directory.parent, self.directory):
            checked(folder)
            if folder.exists() and not folder.is_dir():
                raise ValueError("记忆目录不可用")

    def path(self, name: str) -> Path:
        self._check_dir()
        if (not isinstance(name, str) or not name.isascii() or not 1 <= len(name) <= 64
                or not name[0].isalpha() or name != name.lower()
                or not name.replace("-", "").replace("_", "").isalnum()
                or name == "memory" or Path(name + ".md").is_reserved()):
            raise ValueError("记忆标识仅限小写字母开头的英文、数字、下划线和短横线，不能用保留名")
        path = self.directory / (name + ".md")
        checked(path)
        return path

    def read(self, name: str) -> Note:
        path = self.path(name)
        if not path.is_file():
            raise LookupError("记忆不存在")
        with path.open("rb") as stream:
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError("记忆文件过大")
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
        header, sep, body = text.removeprefix("---\n").partition("\n---\n")
        if not text.startswith("---\n") or not sep:
            raise ValueError("记忆文件缺少元数据")
        try:
            data = yaml.safe_load(header)
            if not isinstance(data, dict) or data.get("name") != name:
                raise ValueError("记忆标识与文件名不一致")
            return Note.model_validate({**data, "content": body, "revision": sha256(raw).hexdigest()})
        except (yaml.YAMLError, ValidationError, RecursionError) as exc:
            raise ValueError("记忆文件格式错误") from exc

    def entries(self) -> list[Note]:
        self._check_dir()
        notes = []
        for path in self.directory.glob("*.md"):
            if path.name.casefold() == "memory.md":
                continue
            try:
                notes.append(self.read(path.stem))
            except (OSError, ValueError, LookupError, RecursionError):
                logger.warning("已跳过无法读取的记忆文件 %s", path.name)
        return sorted(notes, key=lambda n: (n.pinned, n.updated_at, n.name), reverse=True)

    def index(self, notes: list[Note]) -> str:
        lines = [n.index_entry()["line"] for n in notes if not n.needs_review]
        full = "".join(lines)
        path = self.directory / "MEMORY.md"
        # 主题是唯一数据源，崩溃或外部手改后可在下次加载时修复索引。
        try:
            checked(path)
            if full or path.exists():
                data = full.encode()
                if not path.exists() or path.stat().st_size != len(data) or path.read_bytes() != data:
                    atomic_write(path, full)
        except (OSError, ValueError):
            logger.warning("记忆索引无法写入，本次使用从主题生成的索引")
        return limited_index(lines)

    def agents(self) -> str:
        rules = self.root / "AGENTS.md"
        if visible(rules):
            try:
                text = rules.read_text(encoding="utf-8-sig").strip()
                if text:
                    return "项目规则 AGENTS.md（不授予工具权限）\n" + text
            except (OSError, UnicodeError):
                logger.warning("AGENTS.md 无法读取，请检查文件权限和编码")
        return ""

    def load_notes(self) -> dict[str, Note]:
        notes = self.entries()
        self.index(notes)
        return {n.name: n for n in notes if not n.needs_review}

    def snapshot(self) -> tuple[str, dict[str, Note]]:
        rules = self.agents()
        try:
            notes = self.load_notes()
        except (OSError, ValueError):
            logger.warning("记忆目录不可用，本轮仅使用项目规则")
            return rules, {}
        index = render_index({n.name: n.index_entry() for n in notes.values()})
        return "\n\n".join(filter(None, (rules, index))), notes

    def review_rewritten(self, session: str, removed_runs: set[str]):
        """只暂停已被回退的自动记忆，其他会话或用户后续修订的内容不受影响。"""
        for note in self.entries():
            if (note.source_session == session and note.source_run in removed_runs
                    and not note.needs_review):
                self.change(note.name, {"needs_review": True}, note.revision)

    def change(self, name: str, values: dict | None, revision: str | None, source: dict | None = None) -> Note | None:
        path = self.path(name)
        now = datetime.now(timezone.utc).isoformat()
        if revision is None:
            if path.exists() or values is None:
                raise Conflict("记忆已存在，请先读取最新内容")
            fields = dict(name=name, created_at=now, version=1)
        else:
            old = self.read(name)
            # 校验原始文件哈希，能够识别用户手改正文但未递增版本号的情况。
            if old.revision != revision:
                raise Conflict("记忆已变化，请刷新后重试")
            fields = old.model_dump()
            fields["version"] += 1
        if values is None:
            path.unlink()
            result = None
        else:
            note = Note.model_validate({**fields, **values, **(source or {}), "updated_at": now})
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write(path, note.markdown())
            result = self.read(name)
        try:
            self.index(self.entries())
        except (OSError, ValueError):
            logger.warning("记忆已修改，索引将在下次加载时重建")
        return result
