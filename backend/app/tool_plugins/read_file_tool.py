from pydantic import BaseModel, Field

from app import workspace

NAME = "read_file"
VERSION = "1.0.0"
DESCRIPTION = "按行读取当前项目内的 UTF-8 源码或文本，最多 512 KiB，输出带行号。"


class Args(BaseModel):
    path: str = Field(description="项目内相对文件路径")
    start_line: int = Field(default=1, ge=1, description="起始行，从 1 开始")
    count: int = Field(default=60, ge=1, le=150, description="最多返回行数")


def run(args: Args) -> str:
    rows = workspace.lines(workspace.locate(args.path))
    start = args.start_line - 1
    return "\n".join(
        f"{i}: {line}" for i, line in enumerate(rows[start:start + args.count], args.start_line)
    ) or "已到文件末尾"
