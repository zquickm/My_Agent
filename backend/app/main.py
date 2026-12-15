"""提供聊天流、项目管理、会话操作和扩展清单。"""

import asyncio
import re
import subprocess
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager, contextmanager
from pathlib import Path
from uuid import uuid4

import anyio
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from app import llm, models, plugins, store, tools
from app.agent_manager import AgentManager, available_roles, default_spec
from app.agents import AgentSpec, TemporaryAgent
from app.events import Event, sse
from app.workspace import project_root
from app.loop import run_turn
from app.session import SessionLog


@asynccontextmanager
async def lifespan(app: FastAPI):
    """初始化数据库，管理监听任务，并在服务关闭时清理扩展。"""
    await store.init_db()
    gate = plugins.Gate()
    app.state.plugin_gate = gate

    try:
        async with anyio.create_task_group() as tasks:
            await tasks.start(plugins.watch_plugins, gate)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
    finally:
        plugins.close_plugins()


_active_sessions: set[str] = set()
_managers: dict[str, AgentManager] = {}


@contextmanager
def claim_session(session_id: str):
    # 回复和删除互斥，避免删除后继续写入流式事件。
    if session_id in _active_sessions:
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


class ChatRequest(BaseModel):
    """声明聊天输入，技能名称可以省略。"""

    session_id: str
    content: str
    skill: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    temporary_agents: tuple[TemporaryAgent, ...] = Field(default=(), max_length=12)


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
    session = await store.create_session(req.project_id, uuid4().hex)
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
        await store.delete_session(session_id)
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
    if manager is None or not manager.interrupt(agent_id, run_id):
        raise HTTPException(409, "任务已结束或运行编号不匹配")
    return Response(status_code=204)


async def stream_turn(
    log: SessionLog,
    manager: AgentManager,
    skill_name: str | None,
    skill: plugins.Entry | None,
):
    """执行主任务并通过队列发送实时事件。"""
    frames: asyncio.Queue[str | None] = asyncio.Queue(maxsize=128)
    closing = False
    start = log.size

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
                await log.append(
                    "agent_start",
                    role="default",
                    version=default.version if default else None,
                    model=spec.model,
                    reasoning_effort=spec.reasoning_effort,
                    run_id=manager.run_id,
                )
                if closing:
                    raise asyncio.CancelledError

                instructions = ""
                if skill_name is not None:
                    await log.append(
                        "skill_start",
                        name=skill_name,
                        version=skill.version if skill else None,
                        description=skill.description if skill else "",
                    )
                    try:
                        if skill is None:
                            raise llm.TurnError(f"未知技能：{skill_name}")
                        instructions = await plugins.read_skill_body(skill)
                    except Exception as exc:
                        await log.append(
                            "skill_end", name=skill_name, failed=True, message=str(exc),
                        )
                        raise
                    await log.append("skill_end", name=skill.name, failed=False)

                token = project_root.set(await store.project_for_session(log.session_id))
                try:
                    async with aclosing(run_turn(
                        log, instructions, spec=spec, manager=manager,
                    )) as events:
                        async for _ in events:
                            pass
                finally:
                    project_root.reset(token)
            except asyncio.CancelledError:
                if not manager.stopping and not closing:
                    raise
                reason = "user" if manager.stopping else "disconnect"
            except Exception as exc:
                failure = llm.error_message(exc)
            finally:
                # 推理结束即关闭本轮取消入口，再回收子任务。
                manager.main_task = None
                await manager.close()

            if reason or failure:
                await log.close_pending_calls(start)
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

    async def stream() -> AsyncGenerator[str, None]:
        """记录用户消息、模型输出和结束事件。"""
        log = SessionLog(req.session_id, await store.load_events(req.session_id))
        first_message = not log.events

        async def emit(type_: str, **payload) -> str:
            """保存一个会话事件并编码成 SSE 消息。"""
            return sse(await log.append(type_, **payload))

        try:
            manager = AgentManager(req.session_id, temporary_agents=req.temporary_agents)
        except ValueError as exc:
            yield sse(Event(type="error", payload={"message": str(exc)}))
            yield sse(Event(type="done"))
            return
        manager.parent_spec = spec
        skill_name = req.skill
        skill_command = None
        if skill_name is None:
            # 手打命令的前缀随事件保存，供前端替换成技能标签。
            match = re.match(r"^\s*/([A-Za-z0-9_-]{1,64})(?=\s|$)", req.content)
            if match:
                skill_name = match.group(1)
                skill_command = match.group(0)

        skill = plugins.get("skill", skill_name) if skill_name and spec.permits_skill(skill_name) else None
        message = {"content": req.content}
        if skill is not None:
            message["skill"] = skill.name
            if skill_command is not None:
                message["skill_command"] = skill_command

        yield await emit("user_message", **message)
        task_text = req.content[len(message.get("skill_command", "")):]
        title_task = (
            asyncio.create_task(llm.summarize_title(task_text, model=spec.model)) if first_message else None
        )
        try:
            async with aclosing(stream_turn(log, manager, skill_name, skill)) as frames:
                async for frame in frames:
                    yield frame

            if title_task is not None and not manager.stopping and (title := await title_task):
                await store.set_title(req.session_id, title)
            yield await emit("done")
        finally:
            if title_task is not None and not title_task.done():
                with anyio.CancelScope(shield=True):
                    title_task.cancel()
                    await asyncio.gather(title_task, return_exceptions=True)

    return ChatStream(stream(), request.app.state.plugin_gate, req.session_id)
