"""查询时间工具，按约定导出描述、参数和执行入口。"""

from datetime import datetime

from pydantic import BaseModel

NAME = "get_current_time"
VERSION = "1.0.0"
DESCRIPTION = "获取当前本地时间"


class Args(BaseModel):
    pass


def run(args: Args) -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
