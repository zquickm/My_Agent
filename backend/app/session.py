"""按轮装载会话日志，事件写入数据库后再供前端和模型使用。"""
import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4
from collections.abc import Awaitable, Callable

import anyio

from app import store
from app.events import Event
from app.runtime import Runtime


async def finish_on_cancel(work):
    """取消调用方时，等待已经开始的写入或同步工具完成。"""
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            task.result()
        raise


class SessionLog:
    def __init__(
        self, session_id: str, history: list[Event] | None = None, *, child: bool = False,
    ) -> None:
        self.session_id = session_id
        self.child = child
        self.resuming = False
        self.turn_offset = 0
        self.runtime: Runtime | None = None
        self.timeout: asyncio.Timeout | None = None
        self.run_id: str | None = None
        self.operation_id: str | None = None
        self.step = 0
        self.in_step = False
        self.scope = (session_id, "main")
        self.temporary = child
        self.context_scope: str | None = None
        self.token_anchor = next((ev.token_anchor for ev in reversed(history or []) if ev.token_anchor), None)
        self.final_reasoning: str | None = None
        self.observer: Callable[[Event], Awaitable[None]] | None = None
        self._lock = asyncio.Lock()
        self._seq = history[-1].seq + 1 if history else 1
        # 展示事件单独回放，不进入推理历史，也不复制到新的分支。
        self._events = [ev for ev in history or [] if ev.type != "context_usage" and not ev.type.startswith("subagent_")]

    async def boundary(self):
        if not self.runtime:
            return
        child = self.runtime.child_state.get(self.session_id) if self.child else None
        if child and not self.temporary and not self.runtime.ready.is_set():
            # 只在挂起时保存预设角色的私有状态，临时角色的内部历史不得落盘。
            remaining = self.timeout.when() - asyncio.get_running_loop().time()
            child.update(active=False, remaining=remaining, start=self.turn_offset,
                         events=[e.model_dump() | {"payload": store._stored_payload(e)} for e in self._events])
        await self.runtime.checkpoint(self.scope[1], self.timeout)
        if child and "events" in child:
            child.pop("events")
            child["active"] = True
            await self.runtime.save()
            await self.boundary()

    @asynccontextmanager
    async def operation(self, kind: str, name: str, *, call_id: str | None = None,
                        operation_id: str | None = None, resume: bool = False):
        """分发许可取得后记录操作身份，流式片段和工具结果归入同一次操作。"""
        if not self.runtime:
            yield {}
            return
        self.operation_id = operation_id or uuid4().hex
        result = {"status": "completed"}
        try:
            if not resume:
                await self.append("operation_start", kind=kind, name=name, call_id=call_id)
            yield result
        except BaseException as exc:
            result["status"] = "interrupted" if isinstance(exc, asyncio.CancelledError) else "failed"
            raise
        finally:
            if not self.runtime.closing:
                await self.append("operation_end", kind=kind, name=name, call_id=call_id, **result)
            self.operation_id = None

    async def append(self, type_: str, agent: str = "assistant", **payload) -> Event:
        # 并行子任务与主任务共享父会话序号，落库与通知保持同序。
        async with self._lock:
            return await finish_on_cancel(self._record(type_, agent, payload))

    async def _record(self, type_: str, agent: str, payload: dict) -> Event:
        if self.run_id and not type_.startswith("subagent_") and (self.runtime or type_ != "agent_end"):
            payload.setdefault("run_id", self.run_id)
            if self.operation_id:
                payload.setdefault("operation_id", self.operation_id)
            if type_ == "step_start":
                self.step += 1
                self.in_step = True
            if self.in_step:
                payload["step"] = self.step
            if type_ == "step_end":
                self.in_step = False
        reasoning = payload.pop("reasoning_content", None)
        if type_ == "agent_end":
            reasoning = None if payload.get("status") == "interrupted" else self.final_reasoning
            self.final_reasoning = None
        skill_body = payload.pop("skill_body", None)
        memory_update = payload.pop("memory_update", None)
        ev = Event(type=type_, agent=agent, payload=payload, seq=self._seq,
                   skill_body=skill_body, memory_update=memory_update,
                   token_anchor=self.token_anchor if type_ == "agent_end" else None,
                   reasoning_content=reasoning, context_scope=self.context_scope if reasoning is not None else None)
        self._seq += 1
        # 子会话仅在整轮成功后追加，避免中断留下半条回答。
        if self.child:
            ev.agent = self.session_id
        elif not (type_ in {"subagent_text_delta", "subagent_tool_call", "subagent_tool_result"}
                  and payload.get("temporary")):
            # 临时角色的内部过程只实时显示，主会话仍保留启动、结束与交付结果。
            await store.save_event(self.session_id, ev)
        if ev.type != "context_usage" and not ev.type.startswith("subagent_"):
            self._events.append(ev)
        if self.runtime and not self.child:
            self.runtime.record(ev)
        if self.observer and not (self.runtime and self.runtime.closing):
            await self.observer(ev)
        return ev

    async def close_pending_calls(self, start: int) -> None:
        """补齐本轮中断的工具调用和显式技能加载。"""
        pending: dict[str, Event] = {}
        for event in self._events[start:]:
            call_id = event.payload.get("call_id")
            if call_id is None:
                continue
            if event.type in {"tool_call", "skill_start"}:
                pending[call_id] = event
            elif event.type in {"tool_result", "skill_end"}:
                pending.pop(call_id, None)

        for call_id, event in pending.items():
            name = event.payload["name"]
            if event.type == "skill_start":
                await self.append(
                    "skill_end", call_id=call_id, name=name, source="user",
                    failed=True, status="interrupted", message="本轮已中断，技能未加载完成。",
                )
                continue
            await self.append(
                "tool_result",
                call_id=call_id,
                name=name,
                failed=True,
                status="interrupted",
                output="本轮已中断，未取得工具结果。",
            )

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    def events_from(self, offset: int) -> list[Event]:
        """每个推理步骤只复制当前轮的事件。"""
        return self._events[offset:]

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
        if ev.type in {"user_message", "user_steer"}:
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
        elif ev.type == "agent_end" or (ev.type == "step_end" and ev.reasoning_content is not None):
            context = ev
            flush_assistant()
    flush_assistant()
    return messages
