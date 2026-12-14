"""按轮装载会话日志，事件写入数据库后再供前端和模型使用。"""
import asyncio
from collections.abc import Awaitable, Callable

from app import store
from app.events import Event


class SessionLog:
    def __init__(
        self, session_id: str, history: list[Event] | None = None, *, child: bool = False,
    ) -> None:
        self.session_id = session_id
        self.child = child
        self.context_scope: str | None = None
        self.final_reasoning: str | None = None
        self.observer: Callable[[Event], Awaitable[None]] | None = None
        self._lock = asyncio.Lock()
        self._seq = history[-1].seq + 1 if history else 1
        # 展示事件单独回放，不进入推理历史，也不复制到新的分支。
        self._events = [ev for ev in history or [] if not ev.type.startswith("subagent_")]

    async def append(self, type_: str, agent: str = "assistant", **payload) -> Event:
        # 并行子任务与主任务共享父会话序号，落库与通知保持同序。
        async with self._lock:
            return await self._record(type_, agent, payload)

    async def _record(self, type_: str, agent: str, payload: dict) -> Event:
        reasoning = payload.pop("reasoning_content", None)
        if type_ == "agent_end":
            reasoning, self.final_reasoning = self.final_reasoning, None
        ev = Event(type=type_, agent=agent, payload=payload, seq=self._seq,
                   reasoning_content=reasoning, context_scope=self.context_scope if reasoning is not None else None)
        self._seq += 1
        # 子会话仅在整轮成功后追加，避免中断留下半条回答。
        if self.child:
            ev.agent = self.session_id
        elif not (type_ in {"subagent_text_delta", "subagent_tool_call", "subagent_tool_result"}
                  and payload.get("temporary")):
            # 临时角色的内部过程只实时显示，主会话仍保留启动、结束与交付结果。
            await store.save_event(self.session_id, ev)
        if not ev.type.startswith("subagent_"):
            self._events.append(ev)
        if self.observer:
            await self.observer(ev)
        return ev

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    @property
    def size(self) -> int:
        return len(self._events)


def to_llm_messages(events: list[Event]) -> list[dict]:
    """将事件流投影为带内部来源标记的模型消息。

    规则：user_message → user 消息；连续 text_delta 合并成一条
    assistant 文本；连续 tool_call 并入同一条 assistant 消息的
    tool_calls；tool_result → role:"tool" 消息。
    一批工具的首个调用或最终回答的结束事件携带模型私有上下文。
    """
    import json
    messages: list[dict] = []
    buf: str | None = None
    pending_calls: list[dict] = []
    context: Event | None = None

    def flush_assistant() -> None:
        nonlocal buf, pending_calls, context
        if buf or pending_calls:
            msg: dict = {"role": "assistant", "content": buf or ""}
            if context is not None:
                if context.reasoning_content is not None:
                    msg["reasoning_content"] = context.reasoning_content
                    msg["_context_scope"] = context.context_scope
                if context.payload.get("source") == "runtime":
                    msg["_runtime"] = True
            if pending_calls:
                msg["tool_calls"] = pending_calls
            messages.append(msg)
        buf, pending_calls, context = None, [], None

    for ev in events:
        if ev.type == "user_message":
            flush_assistant()
            messages.append({"role": "user", "content": ev.payload["content"]})
        elif ev.type == "text_delta":
            buf = (buf or "") + ev.payload["content"]
        elif ev.type == "tool_call":
            if not pending_calls:
                context = ev
            pending_calls.append({
                "id": ev.payload["call_id"],
                "type": "function",
                "function": {
                    "name": ev.payload["name"],
                    "arguments": json.dumps(ev.payload["arguments"], ensure_ascii=False),
                },
            })
        elif ev.type == "tool_result":
            flush_assistant()
            messages.append({
                "role": "tool",
                "tool_call_id": ev.payload["call_id"],
                "content": ev.payload["output"],
            })
        elif ev.type == "agent_end":
            context = ev
            flush_assistant()
    flush_assistant()
    return messages
