"""一个主对话轮次拥有一个管理器。运行任务留在内存，成功的子会话轮次写入数据库。"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app import llm, plugins, store
from app.agents import DEFAULT_CHILD, DEFAULT_PROMPT, AgentSpec, TemporaryAgent
from app.compaction import compactions
from app.config import SUBAGENT_TIMEOUT_SECONDS
from app.events import Event
from app.session import SessionLog
from app.runtime import Runtime

logger = logging.getLogger(__name__)
MAX_REPORT_CHARS = 6000


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    agent_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class FollowUp(Target):
    message: str = Field(min_length=1, max_length=16000)


class Spawn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: str = Field(default=DEFAULT_CHILD, min_length=1)
    mode: Literal["spawn", "fork"] = Field(default="spawn", description="spawn 独立开始，fork 复制本批委派前的对话历史")
    task: str = Field(min_length=1, max_length=16000)


CONTROLS = {
    "spawn_agent": (Spawn, "选择角色和创建模式委派任务。返回子会话编号。"),
    "wait_agent": (Target, "等待本轮已启动的任务并取回结果。"),
    "send_message": (FollowUp, "向已结束的子智能体追加任务，复用其历史，随后需要等待结果。"),
    "interrupt_agent": (Target, "中断本轮指定的子任务。"),
}


def default_spec() -> AgentSpec:
    default = plugins.get("agent", "default")
    if default and isinstance(default.payload, AgentSpec):
        return default.payload
    return AgentSpec(DEFAULT_PROMPT)


def available_roles() -> dict[str, plugins.Entry]:
    """只读取已注册的可委派预设，临时角色由本轮管理器另行添加。"""
    return {e.name: e for e in plugins.entries("agent") if e.name != "default"}


class AgentManager:
    """管理当前轮主任务和直接子任务，不接受模型提供的父会话编号。"""

    def __init__(
        self, parent: str, limit: int = 4, timeout: float = SUBAGENT_TIMEOUT_SECONDS, *,
        temporary_agents: tuple[TemporaryAgent, ...] = (),
    ):
        self.runtime: Runtime | None = None
        self.run_id = uuid4().hex
        self.main_task: asyncio.Task[None] | None = None
        self.stopping = False
        self.parent = parent
        self.limit = limit
        self.timeout = timeout
        self.parent_spec = default_spec()
        self.roles = available_roles()
        self.temporary_names: set[str] = set()
        self.temporary_history: dict[str, tuple[str, list[Event]]] = {}
        for item in temporary_agents:
            if item.name in {"default", "fork", DEFAULT_CHILD} or item.name in self.roles:
                raise ValueError(f"临时角色名称重复或已保留：{item.name}")
            self.roles[item.name] = plugins.Entry(
                "agent", item.name, item.description, "temporary", item.spec(item.prompt),
            )
            self.temporary_names.add(item.name)
        self.jobs: dict[str, asyncio.Task[dict]] = {}
        self.run_ids: dict[str, str] = {}
        self.observer: Callable[[Event], Awaitable[None]] | None = None
        # 完成执行和主智能体取回结果是两件事，快任务也必须保留待收取状态。
        self.pending: set[str] = set()

    @property
    def can_delegate(self) -> bool:
        """启动和收取结果必须成对开放。"""
        return bool(self.roles) and self.parent_spec.disallowed_tools.isdisjoint({"spawn_agent", "wait_agent"})

    def schemas(self) -> list[dict]:
        """构建当前可用的角色目录和控制工具。"""
        if not self.can_delegate:
            return []
        result = []
        for name, (args, description) in CONTROLS.items():
            if name in self.parent_spec.disallowed_tools:
                continue
            params = args.model_json_schema()
            if args is Spawn:
                params["properties"]["role"]["enum"] = list(self.roles)
                if DEFAULT_CHILD not in self.roles:
                    params["properties"]["role"].pop("default", None)
                    params["required"].append("role")
                description += " 可选角色：" + "；".join(
                    f"{role.name}（{role.description}）" for role in self.roles.values()
                )
            result.append({"type": "function", "function": {
                "name": name, "description": description, "parameters": params,
            }})
        return result

    async def call(self, name: str, arguments: dict, *, snapshot: list[Event] | None = None) -> str:
        """校验并调度请求，工具调用失败时让主模型看见原因。"""
        try:
            if not self.can_delegate or name in self.parent_spec.disallowed_tools:
                raise ValueError("当前主角色禁止此委派操作")
            args = CONTROLS[name][0].model_validate(arguments)
            if isinstance(args, Spawn):
                history = []
                if args.mode == "fork":
                    source = snapshot if snapshot is not None else await store.load_events(self.parent)
                    # 分支不复制主会话的私有技能和项目索引，避免经子任务检查点再次落盘。
                    history = [e.model_copy(update={"skill_body": None, "memory_update": None}) for e in source]
                result = self._start(uuid4().hex, args.role, args.task, history, mode=args.mode)
            elif isinstance(args, FollowUp):
                self._check_idle(args.agent_id)
                if args.agent_id in self.temporary_history:
                    role, history = self.temporary_history[args.agent_id]
                else:
                    role, history = await store.load_child(self.parent, args.agent_id)
                    if role in self.temporary_names:
                        raise ValueError("临时角色不能接管已保存的预设会话")
                result = self._start(args.agent_id, role, args.message, history)
            else:
                job = self.jobs.get(args.agent_id)
                if job is None:
                    raise ValueError("本轮没有这个任务")
                if name == "interrupt_agent" and args.agent_id in self.run_ids:
                    self.interrupt(args.agent_id, self.run_ids[args.agent_id])
                if self.runtime:
                    self.runtime.waiting = True
                    self.runtime.changed()
                try:
                    await asyncio.wait([job])
                finally:
                    if self.runtime:
                        self.runtime.waiting = False
                        self.runtime.changed()
                result = {"agent_id": args.agent_id}
                if job.cancelled():
                    result["status"] = "interrupted"
                else:
                    result.update(job.result())
                self.pending.discard(args.agent_id)
                if self.runtime:
                    self.runtime.child_state.pop(args.agent_id, None)
        except ValueError as exc:
            result = {"status": "error", "message": str(exc)}
        return json.dumps(result, ensure_ascii=False)

    def _check_idle(self, child: str) -> None:
        if child in self.pending:
            raise ValueError("请先等待或中断当前任务，再给该子智能体追加任务")

    def _start(
        self, child: str, role: str, message: str, history: list[Event], *, mode: str | None = None,
    ) -> dict:
        """检查与占用名额之间没有异步等待，避免同时启动越过上限。"""
        self._check_idle(child)
        if role not in self.roles:
            raise ValueError("角色不存在或禁止委派")
        if sum(not job.done() for job in self.jobs.values()) >= self.limit:
            raise ValueError("子任务并发已满，请先等待已有任务")
        log = SessionLog(child, list(history), child=True)
        log.scope = (self.parent, child)
        log.temporary = role in self.temporary_names
        self.run_ids[child] = uuid4().hex
        log.run_id = self.run_ids[child]
        log.runtime = self.runtime
        if self.runtime:
            self.runtime.children.add(child)
            self.runtime.child_state[child] = dict(role=role, mode=mode, run_id=log.run_id,
                                                   version=self.roles[role].version, active=True)
        self.jobs[child] = asyncio.create_task(self._monitored(log, self.roles[role], message, mode))
        self.pending.add(child)
        return {"agent_id": child, "role": role, "status": "started", "mode": mode or "resume",
                "run_id": self.run_ids[child]}

    def restore_children(self):
        """重建等待关系，已完成的子任务只交付结果，不重复委派。"""
        for child, saved in self.runtime.child_state.items():
            self.pending.add(child)
            if "result" in saved:
                future = asyncio.get_running_loop().create_future()
                future.set_result(saved["result"])
                self.jobs[child] = future
                continue
            role = self.roles.get(saved["role"])
            if role is None or role.version != saved["version"] or "events" not in saved:
                raise llm.TurnError("子任务版本或检查点不匹配，无法安全恢复。")
            log = SessionLog(child, [store._restore_event(dict(e, payload=e["payload"].copy()))
                                     for e in saved["events"]], child=True)
            log.temporary = False
            log.runtime = self.runtime
            log.scope = (self.parent, child)
            log.run_id = self.run_ids[child] = saved["run_id"]
            log.resuming = True
            self.runtime.children.add(child)
            self.jobs[child] = asyncio.create_task(self._monitored(log, role, "", saved["mode"]))

    def interrupt(self, agent_id: str, run_id: str) -> bool:
        """中断主智能体或指定子智能体的当前运行实例。"""
        if agent_id == "main":
            task = self.main_task
            current_run_id = self.run_id
        else:
            task = self.jobs.get(agent_id)
            current_run_id = self.run_ids.get(agent_id)

        if run_id != current_run_id or task is None or task.done():
            return False
        if task.cancelling():
            return True
        if not task.cancel():
            return False

        if agent_id == "main":
            self.stopping = True
            self.cancel_children()
        return True

    def cancel_children(self) -> None:
        """取消仍在运行的子任务。"""
        for child in self.run_ids:
            job = self.jobs[child]
            if not job.done() and not job.cancelling():
                job.cancel()

    async def _monitored(
        self, log: SessionLog, role: plugins.Entry, message: str, mode: str | None,
    ) -> dict:
        child = log.session_id
        run_id = self.run_ids[child]

        async def notify(kind: str, payload: dict) -> None:
            if not self.observer or (self.runtime and self.runtime.closing):
                return
            await self.observer(Event(
                agent=child, type="subagent_" + kind,
                payload={**payload, "agent_id": child, "run_id": run_id,
                         "temporary": role.name in self.temporary_names},
            ))

        async def forward(event: Event) -> None:
            # 最终状态必须等到结果验证及持久化都成功后才发送。
            if event.type in {"agent_start", "text_delta", "tool_call", "tool_result"}:
                await notify(event.type.removeprefix("agent_"), event.payload)

        log.observer = forward
        result = {"status": "interrupted"}
        try:
            result = await self._run(log, role, message, mode)
            return result
        finally:
            # 结果已确定，发送结束事件期间仍允许收取结果，但不再接受取消。
            self.run_ids.pop(child, None)
            if self.runtime and not self.runtime.closing:
                if not log.temporary:
                    self.runtime.child_state[child] = {"result": result}
                    await self.runtime.save()
                self.runtime.children.discard(child)
                self.runtime.changed()
            if log.temporary or result["status"] != "completed":
                await compactions.cancel(*log.scope)
            await notify("end", {"status": result["status"], "message": result.get("message", "")})

    async def _run(
        self, log: SessionLog, role: plugins.Entry, message: str, mode: str | None,
    ) -> dict:
        """子智能体复用同一循环，只把最终文本回传给主智能体。"""
        from app.loop import run_turn

        assert isinstance(role.payload, AgentSpec)
        saved = self.runtime.child_state[log.session_id] if log.resuming else {}
        start = log.turn_offset = saved.get("start", log.size)
        if self.runtime:
            await self.runtime.save()
        try:
            async with asyncio.timeout(saved.get("remaining", self.timeout)) as timeout:
                log.timeout = timeout
                if not log.resuming:
                    await log.append("turn_start")
                    await log.append("user_message", content=message)
                try:
                    spec = role.payload.inherit(self.parent_spec)
                except ValueError as exc:
                    raise llm.TurnError(str(exc)) from exc
                if not log.resuming:
                    await log.append("agent_start", role=role.name, version=role.version, mode=mode or "resume",
                                     model=spec.model, reasoning_effort=spec.reasoning_effort)
                async with aclosing(run_turn(log, spec=spec)) as frames:
                    async for _ in frames:
                        pass
                await log.append("agent_end")
                await log.append("turn_end", status="completed")
                events = log.events[start:]
                # 工具调用前的中间说明不作为最终答案回传。
                last_result = max((i for i, ev in enumerate(events) if ev.type == "tool_result"), default=-1)
                answer = "".join(ev.payload["content"] for ev in events[last_result + 1:] if ev.type == "text_delta")
                if not answer.strip():
                    raise llm.TurnError("子智能体没有返回文本")
                if role.name in self.temporary_names:
                    self.temporary_history[log.session_id] = (role.name, log.events)
                else:
                    # 提交子会话后无法撤销，先关闭本轮的中断入口。
                    self.run_ids.pop(log.session_id, None)
                    await store.save_child_turn(
                        self.parent, log.session_id, role.name, role.version,
                        log.events if mode == "fork" else events,
                    )
                return {"status": "completed", "answer": answer[:MAX_REPORT_CHARS],
                        "truncated": len(answer) > MAX_REPORT_CHARS}
        except TimeoutError:
            return {"status": "timeout", "message": f"子任务超过 {self.timeout:g} 秒的执行时限。"}
        except Exception as exc:
            logger.exception("子智能体运行失败 %s", log.session_id)
            return {"status": "error", "message": llm.error_message(exc)}

    async def close(self) -> None:
        """退出主对话轮次前停止并回收剩余任务。"""
        self.cancel_children()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)
        self.jobs.clear()
        self.run_ids.clear()
        self.pending.clear()
        self.temporary_history.clear()
