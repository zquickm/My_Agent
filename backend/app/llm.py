"""LLM 客户端：OpenAI 兼容接口的薄封装。

stream_completion 负责协议细节：把流里的文本增量和
tool_call 参数碎片重装成完整对象，交给上层（loop.py）。
"""
import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from hashlib import sha256

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, BadRequestError, OpenAIError

from app import models
from app.config import API_KEY, BASE_URL
from app.token_counter import Usage

logger = logging.getLogger(__name__)
client = AsyncOpenAI(api_key=API_KEY, base_url=BASE_URL)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMChunk:
    text: str | None = None
    finish: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage | None = None
    downgraded: bool = False
    context_scope: str | None = field(default=None, repr=False)
    reasoning_content: str | None = field(default=None, repr=False)


class TurnError(RuntimeError):
    """可以安全展示给用户的本轮执行错误。"""


class InvalidSummary(TurnError):
    """摘要缺失、截断或未缩短，可改用独立请求重试。"""


def error_message(exc: Exception) -> str:
    """将常见模型异常转换为可公开的提示，避免泄露请求体和密钥。"""
    if isinstance(exc, TurnError):
        return str(exc)
    if isinstance(exc, APIStatusError):
        if exc.status_code == 400 and "reasoning_content" in str(exc):
            return "模型接口拒绝了缺少思考上下文的请求（HTTP 400），请新建对话重试。"
        reason = {
            400: "请求参数或对话历史不符合模型要求", 401: "请检查模型密钥",
            402: "模型账户余额不足", 403: "当前账户无权访问此模型",
            404: "请检查模型名称和接口地址", 429: "请求过于频繁，请稍后重试",
        }.get(exc.status_code, "请检查模型服务状态")
        return f"模型接口错误（HTTP {exc.status_code}），{reason}。"
    if isinstance(exc, APIConnectionError):
        return "无法连接模型服务，请检查网络和接口地址。"
    return f"执行失败（{type(exc).__name__}），请查看后端日志。"


def context_scope(model: str) -> str:
    """专有上下文只传回相同地址的相同模型。"""
    return sha256(json.dumps([BASE_URL, model]).encode()).hexdigest()


async def _close_stream(stream) -> None:
    close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
    if close is not None:
        closed = close()
        if inspect.isawaitable(closed):
            await closed


def prepare_messages(messages: list[dict], tools_schema: list[dict] | None,
                     model: str, effort: str | None) -> tuple[list[dict], bool]:
    """计量和发送共用同一套私有字段过滤规则。"""
    config = models.get_model(model)
    scope = context_scope(model)
    replay = config.replay_reasoning and effort != "off" and bool(tools_schema)
    prepared = []
    has_runtime = False
    for original in messages:
        message = original.copy()
        origin = message.pop("_context_scope", None)
        reasoning = message.pop("reasoning_content", None)
        runtime = message.pop("_runtime", False)
        if replay and message["role"] == "assistant":
            if runtime:
                has_runtime = True
                message["reasoning_content"] = ""
            elif origin == scope and reasoning is not None:
                message["reasoning_content"] = reasoning
        prepared.append(message)

    return prepared, has_runtime


def model_options(model: str, effort: str | None, tools_schema: list[dict] | None) -> dict:
    """主请求和摘要请求共用工具声明、思考开关和强度。"""
    reasoning = models.get_model(model).reasoning
    thinking = reasoning and reasoning.format == "thinking"
    params = {"model": model}
    if tools_schema:
        params["tools"] = tools_schema
    if thinking:
        params["extra_body"] = {"thinking": {"type": "disabled" if effort == "off" else "enabled"}}
    if effort is not None and not (thinking and effort == "off"):
        params["reasoning_effort"] = effort
    return params


