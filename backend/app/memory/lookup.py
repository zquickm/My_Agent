"""关键词检索只返回索引，跨项目读取只访问已注册项目的有效主题。"""
import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from pydantic import Field

from app import store
from app.memory.project import Fields, Name, Note, ProjectMemory
from app.token_counter import encode

logger = logging.getLogger(__name__)


class Read(Fields):
    name: Name


class Search(Fields):
    query: str = Field(min_length=1, max_length=120)


class CrossRead(Read):
    project_id: int | None = Field(default=None, ge=1, description="省略时读取当前项目")


class CrossSearch(Search):
    project_id: int | None = Field(default=None, ge=1, description="指定已注册项目，不能与 all 同用")
    scope: Literal["current", "all"] = "current"


class ListProjects(Fields):
    pass


def matches(notes: Iterable[Note], query: str) -> list[Note]:
    term = query.casefold()
    found = [n for n in notes if not n.needs_review and term in
             " ".join((n.name, n.title, n.description, n.content)).casefold()]
    return sorted(found, key=lambda n: (n.pinned, n.updated_at, n.name), reverse=True)[:10]


def results(items: list[tuple[Note, dict]]) -> str:
    rows = []
    for note, origin in items[:10]:
        row = dict(**origin, name=note.name, title=note.title, description=note.description)
        if len(encode(rows + [row])) > 12000:
            break
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def detail(note: Note, **origin) -> str:
    if note.needs_review:
        raise LookupError("记忆不存在或待复核")
    fields = note.model_dump(include={"name", "type", "title", "description", "content", "version"})
    return json.dumps(origin | fields, ensure_ascii=False)


async def lookup(args: ListProjects | CrossRead | CrossSearch,
                 current: ProjectMemory | None, notes: dict[str, Note]) -> dict:
    """单独读取外部项目时标出来源，防止本项目撤销同名主题时误遮蔽。"""
    projects = await store.list_projects()
    if isinstance(args, ListProjects):
        rows = [dict(id=p["id"], name=p["name"]) for p in projects]
        return dict(output=json.dumps(rows, ensure_ascii=False))
    if args.project_id is not None:
        if isinstance(args, CrossSearch) and args.scope == "all":
            raise ValueError("请在 project_id 和 scope=all 中选择一种")
        projects = [p for p in projects if p["id"] == args.project_id]
        if not projects:
            raise LookupError("项目未注册，请先调用 list_projects")

    items = []
    reference = {}
    for project in projects:
        origin = dict(project_id=project["id"], project_name=project["name"])
        try:
            book = ProjectMemory(Path(project["path"]))
            local = current is not None and current.directory == book.directory
            if not local and args.project_id is not None:
                reference = {"reference_project_id": project["id"]}
            if isinstance(args, CrossRead):
                note = notes.get(args.name) if local else await book.run(book.read, args.name)
                if note is None:
                    raise LookupError("本轮项目快照中没有这条记忆")
                return dict(output=detail(note, **origin), **reference)
            # 本项目沿用本轮快照，其他项目只读主题，不触发索引重建。
            source = notes.values() if local else await book.run(book.entries)
        except (OSError, ValueError):
            if args.project_id is not None:
                raise
            logger.warning("跨项目检索跳过不可用项目 %s", project["id"])
            continue
        items.extend((n, origin) for n in matches(source, args.query))
        items.sort(key=lambda item: (item[0].pinned, item[0].updated_at), reverse=True)
        del items[10:]
    return dict(output=results(items), **reference)
