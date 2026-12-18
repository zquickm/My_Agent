"""本地工作台管理全局记忆设置和已注册项目的 Markdown 记忆。"""
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path as ApiPath
from pydantic import BaseModel, ConfigDict, Field

from app import store
from app.memory.profile import Profile, UserMemory
from app.memory.project import Conflict, Content, Description, Fields, Kind, Name, ProjectMemory, Title

router = APIRouter(prefix="/api")
PROJECT_MEMORIES = "/projects/{project_id}/memories"
ProjectId = Annotated[int, ApiPath(ge=1, le=2**63 - 1)]


class SettingsPatch(Fields):
    global_memory: bool | None = None
    cross_project_search: bool | None = None


@router.get("/settings/memory")
async def memory_settings() -> store.MemorySettings:
    return await store.get_memory_settings()


@router.patch("/settings/memory")
async def edit_memory_settings(body: SettingsPatch) -> store.MemorySettings:
    changes = body.model_dump(exclude_unset=True)
    if not changes or None in changes.values():
        raise HTTPException(422, "请至少提供一个记忆开关，开关值只能为布尔值")
    return await store.update_memory_settings(**changes)


class ProfileEdit(BaseModel):
    # Markdown 首尾空白属于正文。
    model_config = ConfigDict(extra="forbid", strict=True)
    content: str = Field(max_length=32768)
    revision: str | None = Field(pattern=r"^[0-9a-f]{64}$")


async def profile_data(body: ProfileEdit | None = None) -> Profile:
    book = UserMemory()
    try:
        if body is None:
            return await book.read()
        return await book.save(body.content, revision=body.revision)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except UnicodeError as exc:
        raise HTTPException(422, "请检查 USER.md 的 UTF-8 编码") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "无法读写 USER.md，请检查文件和目录") from exc


@router.get("/settings/memory/profile")
async def get_profile() -> Profile:
    return await profile_data()


@router.put("/settings/memory/profile")
async def save_profile(body: ProfileEdit) -> Profile:
    return await profile_data(body)


class Edit(Fields):
    revision: str = Field(min_length=64, max_length=64)
    title: Title | None = None
    type: Kind | None = None
    description: Description | None = None
    content: Content | None = None
    pinned: bool | None = None


async def project(project_id: int) -> ProjectMemory:
    for item in await store.list_projects():
        if item["id"] == project_id:
            return ProjectMemory(Path(item["path"]))
    raise HTTPException(404, "项目不存在")


async def run(memory: ProjectMemory, fn, *args):
    try:
        return await memory.run(fn, *args)
    except LookupError as exc:
        raise HTTPException(404, "记忆不存在") from exc
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "记忆文件或字段格式错误") from exc
    except OSError as exc:
        raise HTTPException(503, "记忆目录无法读写") from exc


@router.get(PROJECT_MEMORIES)
async def memories(project_id: ProjectId):
    memory = await project(project_id)
    notes = await run(memory, memory.entries)
    return [n.model_dump(exclude={"content"}) for n in notes]


@router.get(PROJECT_MEMORIES + "/{name}")
async def detail(project_id: ProjectId, name: Name):
    memory = await project(project_id)
    return await run(memory, memory.read, name)


@router.patch(PROJECT_MEMORIES + "/{name}")
async def edit(project_id: ProjectId, name: Name, body: Edit):
    memory = await project(project_id)
    fields = body.model_dump(exclude={"revision"}, exclude_none=True)
    if not fields:
        raise HTTPException(422, "请选择要修改的字段")
    # 用户直接修订后，正文不再依赖原对话的版本。
    source = None if fields.keys() == {"pinned"} else dict(
        source_session="", source_run="", source_seq=0, needs_review=False)
    return await run(memory, memory.change, name, fields, body.revision, source)


@router.delete(PROJECT_MEMORIES + "/{name}", status_code=204)
async def remove(project_id: ProjectId, name: Name, revision: str):
    memory = await project(project_id)
    await run(memory, memory.change, name, None, revision)
