"""按实际发送的输入校准，未获服务端计量的后缀按 UTF-8 字节估算。"""

import json
from dataclasses import dataclass
from hashlib import sha256


def estimate_text(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class Usage:
    prompt: int
    completion: int

    @classmethod
    def read(cls, raw) -> "Usage | None":
        if not raw:
            return None

        def field(name):
            return raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)

        prompt, completion = field("prompt_tokens"), field("completion_tokens")
        if type(prompt) is int and prompt > 0 and type(completion) is int and completion >= 0:
            return cls(prompt, completion)
        return None


@dataclass(frozen=True)
class Measurement:
    tokens: int
    breakdown: dict[str, int]
    fingerprint: str
    count: int


@dataclass(frozen=True)
class Anchor:
    fingerprint: str
    count: int
    prompt_tokens: int


class TokenCounter:
    """只复用相同模型、工具和消息前缀的输入用量，输出在回放时才算入下一次输入。"""

    def __init__(self, anchor: Anchor | None = None):
        self.anchor = anchor

    def calibrate(self, request: Measurement, usage: Usage) -> None:
        self.anchor = Anchor(request.fingerprint, request.count, usage.prompt)

    def measure(self, scope: str, tools: list[dict], messages: list[dict],
                categories: list[str]) -> Measurement:
        header = encode({"messages": [], **({"tools": tools} if tools else {})})
        size = len(header)
        sizes = {"tools": size if tools else 0, "system": 0 if tools else size}
        digest = sha256(scope.encode() + header)
        adjustment = 0
        for i, (message, category) in enumerate(zip(messages, categories, strict=True), 1):
            data = encode(message)
            digest.update(data)
            length = len(data) + int(i > 1)
            size += length
            sizes[category] = sizes.get(category, 0) + length
            if self.anchor and i == self.anchor.count and digest.hexdigest() == self.anchor.fingerprint:
                adjustment = self.anchor.prompt_tokens - (size + 3) // 4

        # 服务端没有业务分类，按各类别字节占比划分总量，统一处理舍入余数。
        tokens = (size + 3) // 4 + adjustment
        breakdown = {}
        cumulative = allocated = 0
        for name, length in sizes.items():
            cumulative += length
            target = tokens * cumulative // size
            breakdown[name] = target - allocated
            allocated = target
        return Measurement(tokens, breakdown, digest.hexdigest(), len(messages))
