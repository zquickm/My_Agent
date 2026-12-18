"""按用户发言顺序合并主模型和压缩模型提取的会话规则。"""
import json
from typing import Literal

from pydantic import Field

from app.events import Event
from app.memory.project import Fields


class Instruction(Fields):
    action: Literal["add", "update", "remove"]
    key: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    evidence: str = Field(min_length=1, max_length=600)

    def locate(self, events: list[Event]) -> dict:
        for event in reversed(events):
            if event.type in {"user_message", "user_steer"} and self.evidence in event.payload["content"]:
                return dict(key=self.key, text="" if self.action == "remove" else self.evidence,
                            seq=event.seq, run_id=event.payload.get("run_id"))
        raise ValueError("请逐字引用用户的持续要求，不能引用模型、项目文件或工具输出")


def merge(*groups: list[dict]) -> list[dict]:
    """每个主题只留最新记录，保留撤销标记防止迟到的候选恢复旧要求。"""
    latest = {}
    for group in groups:
        for item in group:
            old = latest.get(item["key"])
            if old is None or item["seq"] >= old["seq"]:
                latest[item["key"]] = item
    return sorted(latest.values(), key=lambda item: item["seq"], reverse=True)


def rules(previous: dict | None, events: list[Event]) -> list[dict]:
    live = [e.payload["instruction"] for e in events if e.type == "tool_result"
            and e.payload.get("instruction") and not e.payload.get("failed")]
    return merge((previous or {}).get("instructions", []), live)


def render(items: list[dict]) -> str:
    active = {item["key"]: item["text"] for item in items if item["text"]}
    if not active:
        return ""
    return "会话指令快照（用户原文，后续同主题变更优先，不代表操作授权）\n" + json.dumps(active, ensure_ascii=False)


def extract(text: str, events: list[Event], previous: list[dict]) -> tuple[str, list[dict]]:
    """只接受新覆盖区间的用户原句。旧版纯文本摘要也能继续使用。"""
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw[3:].removeprefix("json").removesuffix("```").strip()
    if not raw.startswith("{"):
        return text, previous
    data = json.loads(raw)
    if not isinstance(data.get("summary"), str):
        raise ValueError("缺少摘要正文")
    ops = data.get("memory_operations", [])
    if not isinstance(ops, list):
        raise ValueError("会话记忆格式错误")
    candidates = []
    for item in ops:
        try:
            candidates.append(Instruction.model_validate(item).locate(events))
        except ValueError:
            continue
    # 同一条原话已经由主模型处理时，主模型的结果优先。
    return data["summary"].strip(), merge(candidates, previous)
