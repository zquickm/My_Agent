"""为 Agent 提供工具描述和执行接口。"""

import asyncio
from types import ModuleType
from weakref import WeakValueDictionary

import anyio

from app import plugins

MAX_OUTPUT_CHARS = 4000

_locks = WeakValueDictionary()


def resource_lock(name: str) -> asyncio.Lock | None:
    """同一事件循环中，共用资源的工具及其热更新版本使用同一把锁。"""
    entry = plugins.get("tool", name)
    resource = getattr(entry.payload, "EXCLUSIVE_RESOURCE", None) if entry else None
    if not isinstance(resource, str) or not resource.strip():
        return None
    key = (asyncio.get_running_loop(), resource.strip())
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


def _describe(entry: plugins.Entry) -> dict:
    """返回工具的公开元信息和输入参数结构。"""
    module = entry.payload
    assert isinstance(module, ModuleType)

    return {
        "name": entry.name,
        "description": entry.description,
        "version": entry.version,
        "input_schema": module.Args.model_json_schema(),
        "output_schema": {"type": "string"},
    }


def list_tools() -> list[dict]:
    """列出当前已注册工具的描述。"""
    return [_describe(entry) for entry in plugins.entries("tool")]


def get_tool(name: str) -> dict | None:
    """按名称查询工具描述，工具不存在时返回空值。"""
    entry = plugins.get("tool", name)
    return _describe(entry) if entry is not None else None


def openai_schemas() -> list[dict]:
    """生成模型调用接口所需的工具声明。"""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["input_schema"],
            },
        }
        for tool in list_tools()
    ]


async def execute(
    name: str, arguments: dict, allowed: set[str] | None = None, *,
    limiter: anyio.CapacityLimiter | None = None,
) -> str:
    """检查权限与参数，等待同步工具执行结束，并限制返回文本长度。"""
    if allowed is not None and name not in allowed:
        return f"权限拒绝：当前 agent 无权使用工具 {name}"

    entry = plugins.get("tool", name)
    if entry is None:
        return f"未知工具：{name}"

    module = entry.payload
    assert isinstance(module, ModuleType)

    try:
        args = module.Args.model_validate(arguments)
        result = await anyio.to_thread.run_sync(
            module.run, args, abandon_on_cancel=False, limiter=limiter,
        )
        output = str(result)

        if len(output) > MAX_OUTPUT_CHARS:
            return output[:MAX_OUTPUT_CHARS] + (
                f"\n…[输出超长已截断，原始 {len(output)} 字符]"
            )
        return output
    except Exception as exc:
        return f"工具执行出错：{type(exc).__name__}: {exc}"
