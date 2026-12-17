"""发现、刷新工具、技能和智能体，并在对话之间切换版本。"""

import ast
import importlib.util
import inspect
import logging
import re
import sys
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import anyio
import yaml
from anyio.abc import TaskStatus
from pydantic import BaseModel
from watchfiles import awatch

from app import store
from app.agents import AgentHeader, AgentSpec
from app.config import BASE_DIR

TOOL_DIR = BASE_DIR / "app" / "tool_plugins"
AGENT_DIR = BASE_DIR / "agents"
SKILL_DIR = BASE_DIR / "skills"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Entry:
    """保存已生效的版本及其工具模块、技能路径或角色定义。"""

    kind: str
    name: str
    description: str
    version: str
    payload: ModuleType | Path | AgentSpec


class Gate:
    """允许对话并发，并在刷新时等待所有对话结束。"""

    def __init__(self) -> None:
        """初始化空闲状态，允许新对话进入。"""
        self.active = 0
        self.idle = anyio.Event()
        self.idle.set()
        self.accepting = anyio.Event()
        self.accepting.set()

    @asynccontextmanager
    async def turn(self):
        """从响应开始到关闭统计一轮对话，异常或取消也会退出计数。"""
        while not self.accepting.is_set():
            await self.accepting.wait()

        if self.active == 0:
            self.idle = anyio.Event()
        self.active += 1

        try:
            yield
        finally:
            self.active -= 1
            if self.active == 0:
                self.idle.set()

    @asynccontextmanager
    async def refresh(self):
        """暂停接纳新对话，等现有对话结束后独占刷新。"""
        self.accepting = anyio.Event()

        try:
            await self.idle.wait()
            yield
        finally:
            self.accepting.set()


_entries: dict[Path, Entry] = {}
_by_name: dict[tuple[str, str], Entry] = {}


# 后台任务持有发布时的注册表，热更新只替换后续轮次看到的版本。
_pinned: ContextVar[dict | None] = ContextVar("pinned_plugins", default=None)
_users: dict[int, int] = {}
_retired: dict[int, str | ModuleType] = {}


@asynccontextmanager
async def snapshot(gate: Gate):
    async with gate.turn():
        registry = _by_name
        for entry in registry.values():
            key = id(entry)
            _users[key] = _users.get(key, 0) + 1
    token = _pinned.set(registry)
    try:
        yield
    finally:
        _pinned.reset(token)
        for entry in registry.values():
            key = id(entry)
            _users[key] -= 1
            if not _users[key]:
                del _users[key]
                old = _retired.pop(key, None)
                if isinstance(old, ModuleType):
                    _unload(old)


def registry_view():
    pinned = _pinned.get()
    return _by_name if pinned is None else pinned


def get(kind: str, name: str) -> Entry | None:
    """按类型和名称查找当前生效的条目。"""
    return registry_view().get((kind, name))


def entries(kind: str) -> list[Entry]:
    """按名称列出指定类型的条目。"""
    return [
        entry
        for key, entry in sorted(registry_view().items())
        if key[0] == kind
    ]


def _metadata(
    name: object,
    description: object,
    version: object,
) -> tuple[str, str, str]:
    """检查扩展名称、描述和版本声明。"""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("名称须由 1 到 64 个字母、数字、下划线或短横线组成")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("描述不能为空")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("版本须是非空字符串")

    return name, description, version


def _tool_metadata(source: str, path: Path) -> tuple[str, str, str]:
    """读取 Python 文件的顶层常量，比较版本时无需执行模块。"""
    fields = {}
    for node in ast.parse(source, filename=str(path)).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in {
                "NAME", "DESCRIPTION", "VERSION"
            }:
                fields[target.id] = ast.literal_eval(node.value)

    return _metadata(
        fields.get("NAME"),
        fields.get("DESCRIPTION"),
        fields.get("VERSION"),
    )


def _unload(module: ModuleType) -> None:
    """执行可选的同步清理函数，然后从 Python 模块缓存中移除旧实例。"""
    try:
        close = getattr(module, "close", None)
        if inspect.isfunction(close) and not inspect.iscoroutinefunction(close):
            close()
    except Exception:
        logger.exception("工具清理失败 %s", module.__file__)
    finally:
        sys.modules.pop(module.__name__, None)


def _load_tool(path: Path, source: str, fields: tuple[str, str, str]) -> Entry:
    """将已检查的源码装入独立模块，验证工具接口后生成注册条目。"""
    key = f"app.tool_plugins._{path.stem}_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None:
        raise ImportError(path)

    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module

    try:
        exec(compile(source, str(path), "exec"), module.__dict__)

        if (module.NAME, module.DESCRIPTION, module.VERSION) != fields:
            raise ValueError("工具元信息须与顶层声明一致")
        if not isinstance(module.Args, type) or not issubclass(module.Args, BaseModel):
            raise TypeError("Args 必须继承 Pydantic BaseModel")
        module.Args.model_json_schema()

        if (
            not inspect.isfunction(module.run)
            or inspect.iscoroutinefunction(module.run)
            or inspect.isgeneratorfunction(module.run)
            or inspect.isasyncgenfunction(module.run)
        ):
            raise TypeError("run 必须是同步函数")
        inspect.signature(module.run).bind(object())

        close = getattr(module, "close", None)
        if close is not None and (
            not inspect.isfunction(close) or inspect.iscoroutinefunction(close)
        ):
            raise TypeError("close 必须是同步函数")
    except BaseException:
        _unload(module)
        raise

    return Entry("tool", *fields, module)


