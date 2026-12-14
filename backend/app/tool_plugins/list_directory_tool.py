from pydantic import BaseModel, Field

from app import workspace

NAME = "list_directory"
VERSION = "1.0.0"
DESCRIPTION = "列出当前项目指定目录下可读的子目录和源码、文本文件，末尾斜杠表示目录。"


class Args(BaseModel):
    path: str = Field(default=".", description="相对于项目的目录，默认根目录")
    offset: int = Field(default=0, ge=0, description="跳过的条目数")


def run(args: Args) -> str:
    directory = workspace.locate(args.path)
    if not directory.is_dir():
        raise ValueError("需要目录路径")
    entries = sorted(
        (item.name + ("/" if item.is_dir() else "") for item in directory.iterdir()
         if workspace.visible(item)), key=str.casefold,
    )
    page = entries[args.offset:args.offset + 60]
    if len(entries) > args.offset + 60:
        page.append(f"下一页 offset={args.offset + 60}")
    return "\n".join(page) or "没有更多可读条目"