async def stream_completion(
    messages: list[dict], tools_schema: list[dict] | None = None, *,
    model: str | None = None, reasoning_effort: str | None = None,
) -> AsyncIterator[LLMChunk]:
    model, effort = models.resolve_model(model, reasoning_effort)
    config = models.get_model(model)
    scope = context_scope(model)
    thinking = config.reasoning and config.reasoning.format == "thinking"
    prepared, has_runtime = prepare_messages(messages, tools_schema, model, effort)
    downgraded = False
    params = model_options(model, effort, tools_schema)
    params.update(stream=True, messages=prepared)
    if config.context:
        reserved = models.catalog.compaction.reserve(config.context.max_context_window)
        params["max_tokens"] = min(reserved, config.context.max_output_tokens)
    if config.stream_usage:
        params["stream_options"] = {"include_usage": True}
    try:
        stream = await client.chat.completions.create(**params)
    except BadRequestError as exc:
        # 只对自动补收记录引起的协议问题尝试一次降级。
        if not (thinking and has_runtime and "reasoning_content" in str(exc)):
            raise
        downgraded = True
        params.pop("reasoning_effort", None)
        params["extra_body"] = {"thinking": {"type": "disabled"}}
        params["messages"] = [{k: v for k, v in m.items() if k != "reasoning_content"} for m in prepared]
        stream = await client.chat.completions.create(**params)
    save_reasoning = config.replay_reasoning and effort != "off" and bool(tools_schema) and not downgraded
    pending: dict[int, dict] = {}   # 参数碎片装配台：index -> {id, name, args}
    reasoning: list[str] = []

    try:
        async for chunk in stream:
            # 兼容用量与结束标记同帧，以及独立的空选项用量帧。
            usage = Usage.read(getattr(chunk, "usage", None))
            if usage is not None:
                yield LLMChunk(usage=usage, downgraded=downgraded)
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            fragment = getattr(delta, "reasoning_content", None)
            if isinstance(fragment, str):
                reasoning.append(fragment)
            if delta.content:
                yield LLMChunk(text=delta.content)
            for tc in delta.tool_calls or []:
                slot = pending.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function.arguments:
                        slot["args"] += tc.function.arguments
            if choice.finish_reason:
                calls = []
                for s in pending.values():
                    try:
                        args = json.loads(s["args"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    calls.append(ToolCall(id=s["id"], name=s["name"], arguments=args))
                yield LLMChunk(
                    finish=choice.finish_reason, tool_calls=calls,
                    context_scope=scope, reasoning_content="".join(reasoning) if reasoning and save_reasoning else None,
                )
    except BaseException:
        # 清理失败不能覆盖取消信号或原始的推理异常。
        try:
            await _close_stream(stream)
        except Exception as exc:
            logger.warning("关闭模型流失败：%s", type(exc).__name__)
        raise
    else:
        await _close_stream(stream)


async def summarize_history(messages: list[dict], model: str, limit: int, *,
                            tools_schema: list[dict], effort: str | None) -> tuple[str, Usage | None]:
    """工具定义只用于对齐前缀，摘要响应绝不进入工具执行循环。"""
    params = model_options(model, effort, tools_schema)
    params.update(messages=messages, stream=False, max_tokens=limit)
    result = await client.with_options(max_retries=0).chat.completions.create(**params)
    choice = result.choices[0] if result.choices else None
    if not choice:
        raise InvalidSummary("摘要模型未返回结果")
    if choice.finish_reason == "length":
        raise InvalidSummary("摘要输出被截断")
    if choice.finish_reason not in ("stop", "tool_calls", "function_call"):
        raise TurnError("摘要模型异常结束")
    # 只读取正文，工具调用、函数调用和思考字段都不进入摘要或执行循环。
    content = choice.message.content
    if not isinstance(content, str) or not content.strip():
        raise InvalidSummary("摘要正文为空")
    return content.strip(), Usage.read(getattr(result, "usage", None))


async def summarize_title(content: str, *, model: str | None = None) -> str:
    if not content.strip():
        return ""
    try:
        async with asyncio.timeout(8):
            result = await client.with_options(max_retries=0).chat.completions.create(
                model=model or models.catalog.default_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "把用户的第一条消息概括成一个简短的会话标题。"
                            "用与用户相同的语言，保留任务和关键对象。"
                            "只输出一行标题，不超过30个字符，不加引号，不回答用户。"
                        ),
                    },
                    {"role": "user", "content": content},
                ],
                stream=False,
            )
    except (OpenAIError, TimeoutError):
        return ""
    title = result.choices[0].message.content if result.choices else None
    return " ".join((title or "").split()).strip("“”《》\"'")[:30]
