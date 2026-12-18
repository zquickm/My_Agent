"""记忆文件共用的目录锁、文件检查与原子写入。"""
import asyncio
import os
import stat
import tempfile
from functools import partial
from pathlib import Path
from weakref import WeakValueDictionary

import anyio

_locks = WeakValueDictionary()


class Conflict(ValueError):
    """写入依据的记忆版本已经过期。"""


async def run_locked(directory: Path, fn, *args, **kwargs):
    """同一事件循环下，每个记忆目录的所有读写共用一把锁。"""
    key = (asyncio.get_running_loop(), directory)
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        # 记忆读取发生在推理之前，不能等待可能被长工具占满的默认线程池名额。
        return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs),
                                              limiter=anyio.CapacityLimiter(1))


def atomic_write(path: Path, text: str):
    """写完再替换，出错时保留原文件并回收临时文件。"""
    file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(file.name)
    try:
        with file:
            file.write(text.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def checked(path: Path):
    """同时拒绝符号链接、Windows 联接点和硬链接。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("记忆目录或文件不能使用链接")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError("记忆文件不可用")
