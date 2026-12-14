from pydantic import BaseModel, Field

from app import workspace

NAME = "search_file"
VERSION = "1.0.0"
DESCRIPTION = "按字面内容在当前项目目录或文件中检索，返回相对路径、行号与片段。"


class Args(BaseModel):
    path: str = Field(default=".", description="项目内相对目录或文件")
    query: str = Field(min_length=1, max_length=200, description="要查找的原文，不解析正则表达式")
    case_sensitive: bool = False


def run(args: Args) -> str:
    base = workspace.locate(args.path)
    root = workspace.project_root.get().resolve()
    needle = args.query if args.case_sensitive else args.query.casefold()
    matches = []
    stack = [base]
    budget = 2000
    remaining = 12 * 1024 * 1024
    skipped = 0
    while stack and budget > 0 and remaining > 0:
        item = stack.pop()
        try:
            if item.is_dir():
                for child in item.iterdir():
                    budget -= 1
                    if workspace.visible(child):
                        stack.append(child)
                    if budget <= 0:
                        break
                continue
            remaining -= item.stat().st_size
            rows = workspace.lines(item)
        except (OSError, ValueError):
            skipped += 1
            continue
        for number, line in enumerate(rows, 1):
            index = (line if args.case_sensitive else line.casefold()).find(needle)
            if index >= 0:
                excerpt = line[max(index - 40, 0):index + 120]
                matches.append(f"{item.relative_to(root).as_posix()}:{number}: {excerpt}")
                if len(matches) >= 20:
                    return "已达到 20 条上限，请缩小搜索目录。\n" + "\n".join(matches)
    if stack or budget <= 0 or skipped:
        matches.insert(0, "搜索未覆盖全部文件，建议缩小目录。")
    return "\n".join(matches) or "在可读文件中未找到匹配内容"
