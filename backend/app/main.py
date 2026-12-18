"""提供聊天流、项目管理、会话操作和扩展清单。"""

import asyncio
import logging
import re
import subprocess
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import anyio
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from app import llm, models, plugins, runtime, store, tools
from app.runtime import ChatRequest, Runtime
from app.checkpointer import turn_events
from app.agent_manager import AgentManager, available_roles, default_spec
from app.agents import AgentSpec
from app.events import Event, sse
from app.compaction import compactions
from app.workspace import project_root
from app.loop import run_turn
from app.session import SessionLog, finish_on_cancel
from app.memory.api import router as memory_router
from app.memory.project import ProjectMemory


@asynccontextmanager
async def lifespan(app: FastAPI):
    """初始化数据库，管理监听任务，并在服务关闭时清理扩展。"""
    await store.init_db()
    gate = plugins.Gate()
    app.state.plugin_gate = gate

    try:
        async with anyio.create_task_group() as tasks:
            await tasks.start(plugins.watch_plugins, gate)
            await runtime.restore_sessions(execute_run)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
    finally:
        await runtime.shutdown()
        await compactions.cancel()
        plugins.close_plugins()


_active_sessions: set[str] = set()
_managers: dict[str, AgentManager] = {}


@contextmanager
def claim_session(session_id: str):
    # 回复和删除互斥，避免删除后继续写入流式事件。
    rt = runtime.sessions.get(session_id)
    if session_id in _active_sessions or (rt and (rt.task or rt.next_turn or not rt.ready.is_set())):
        raise HTTPException(409, "该对话正在处理，请稍后再试")
    _active_sessions.add(session_id)
    try:
        yield
    finally:
        _active_sessions.remove(session_id)


class ChatStream(StreamingResponse):
    """将对话计数绑定到流式响应的生命周期。"""

    def __init__(
        self, body: AsyncGenerator[str, None], gate: plugins.Gate, session_id: str,
    ):
        """保存聊天生成器，以及用于协调刷新的对话入口。"""
        super().__init__(body, media_type="text/event-stream")
        self.body = body
        self.gate = gate
        self.session_id = session_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """并行监听客户端断连和发送聊天流。"""
        with claim_session(self.session_id):
            if not await store.has_session(self.session_id):
                raise HTTPException(404, "对话不存在")
            async with anyio.create_task_group() as tasks:
                async def pump() -> None:
                    """发送聊天流，结束后关闭断连监听。"""
                    try:
                        await self.stream_response(send)
                    except OSError:
                        pass
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(pump)
                await self.listen_for_disconnect(receive)
                tasks.cancel_scope.cancel()

    async def stream_response(self, send: Send) -> None:
        """在流结束、异常或断连时关闭生成器，再退出对话计数。"""
        async with self.gate.turn():
            try:
                await super().stream_response(send)
            finally:
                with anyio.CancelScope(shield=True):
                    await self.body.aclose()


app = FastAPI(title="My_Agent", lifespan=lifespan)
app.include_router(memory_router)


class NewSessionRequest(BaseModel):
    project_id: int = Field(ge=1, le=2**63 - 1)


class PinRequest(BaseModel):
    pinned: bool