def _read_markdown(source: str) -> tuple[dict, str]:
    """解析技能与智能体共用的文件头和正文。"""
    lines = source.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError("扩展文件缺少 YAML 文件头")

    end = next(
        (i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"),
        None,
    )
    if end is None:
        raise ValueError("扩展文件的 YAML 文件头未结束")

    fields = yaml.safe_load("".join(lines[1:end]))
    if not isinstance(fields, dict):
        raise ValueError("扩展文件的 YAML 文件头必须是键值映射")

    body = "".join(lines[end + 1:]).strip()
    if not body:
        raise ValueError("扩展正文不能为空")

    return fields, body


async def read_skill_body(entry: Entry) -> str:
    """从磁盘读取本轮选中版本的正文。"""
    assert isinstance(entry.payload, Path)
    old = _retired.get(id(entry))
    if isinstance(old, str):
        return old
    try:
        return await store.load_skill_body(entry.payload, entry.version)
    except RuntimeError:
        # 查库期间可能刚好完成了版本替换。
        old = _retired.get(id(entry))
        if isinstance(old, str):
            return old
        raise


def _read_entry(
    path: Path,
    previous: Entry | None,
    kind: str,
    occupied: set[tuple[str, str]],
) -> tuple[Entry, str | None]:
    """校验文件并返回注册条目，新技能正文只用于本批写盘。"""
    source = path.read_text(encoding="utf-8-sig")
    body = None
    if kind == "tool":
        fields = _tool_metadata(source, path)
    else:
        header, body = _read_markdown(source)
        fields = _metadata(header.get("name"), header.get("description"), header.get("version"))
    name, _, version = fields

    if previous is not None and previous.version == version:
        return previous, None
    if (kind, name) in occupied and (previous is None or previous.name != name):
        raise ValueError(f"{kind} 名称重复：{name}")

    if kind == "tool":
        return _load_tool(path, source, fields), None
    if kind == "agent":
        role = AgentHeader.model_validate(header)
        if role.name == "fork":
            raise ValueError("fork 是创建模式，请使用其他角色名")
        assert body is not None
        return Entry("agent", *fields, role.spec(body, role.model, role.reasoning_effort)), None
    return Entry("skill", *fields, path), body


async def refresh_tools(changed: set[Path] | None = None) -> None:
    """合并本批增删改，保存清单后发布新注册表并清理旧模块。"""
    global _entries, _by_name

    files = {path: "tool" for path in TOOL_DIR.glob("*_tool.py") if path.is_file()}
    files.update({
        path: "skill" for path in SKILL_DIR.glob("*/SKILL.md") if path.is_file()
    })

    files.update({
        path: "agent" for path in AGENT_DIR.glob("*/AGENT.md") if path.is_file()
    })
    previous = _entries
    pending = {path: entry for path, entry in previous.items() if path in files}
    occupied = {(entry.kind, entry.name) for entry in pending.values()}

    skill_updates: list[tuple[str, str, str]] = []
    for path, kind in sorted(files.items()):
        old = pending.get(path)
        if old is not None and changed is not None and not (
            path in changed or any(parent in changed for parent in path.parents)
        ):
            continue

        try:
            entry, body = _read_entry(path, old, kind, occupied)
        except Exception:
            logger.exception("扩展加载失败，保留可用的上一版 %s", path)
            continue

        if old is not None:
            occupied.discard((old.kind, old.name))
        occupied.add((entry.kind, entry.name))
        pending[path] = entry
        if body is not None:
            skill_updates.append((str(path), entry.version, body))

    if changed is not None and pending == previous:
        return

    with anyio.CancelScope(shield=True):
        try:
            # 只在版本即将被替换且仍有任务引用时保留旧正文，正常请求继续按需读取。
            for path, entry in previous.items():
                if entry.kind == "skill" and pending.get(path) is not entry and id(entry) in _users:
                    body = await store.load_skill_body(path, entry.version)
                    if id(entry) in _users:
                        _retired[id(entry)] = body
            await store.save_plugin_manifest(
                [
                    (entry.kind, entry.name, str(path), entry.version)
                    for path, entry in pending.items()
                ],
                skill_updates,
            )
        except BaseException:
            for path, entry in pending.items():
                if previous.get(path) is not entry and isinstance(entry.payload, ModuleType):
                    _unload(entry.payload)
            raise

        _entries = pending
        _by_name = {(entry.kind, entry.name): entry for entry in pending.values()}

        for path, entry in previous.items():
            if pending.get(path) is not entry and isinstance(entry.payload, ModuleType):
                if id(entry) in _users:
                    _retired[id(entry)] = entry.payload
                else:
                    _unload(entry.payload)


async def watch_plugins(gate: Gate, *, task_status: TaskStatus[None]) -> None:
    """先建立监听再扫描，之后合并文件事件并在对话空闲时刷新。"""
    TOOL_DIR.mkdir(parents=True, exist_ok=True)
    SKILL_DIR.mkdir(parents=True, exist_ok=True)

    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    watcher = awatch(
        AGENT_DIR,
        TOOL_DIR,
        SKILL_DIR,
        debounce=250,
        step=80,
        rust_timeout=300,
        yield_on_timeout=True,
    )

    async with aclosing(watcher):
        await anext(watcher)
        await refresh_tools()
        task_status.started()

        async for changes in watcher:
            if changes:
                try:
                    async with gate.refresh():
                        await refresh_tools({Path(path) for _, path in changes})
                except Exception:
                    logger.exception("扩展刷新失败")


def close_plugins() -> None:
    """服务停止后清理模块和内存注册表，保留 SQLite 中的成功清单。"""
    for entry in _entries.values():
        if isinstance(entry.payload, ModuleType):
            _unload(entry.payload)
    _entries.clear()
    _by_name.clear()
