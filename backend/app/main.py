"""提供聊天流、会话查询和扩展清单。"""

from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
import re
import anyio
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from app import plugins, store, tools
from app.events import sse
from app.loop import run_turn
from app.session import SessionManager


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


class ChatStream(StreamingResponse):
    """将对话计数绑定到流式响应的生命周期。"""

    def __init__(self, body: AsyncGenerator[str, None], gate: plugins.Gate):
        """保存聊天生成器，以及用于协调刷新的对话入口。"""
        super().__init__(body, media_type="text/event-stream")
        self.body = body
        self.gate = gate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """并行监听客户端断连和发送聊天流。"""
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
manager = SessionManager()


class ChatRequest(BaseModel):
    """声明聊天输入，技能名称可以省略。"""

    session_id: str
    content: str
    skill: str | None = None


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


@app.get("/api/tools")
async def list_tools():
    """返回当前生效的工具及其版本。"""
    return tools.list_tools()


@app.get("/api/skills")
async def list_skills():
    """返回当前生效的技能名称、描述和版本。"""
    return [
        {"name": item.name, "description": item.description, "version": item.version}
        for item in plugins.entries("skill")
    ]


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    """创建聊天流，在允许对话开始后取用当前技能版本。"""
    async def stream() -> AsyncGenerator[str, None]:
        """记录用户消息、模型输出和结束事件。"""
        log = await manager.get(req.session_id)

        async def emit(type_: str, **payload) -> str:
            """保存一个会话事件并编码成 SSE 消息。"""
            return sse(await log.append(type_, **payload))

        skill_name = req.skill
        skill_command = None
        if skill_name is None:
            # 手打命令的前缀随事件保存，供前端替换成技能标签。
            match = re.match(r"^\s*/([A-Za-z0-9_-]{1,64})(?=\s|$)", req.content)
            if match:
                skill_name = match.group(1)
                skill_command = match.group(0)

        skill = plugins.get("skill", skill_name) if skill_name is not None else None
        message = {"content": req.content}
        if skill is not None:
            message["skill"] = skill.name
            if skill_command is not None:
                message["skill_command"] = skill_command

        yield await emit("user_message", **message)
        yield await emit("agent_start")

        try:
            instructions = ""
            if skill_name is not None and skill is None:
                raise ValueError(f"未知技能：{skill_name}")
            if skill is not None:
                instructions = await plugins.read_skill_body(skill)

            async with aclosing(run_turn(log, instructions)) as frames:
                async for frame in frames:
                    yield frame
        except Exception as exc:
            yield await emit("error", message=str(exc))

        yield await emit("agent_end")
        yield await emit("done")

    return ChatStream(stream(), request.app.state.plugin_gate)