def pick_directory() -> Path | None:
    script = """
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
$dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
$dialog.ShowNewFolderButton = $false
try {
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::WriteLine($dialog.SelectedPath)
    }
} finally {
    $dialog.Dispose()
}
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
        capture_output=True, encoding="utf-8", check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    selected = result.stdout.rstrip("\r\n")
    if not selected:
        return None
    folder = Path(selected).resolve(strict=True)
    if not folder.is_dir():
        raise NotADirectoryError
    return folder


@app.get("/api/projects")
async def projects():
    return await store.list_projects()


@app.post("/api/projects/pick")
async def pick_project(request: Request):
    # 原生窗口只能由这台电脑上的同源页面打开。
    if (
        request.client is None
        or request.client.host not in {"127.0.0.1", "::1"}
        or request.headers.get("sec-fetch-site") != "same-origin"
        or not re.fullmatch(
            r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?",
            request.headers.get("origin", ""),
        )
    ):
        raise HTTPException(403, "请从本机浏览器打开项目选择器")
    try:
        folder = await anyio.to_thread.run_sync(pick_directory)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(503, "无法打开 Windows 文件夹选择器") from exc
    return await store.register_project(folder) if folder is not None else None


@app.post("/api/sessions")
async def create_chat_session(req: NewSessionRequest):
    occupied = tuple(sid for sid, rt in runtime.sessions.items() if rt.task)
    session = await store.create_session(req.project_id, uuid4().hex, occupied)
    if session is None:
        raise HTTPException(404, "项目不存在")
    return session


@app.patch("/api/sessions/{session_id}", status_code=204)
async def pin_chat_session(session_id: str, req: PinRequest):
    if not await store.set_pinned(session_id, req.pinned):
        raise HTTPException(404, "对话不存在")
    return Response(status_code=204)


@app.delete("/api/sessions/{session_id}", status_code=204)
async def delete_chat_session(session_id: str):
    with claim_session(session_id):
        await compactions.cancel(session_id)
        await store.delete_session(session_id)
        runtime.sessions.pop(session_id, None)
    return Response(status_code=204)


@app.get("/api/health")
async def health():
    """检查 API 是否已启动。"""
    return {"status": "ok"}


@app.get("/api/sessions")
async def sessions():
    """返回已保存的会话列表。"""
    return await store.list_sessions()


@app.get("/api/sessions/{session_id}/events")
async def session_events(session_id: str):
    """读取指定会话的事件，供前端重放。"""
    return [event.model_dump() for event in await store.load_events(session_id)]


@app.get("/api/models")
async def available_models():
    return {"default_model": models.catalog.default_model, "models": models.list_models()}


@app.get("/api/tools")
async def list_tools():
    """返回当前生效的工具及其版本。"""
    return tools.list_tools()


@app.get("/api/skills")
async def list_skills():
    """返回当前生效的技能名称、描述和版本。"""
    spec = default_spec()
    return [
        {"name": item.name, "description": item.description, "version": item.version}
        for item in plugins.entries("skill")
        if spec.permits_skill(item.name)
    ]


@app.get("/api/agents")
async def list_agents():
    """列出已加载的角色，避免公开系统提示词。"""
    parent = default_spec()
    items = [plugins.get("agent", "default"), *available_roles().values()]
    return [
        {"name": item.name, "description": item.description, "version": item.version,
         "source": "preset",
         "model": item.payload.model or parent.model or models.catalog.default_model}
        for item in items if item and isinstance(item.payload, AgentSpec)
    ]


@app.post("/api/sessions/{session_id}/agents/{agent_id}/runs/{run_id}/interrupt", status_code=204)
async def interrupt_agent(session_id: str, agent_id: str, run_id: str):
    """中断指定会话中的主任务或子任务。"""
    manager = _managers.get(session_id)
    rt = runtime.sessions.get(session_id)
    if agent_id == "main" and rt and rt.run_id == run_id and rt.open:
        # 已接单但主协程尚未启动时也要接纳中断，避免第一步意外发出请求。
        rt.interrupt_requested = True
        rt.wake()
        if manager is None or manager.main_task is None:
            await rt.save()
            return Response(status_code=204)
    if manager is None or not manager.interrupt(agent_id, run_id):
        raise HTTPException(409, "任务已结束或运行编号不匹配")
    return Response(status_code=204)


async def stream_turn(
    log: SessionLog,
    manager: AgentManager,
    skill_name: str | None,
):
    """执行主任务并通过队列发送实时事件。"""
    frames: asyncio.Queue[str | None] = asyncio.Queue(maxsize=128)
    closing = False
    start = log.size - len(turn_events(log.events, manager.run_id)) if log.runtime else log.size

    async def publish(event: Event):
        await frames.put(sse(event))

    async def report(event: Event):
        await log.append(event.type, agent=event.agent, **event.payload)

    async def drive():
        spec = manager.parent_spec
        default = plugins.get("agent", "default")
        manager.main_task = asyncio.current_task()
        reason = None
        failure = None
        try:
            try:
                if not any(e.type == "agent_start" for e in log.events[start:]):
                    await log.append(
                        "agent_start",
                        role="default",
                        version=default.version if default else None,
                        model=spec.model,
                        reasoning_effort=spec.reasoning_effort,
                        run_id=manager.run_id,
                    )
                if log.runtime and log.runtime.interrupt_requested:
                    manager.stopping = True
                if closing or manager.stopping:
                    raise asyncio.CancelledError

                token = project_root.set(await store.project_for_session(log.session_id))
                try:
                    if log.resuming:
                        manager.restore_children()
                    async with aclosing(run_turn(
                        log, skill_name=skill_name, spec=spec, manager=manager,
                    )) as events:
                        async for _ in events:
                            pass
                finally:
                    project_root.reset(token)
            except asyncio.CancelledError:
                if log.runtime and log.runtime.closing:
                    raise
                if not manager.stopping and not closing:
                    raise
                reason = "user" if manager.stopping else "disconnect"
            except Exception as exc:
                failure = llm.error_message(exc)
            finally:
                # 推理结束即关闭本轮取消入口，再回收子任务。
                manager.main_task = None
                if log.runtime and log.runtime.open:
                    log.runtime.open = False
                    log.runtime.changed()
                await manager.close()

            if reason or failure:
                await compactions.cancel(log.session_id)
                await log.close_pending_calls(start)
            if log.in_step:
                await log.append("step_end", status="interrupted" if reason else "failed")
            if failure:
                await log.append("error", message=failure)
            if reason:
                await log.append("agent_end", status="interrupted", reason=reason)
            else:
                await log.append("agent_end")
        finally:
            if not closing:
                await frames.put(None)

    log.observer = publish
    manager.observer = report
    _managers[log.session_id] = manager
    task = asyncio.create_task(drive())
    try:
        while (frame := await frames.get()) is not None:
            yield frame
        await task
    finally:
        with anyio.CancelScope(shield=True):
            closing = True
            _managers.pop(log.session_id, None)
            log.observer = None
            if manager.main_task is not None and not task.cancelling():
                manager.cancel_children()
                task.cancel()
            # 客户端断连后释放队列空间，避免写入任务阻塞。
            while not frames.empty():
                frames.get_nowait()
            await asyncio.gather(task, return_exceptions=True)
            manager.observer = None


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    """创建聊天流，在允许对话开始后取用当前技能版本。"""
    try:
        spec = default_spec().resolve(req.model, req.reasoning_effort)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    return ChatStream(chat_body(req, spec), request.app.state.plugin_gate, req.session_id)


async def chat_body(req: ChatRequest, spec: AgentSpec, rt: Runtime | None = None):
    """记录用户消息、模型输出和结束事件。"""
    log = SessionLog(req.session_id, await store.load_events(req.session_id))

    async def emit(type_: str, **payload) -> str:
        """保存一个会话事件并编码成 SSE 消息。"""
        return sse(await log.append(type_, **payload))

    try:
        manager = AgentManager(req.session_id, temporary_agents=req.temporary_agents)
    except ValueError as exc:
        if rt:
            raise
        yield sse(Event(type="error", payload={"message": str(exc)}))
        yield sse(Event(type="done"))
        return
    if rt:
        manager.run_id = rt.run_id
        manager.runtime = log.runtime = rt
    log.run_id = manager.run_id
    manager.parent_spec = spec
    skill_name, skill_command = req.skill_input()
    skill = plugins.get("skill", skill_name) if skill_name and spec.permits_skill(skill_name) else None
    message = {"content": req.content}
    if skill is not None:
        message["skill"] = skill.name
        if skill_command is not None:
            message["skill_command"] = skill_command

    # 编辑和重新生成已在事务中写入新轮次的开头，只有重启恢复才重建执行进度。
    previous = turn_events(log.events, log.run_id) if rt else []
    first_message = not log.size
    log.resuming = bool(rt and rt.recovering and previous)
    if previous:
        log.step = sum(e.type == "step_start" for e in previous)
        log.in_step = log.step > sum(e.type == "step_end" for e in previous)
    if not previous:
        yield await emit("turn_start")
    existing = next((e for e in previous if e.type == "user_message"), None)
    if existing:
        # 已落库消息沿用原来的技能绑定，正文中的斜杠不额外触发技能。
        skill_name = existing.payload.get("skill")
    else:
        yield await emit("user_message", **message)
    task_text = req.content[len(message.get("skill_command", "")):]
    title_task = (
        asyncio.create_task(llm.summarize_title(task_text, model=spec.model)) if first_message else None
    )
    try:
        async with aclosing(stream_turn(log, manager, skill_name)) as frames:
            async for frame in frames:
                yield frame

        status = "interrupted" if manager.stopping else (
            "failed" if any(e.type == "error" for e in log.events if e.payload.get("run_id") == log.run_id)
            else "completed"
        )
        yield await emit("turn_end", status=status)
        if title_task is not None and not manager.stopping and (title := await title_task):
            await store.set_title(req.session_id, title)
        yield await emit("done")
    finally:
        if title_task is not None and not title_task.done():
            with anyio.CancelScope(shield=True):
                title_task.cancel()
                await asyncio.gather(title_task, return_exceptions=True)


class ControlRequest(BaseModel):
    action: Literal["pause", "resume", "steer", "remove"]
    owner: str
    seq: int = Field(default=0, ge=0)
    message_id: str = ""


@app.get("/api/events")
async def events():
    return StreamingResponse(runtime.subscribe(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def execute_run(rt: Runtime, message: ChatRequest):
    async with plugins.snapshot(app.state.plugin_gate):
        spec = default_spec().resolve(message.model, message.reasoning_effort)
        if not rt.recovering:
            message.model, message.reasoning_effort = spec.model, spec.reasoning_effort
            rt.versions = {f"{kind}/{item.name}": item.version
                           for kind in ("agent", "tool", "skill") for item in plugins.entries(kind)}
            await rt.save()
        async with aclosing(chat_body(message, spec, rt)) as frames:
            async for _ in frames:
                pass


@app.post("/api/runs", status_code=202)
async def submit(req: ChatRequest):
    """接受任务后立即返回，浏览器断连只会移除订阅。"""
    sid = req.session_id
    if not req.content.strip():
        raise HTTPException(422, "请输入任务内容")
    if not await store.has_session(sid):
        raise HTTPException(404, "会话不存在")
    if sid in _active_sessions:
        raise HTTPException(409, "会话正由旧版聊天接口占用或正在删除")
    try:
        default_spec().resolve(req.model, req.reasoning_effort)
        if req.temporary_agents:
            AgentManager(sid, temporary_agents=req.temporary_agents)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    if sid not in runtime.sessions:
        runtime.sessions[sid] = Runtime(sid, execute_run)
    rt = runtime.sessions[sid]
    return await rt.command("send", request=req)


@app.post("/api/sessions/{session_id}/control")
async def control(session_id: str, req: ControlRequest):
    rt = runtime.sessions.get(session_id)
    if rt is None:
        raise HTTPException(409, "当前会话没有可控制的任务")
    return await rt.command(**req.model_dump())


class RewriteRequest(BaseModel):
    seq: int = Field(gt=0)
    last_user_ts: float
    content: str | None = None


@app.post("/api/sessions/{session_id}/rewrite", status_code=202)
async def rewrite(session_id: str, req: RewriteRequest):
    """指定新正文时编辑，省略正文时按原问题重新生成。"""
    if req.content is not None and not req.content.strip():
        raise HTTPException(422, "消息内容不能为空")
    with claim_session(session_id):
        if not await store.has_session(session_id):
            raise HTTPException(404, "会话不存在")
        if session_id not in runtime.sessions:
            runtime.sessions[session_id] = Runtime(session_id, execute_run)
        rt = runtime.sessions[session_id]
        async with rt.commands:
            events = await store.load_events(session_id)
            users = [e for e in events if e.type == "user_message"]
            user = next((e for e in users if e.seq == req.seq), None)
            if not user or users[-1].ts != req.last_user_ts:
                raise HTTPException(409, "对话已更新，请刷新后重试")

            # 兼容旧会话中没有 turn_start 的首条用户消息。
            start = user.seq
            settings = {}
            for event in events:
                if event.seq == user.seq - 1 and event.type == "turn_start":
                    start = event.seq
                if event.seq <= user.seq:
                    continue
                if event.type in {"turn_start", "user_message"}:
                    break
                if event.type == "agent_start":
                    settings = event.payload
                    break
            skill = user.payload.get("skill")
            content = user.payload["content"]
            if req.content is not None:
                command = user.payload.get("skill_command")
                content = (command + " " if command else "") + req.content.strip()
            try:
                spec = default_spec().resolve(settings.get("model"), settings.get("reasoning_effort"))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if skill and (not spec.permits_skill(skill) or not plugins.get("skill", skill)):
                raise HTTPException(422, "原消息使用的技能已不可用")
            item = runtime.Message(ChatRequest(
                session_id=session_id, content=content, skill=skill,
                model=spec.model, reasoning_effort=spec.reasoning_effort))

            async def replace_and_run():
                await compactions.cancel(session_id)
                book = ProjectMemory(await store.project_for_session(session_id))
                removed = {e.payload["run_id"] for e in events if e.seq >= start and
                           e.type == "tool_result" and e.payload.get("run_id") and
                           e.payload.get("name") in {"save_project_memory", "update_project_memory"}
                           and not e.payload.get("failed")}
                try:
                    await store.replace_turn(session_id, start, user, content, item.id, events[-1])
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                if removed:
                    try:
                        await book.run(book.review_rewritten, session_id, removed)
                    except (OSError, ValueError, LookupError):
                        # 历史已经提交，文件冲突不能阻止前端切换到新时间线。
                        logging.getLogger(__name__).warning("来源消息已回退，请复核项目记忆")
                # 新旧事件会复用序号，所有窗口都要先切换到新的时间线。
                runtime.publish(dict(session=session_id, rewritten=True))
                rt.next_turn.append(item)
                rt.schedule()
                await rt.save()
                return rt.state()

            return await finish_on_cancel(replace_and_run())
