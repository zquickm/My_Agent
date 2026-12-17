"""按会话管理后台任务、双队列和独立于浏览器连接的事件分发。"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import uuid4

import anyio
from fastapi import HTTPException
from pydantic import BaseModel, Field

from app import plugins, store
from app.checkpointer import Checkpointer, pending_calls, turn_events, unresolved
from app.agents import TemporaryAgent
from app.events import Event

logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    session_id: str
    content: str = Field(min_length=1)
    skill: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    temporary_agents: tuple[TemporaryAgent, ...] = Field(default=(), max_length=12)

    def skill_input(self) -> tuple[str | None, str | None]:
        if not self.skill and (match := re.match(r"^\s*/([A-Za-z0-9_-]{1,64})(?=\s|$)", self.content)):
            return match.group(1), match.group(0)
        return self.skill, None


@dataclass
class Message:
    request: ChatRequest
    id: str = field(default_factory=lambda: uuid4().hex)

    def dump(self):
        return dict(id=self.id, request=self.request.model_dump(mode="json"))

    @classmethod
    def load(cls, data):
        return cls(ChatRequest.model_validate(data["request"]), data["id"])

    def public(self, queue: str):
        return dict(id=self.id, content=self.request.content, skill=self.request.skill, queue=queue)


sessions: dict[str, "Runtime"] = {}
subscribers: set[asyncio.Queue] = set()


def publish(data: dict):
    """慢连接改由重新订阅并重放历史来追赶，不让一个窗口阻塞所有任务。"""
    if not subscribers:
        return
    frame = "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"
    for queue in tuple(subscribers):
        if queue.full():
            subscribers.discard(queue)
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        else:
            queue.put_nowait(frame)


async def subscribe():
    queue = asyncio.Queue(maxsize=512)
    subscribers.add(queue)
    try:
        snapshot = {sid: rt.state() for sid, rt in sessions.items()}
        yield "data: " + json.dumps({"snapshot": snapshot}, ensure_ascii=False) + "\n\n"
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), 10)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if frame is None:
                return
            yield frame
    finally:
        subscribers.discard(queue)


class Runtime:
    """同一事件循环内同步完成队列变更和任务认领，任何等待都在认领之后。"""

    def __init__(self, sid: str, execute: Callable[["Runtime", ChatRequest], Awaitable[None]]):
        self.sid = sid
        self.execute = execute
        self.next_turn: list[Message] = []
        self.next_step: list[Message] = []
        self.claimed: list[Message] = []
        self.current: Message | None = None
        self.task: asyncio.Task | None = None
        self.open = False
        self.ready = asyncio.Event()
        self.ready.set()
        self.freeze_seq: int | None = None
        self.owner = ""
        self.parked: set[str] = set()
        self.children: set[str] = set()
        self.waiting = False
        self.interrupt_requested = False
        self.failed = False
        self.problem = ""
        self.revision = 0
        self.writer = Checkpointer(sid)
        self.commands = asyncio.Lock()
        self.dispatch_waiters: dict[anyio.CancelScope, bool] = {}
        self.recovering = False
        self.closing = False
        self.last_seq = 0
        self.child_state: dict[str, dict] = {}
        self.versions: dict[str, str] = {}

    async def save(self):
        if self.closing:
            return
        snapshot = None
        if self.current or self.next_turn or not self.ready.is_set():
            snapshot = dict(
                version=1, owner=self.owner, revision=self.revision,
                current=self.current.dump() if self.current else None,
                next_turn=[m.dump() for m in self.next_turn],
                next_step=[m.dump() for m in self.claimed + self.next_step],
                freeze_seq=self.freeze_seq, last_seq=self.last_seq,
                children=dict(self.child_state), versions=dict(self.versions),
                interrupted=self.interrupt_requested,
            )
        await self.writer.save(snapshot)

    async def command(self, action: str, *, request: ChatRequest | None = None,
                      owner: str = "", seq: int = 0, message_id: str = ""):
        """控制消息与发送消息共用一个入口，锁只保护调度变更，不等待模型或工具。"""
        async with self.commands:
            if action == "send" and request:
                self.next_turn.append(Message(request))
                self.schedule()
            else:
                self.control(action, owner, seq, message_id)
            await self.save()
            return self.state()

    async def restore(self, data: dict):
        self.ready.clear()
        self.owner = data["owner"]
        self.revision = data["revision"] + 1
        self.freeze_seq = data["freeze_seq"]
        self.next_turn = [Message.load(m) for m in data["next_turn"]]
        self.child_state = data.get("children", {})
        self.versions = data.get("versions", {})
        if not data["current"]:
            return
        self.current = Message.load(data["current"])
        events = turn_events(await store.load_events(self.sid), self.run_id)
        self.last_seq = events[-1].seq if events else 0
        consumed = {e.payload.get("message_id") for e in events if e.type == "user_steer"}
        self.next_step = [Message.load(m) for m in data["next_step"] if m["id"] not in consumed]
        if any(e.type in {"turn_end", "agent_end"} for e in events):
            self.current = None
            self.next_turn[:0] = self.next_step
            self.next_step.clear()
            self.child_state.clear()
            if self.freeze_seq is None and not self.next_turn:
                self.ready.set()
            await self.save()
            return
        # 重启只重建调度状态，必须由用户主动继续；来源不明的副作用不能自动重做。
        self.open = self.recovering = True
        unknown = [op for op in unresolved(events).values() if op["kind"] != "agent" or op["name"] != "wait_agent"]
        batches = {}
        for event in events:
            p = event.payload
            step = p.get("step")
            if event.type == "operation_end" and p.get("kind") == "model":
                batches[step] = p.get("planned", 0)
            if event.type == "tool_call" and p.get("source") == "model" and step in batches:
                batches[step] -= 1
        if any(batches.values()):
            self.problem = "模型的工具请求没有完整保存，请中断本轮。"
        ended = {e.payload["operation_id"] for e in events if e.type == "operation_end"}
        if any(e.payload.get("operation_id") in ended for e in pending_calls(events)):
            self.problem = "工具调用缺少确认结果，请核验后中断本轮。"
        if self.versions:
            current = {f"{kind}/{item.name}": item.version
                       for kind in ("agent", "tool", "skill") for item in plugins.entries(kind)}
            required = {"agent/default"}
            for event in events:
                p = event.payload
                if event.type == "skill_start":
                    required.add("skill/" + p["name"])
                elif event.type == "tool_call" and p["name"] == "load_skill":
                    required.add("skill/" + str(p["arguments"].get("name")))
            for event in pending_calls(events):
                required.add("tool/" + event.payload["name"])
            if any(current.get(key) != self.versions.get(key) for key in required):
                self.problem = "本轮扩展版本已变化，请核验后中断本轮，避免用新版本执行旧计划。"
        if any(info.get("active") for info in self.child_state.values()):
            self.problem = "子任务缺少完整检查点，已阻止自动重放。请核验后中断本轮。"
        if unknown or data.get("interrupted") or any(e.type == "error" for e in events):
            self.problem = "上次操作没有确认结果。请核验后中断本轮，系统不会自动重试。"
        if self.last_seq < data.get("last_seq", 0):
            self.problem = "会话日志缺失，无法安全恢复，请中断本轮。"

    def wake(self):
        if self.current and not self.task:
            self.task = asyncio.create_task(self.run())

    @property
    def run_id(self):
        return self.current.id if self.current else None

    def state(self):
        status = "running" if self.current else "idle"
        if not self.ready.is_set():
            stopped = ("main" in self.parked or self.waiting) and self.children <= self.parked
            status = "paused" if not self.current or not self.task or stopped else "pausing"
        return dict(status=status, run_id=self.run_id, owner=self.owner, revision=self.revision,
                    freeze_seq=self.freeze_seq, open=self.open, problem=self.problem,
                    queue=[m.public("step") for m in self.next_step] +
                          [m.public("turn") for m in self.next_turn])

    def changed(self):
        self.revision += 1
        publish(dict(session=self.sid, state=self.state()))

    def record(self, event: Event):
        self.last_seq = event.seq
        if event.type == "user_steer":
            # 事件写入成功后才确认消费，取消发生在写入之前时仍可以归还队列。
            self.claimed = [m for m in self.claimed if m.id != event.payload["message_id"]]
        if event.type == "error" or (event.type == "agent_end" and event.payload.get("status") == "interrupted"):
            self.failed = True
        publish(dict(session=self.sid, event=event.model_dump()))

    def schedule(self):
        if not self.closing and not self.current and self.task is None and self.next_turn and self.ready.is_set():
            self.current = self.next_turn.pop(0)
            self.owner = self.current.id
            self.open = True
            self.interrupt_requested = False
            self.failed = False
            self.problem = ""
            self.wake()
        self.changed()

    async def run(self):
        try:
            await self.save()
            await self.execute(self, self.current.request)
        except Exception:
            logger.exception("后台会话运行失败")
            self.failed = True
            self.problem = "后台会话运行失败，请检查服务日志。"
        finally:
            self.open = False
            self.current = None
            self.recovering = False
            self.child_state.clear()
            self.versions.clear()
            self.last_seq = 0
            # 尚未接收的补充指令在异常或中断后交回用户，避免静默丢弃。
            self.next_turn[:0] = self.claimed + self.next_step
            self.claimed.clear()
            self.children.clear()
            self.parked.clear()
            self.waiting = False
            self.next_step.clear()
            if self.failed:
                self.freeze_seq = None
                if self.next_turn:
                    self.ready.clear()
                else:
                    self.ready.set()
            try:
                await self.save()
            finally:
                self.task = None
                if not self.closing:
                    self.schedule()

    @contextmanager
    def dispatch_wait(self, *, steerable: bool):
        """仅撤销尚未取得资源的等待，不取消已启动的操作。"""
        with anyio.CancelScope() as scope:
            self.dispatch_waiters[scope] = steerable
            try:
                yield scope
            finally:
                del self.dispatch_waiters[scope]

    def control(self, action: str, owner: str, seq: int, message_id: str):
        if owner != self.owner:
            raise HTTPException(409, "任务已切换，请刷新状态")
        if action == "pause":
            if not self.current:
                raise HTTPException(409, "任务已经结束")
            if self.ready.is_set():
                self.freeze_seq = seq
                self.ready.clear()
        elif action == "resume":
            if self.problem and self.current:
                raise HTTPException(409, self.problem)
            self.wake()
            self.freeze_seq = None
            self.ready.set()
        else:
            for queue in (self.next_turn, self.next_step):
                item = next((m for m in queue if m.id == message_id), None)
                if not item:
                    continue
                if action == "steer":
                    if not self.open or queue is self.next_step:
                        raise HTTPException(409, "当前任务已收尾或消息已插入")
                    self.next_step.append(item)
                queue.remove(item)
                break
            else:
                raise HTTPException(409, "该消息已被领取或删除")
        for scope, steerable in self.dispatch_waiters.items():
            if action == "pause" or (action == "steer" and steerable):
                scope.cancel()
        self.schedule()

    async def checkpoint(self, key: str, timeout: asyncio.Timeout | None = None):
        """主任务与子任务在操作分发前挂起，挂起时间不占用子任务时限。"""
        while not self.ready.is_set():
            if self.current:
                await self.save()
                if self.ready.is_set():
                    break
            self.parked.add(key)
            self.changed()
            loop = asyncio.get_running_loop()
            start = loop.time()
            deadline = timeout.when() if timeout else None
            if deadline is not None:
                timeout.reschedule(None)
            try:
                await self.ready.wait()
            finally:
                self.parked.discard(key)
                if deadline is not None and not timeout.expired():
                    timeout.reschedule(deadline + loop.time() - start)

    def claim(self):
        self.claimed, self.next_step = self.next_step, []
        if self.claimed:
            self.changed()
        return self.claimed


async def restore_sessions(execute):
    for sid, snapshot in await Checkpointer.load_all():
        rt = Runtime(sid, execute)
        await rt.restore(snapshot)
        sessions[sid] = rt


async def shutdown():
    jobs = []
    for rt in sessions.values():
        rt.closing = True
        rt.ready.clear()
        if rt.task:
            rt.task.cancel()
            jobs.append(rt.task)
    await asyncio.gather(*jobs, return_exceptions=True)
    sessions.clear()
