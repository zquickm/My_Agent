"""只读项目工具共用的路径检查。请求上下文随子任务和工具线程传递。"""

import stat
from contextvars import ContextVar
from pathlib import Path, PureWindowsPath

project_root: ContextVar[Path] = ContextVar("project_root")
SKIP = {
    "node_modules", "__pycache__", "venv", "dist", "build", "target",
    "agents", "skills", "secrets", "credentials", "uploads", "artifacts",
}
TEXT = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".css", ".html", ".md",
    ".txt", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".sql", ".toml",
}
MAX_BYTES = 512 * 1024


def visible(path: Path) -> bool:
    """目录遍历与直接读取使用相同的边界，跳过链接、隐藏文件和凭据。"""
    name = path.name.casefold()
    if name.startswith(".") or name in SKIP or name in {"agent.md", "skill.md"}:
        return False
    if any(word in name for word in ("secret", "credential", "password", "token", "private_key")):
        return False
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & (
        stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN
    ):
        return False
    return stat.S_ISDIR(info.st_mode) or (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        and path.suffix.casefold() in TEXT and info.st_size <= MAX_BYTES
    )


def locate(relative: str) -> Path:
    """拒绝绝对路径、设备路径、数据流、父级跳转和链接。"""
    root = project_root.get(None)
    if root is None or not root.is_absolute() or not root.is_dir():
        raise ValueError("当前会话未绑定可用的项目目录")
    root = root.resolve(strict=True)
    path = PureWindowsPath(relative)
    if path.anchor or ":" in relative or "\x00" in relative:
        raise ValueError("仅允许项目相对路径")
    current = root
    for part in path.parts:
        if part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved():
            raise ValueError("路径不允许")
        current /= part
        if not visible(current):
            raise ValueError("该路径不存在或不在允许范围内")
    resolved = current.resolve(strict=True)
    if not resolved.is_relative_to(root) or any(not visible(p) for p in _ancestors(root, resolved)):
        raise ValueError("路径超出可读范围")
    return resolved


def _ancestors(root: Path, target: Path):
    """解析后再次检查真实名称，避免短文件名绕过限制。"""
    for part in target.relative_to(root).parts:
        root /= part
        yield root


def lines(path: Path) -> list[str]:
    if not path.is_file() or not visible(path):
        raise ValueError("只可读取项目内的小型文本和源码文件")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or b"\x00" in data:
        raise ValueError("文件过大或不是文本")
    return data.decode("utf-8-sig").splitlines()
