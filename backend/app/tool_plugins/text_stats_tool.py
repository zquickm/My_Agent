"""统计文本的字符数和行数。"""

import json

from pydantic import BaseModel, Field

NAME = "text_stats"
VERSION = "1.0.0"
DESCRIPTION = "统计文本的字符数和行数，字符数包含空格与换行。"


class Args(BaseModel):
    text: str = Field(description="需要统计的文本")


def run(args: Args) -> str:
    return json.dumps(
        {
            "characters": len(args.text),
            "lines": len(args.text.splitlines()),
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    result = run(Args(text="你好\n世界"))
    assert json.loads(result) == {"characters": 5, "lines": 2}
    print(result)
