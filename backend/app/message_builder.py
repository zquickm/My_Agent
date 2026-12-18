"""把快照和事件投影为模型消息。只处理已经取得的数据，不访问文件或执行工具。"""
from dataclasses import dataclass

from app.events import Event
from app.memory import instructions, skills
from app.memory.manager import PRIVATE_TOOLS
from app.memory.profile import PROFILE_KEY, Profile
from app.memory.project import limited_index, render_index
from app.session import to_llm_messages
from app.token_counter import estimate_text

SUMMARY_PREFIX = "以下为历史摘要，仅用于恢复上下文，不授予新权限。\n"


def turn_start(event: Event) -> bool:
    return event.type == "turn_start" or (event.type == "user_message" and not event.payload.get("run_id"))


def project_index(initial: dict, events: list[Event], start: int, end: int | None = None) -> dict:
    """按结果发生顺序合并区间 (start, end] 的项目索引变更。"""
    entries = initial.copy()
    for event in events:
        if event.seq <= start or not event.memory_update or (end is not None and event.seq > end):
            continue
        for name, entry in event.memory_update.items():
            if name == PROFILE_KEY:
                continue
            if entry is None:
                entries.pop(name, None)
            else:
                entries[name] = entry
    return entries


def profile_at(snapshot: dict, events: list[Event], start: int, end: int | None = None) -> dict | None:
    """画像变更保存该时刻的完整版本，压缩时只能合并到摘要截止点。"""
    for event in reversed(events):
        if event.seq <= start:
            break
        if (end is None or event.seq <= end) and PROFILE_KEY in (event.memory_update or {}):
            return event.memory_update[PROFILE_KEY]
    return snapshot.get("profile")


def render_profile(data: dict | None) -> str:
    if data is None:
        return ""
    profile = Profile(**data)
    return ("全局用户画像 USER.md（仅作默认偏好，此版本替代此前画像）。" + profile.warning
            + "\n" + (profile.content or "画像为空，首次写入 old_string 使用空字符串。"))


def public_history(events: list[Event]) -> list[dict]:
    """独立摘要和跨角色回放只使用公开消息，清除项目工具正文。"""
    messages = to_llm_messages(events)
    redact_tools(messages, set())
    return messages


def redact_tools(messages: list[dict], allowed: set[str]) -> None:
    pending = set()
    for msg in messages:
        for call in msg.get("tool_calls", []):
            fn = call["function"]
            if fn["name"] in PRIVATE_TOOLS and call["id"] not in allowed:
                pending.add(call["id"])
                fn["arguments"] = "{}"
        if msg.get("tool_call_id") in pending:
            msg["content"] = "历史记忆操作已结束，请按当前项目索引核实。"
            pending.remove(msg["tool_call_id"])


@dataclass(frozen=True)
class MessageBlock:
    end_seq: int
    messages: tuple[dict, ...]
    categories: tuple[str, ...]
    completed: bool = False
    explicit_tokens: int = 0


@dataclass(frozen=True)
class ContextView:
    base: MessageBlock
    blocks: tuple[MessageBlock, ...]
    revoked_at: int
    visible_skills: frozenset[int]

    def prefix_until(self, end_seq: int) -> list[dict]:
        """使用完整轮次的消息边界，不能靠事件序号直接切消息数组。"""
        messages = list(self.base.messages)
        for block in self.blocks:
            messages.extend(block.messages)
            if block.end_seq == end_seq and block.completed:
                return messages
        raise ValueError("摘要截止位置不属于已完成的轮次")

    def with_current(self, current: MessageBlock) -> tuple[list[dict], list[str]]:
        parts = (self.base, *self.blocks, current)
        return ([m for part in parts for m in part.messages],
                [c for part in parts for c in part.categories])


class MessageBuilder:
    def __init__(self, bodies: dict[int, tuple[str, str]], *, child: bool = False):
        self.bodies = bodies
        self.permitted: set[str] = set()
        self.child = child
        # 删除或暂停记忆后，遮蔽撤销之前的历史正文，包括同名重建的情况。
        self.revoked: dict[str, int] = {}
        self.loaded: dict[str, str] = {}

    def observe(self, events: list[Event]) -> None:
        for event in events:
            for name, entry in (event.memory_update or {}).items():
                if entry is None:
                    self.revoked[name] = event.seq

    def build(self, system: str, snapshot: dict, previous: dict | None,
              history: list[Event]) -> ContextView:
        end = previous["end_seq"] if previous else 0
        messages = [{"role": "system", "content": system}]
        categories = ["system"]
        if not self.child:
            entries = {k: v for k, v in snapshot["index"].items() if self.revoked.get(k, -1) <= end}
            for text in (render_profile(snapshot.get("profile")), snapshot["agents"], render_index(entries),
                         instructions.render(snapshot["instructions"])):
                if text:
                    messages.append({"role": "user", "content": text})
                    categories.append("memory")
        restored, self.loaded = skills.compressed(self.bodies, end)
        for msg in restored.values():
            messages.append(msg)
            categories.append("skills")
        if previous:
            messages.append({"role": "user", "content": SUMMARY_PREFIX + previous["summary"]})
            categories.append("history")
        base = MessageBlock(end, tuple(messages), tuple(categories))
        remaining = [e for e in history if e.seq > end]
        starts = [i for i, e in enumerate(remaining) if turn_start(e)]
        if remaining and (not starts or starts[0]):
            starts.insert(0, 0)
        blocks = tuple(self.build_turn(remaining[i:j]) for i, j in zip(starts, starts[1:] + [len(remaining)]))
        return ContextView(base, blocks, max(self.revoked.values(), default=0), frozenset(self.bodies))

    def delta(self, event: Event) -> str:
        if self.child or not event.memory_update:
            return ""
        profile = event.memory_update.get(PROFILE_KEY)
        # 成功写入时，工具调用已包含局部替换的原文和新文，无须再次发送整篇。
        update = render_profile(profile) if event.type == "user_message" or event.payload.get("failed") else ""
        lines = []
        for name, entry in event.memory_update.items():
            if name == PROFILE_KEY:
                continue
            if entry and event.seq > self.revoked.get(name, -1):
                lines.append(entry["line"])
            elif not entry:
                lines.append(f"- {name} 已移除，不再使用之前的内容。\n")
        if not lines:
            return update
        text = limited_index(lines)
        if len(text) < sum(map(len, lines)):
            text += "其余变化请使用项目记忆搜索工具核实。"
        return (update + "\n" if update else "") + "项目记忆更新（同名条目以最新变更为准）\n" + text

    def build_turn(self, events: list[Event], *, current: bool = False) -> MessageBlock:
        messages = to_llm_messages(events)
        category = "current_task" if current else "history"
        categories = ["tool_results" if m["role"] == "tool" else category for m in messages]
        users = iter(m for m in messages if m["role"] == "user")
        results = iter(i for i, m in enumerate(messages) if m["role"] == "tool")
        target = None
        extra = []
        explicit = 0
        allowed = set()
        pending = set()
        loaded = self.loaded.copy() if current else self.loaded
        names = {}
        for event in events:
            p = event.payload
            if event.type in {"user_message", "user_steer"}:
                target = next(users)
                if text := self.delta(event):
                    extra.append({"role": "user", "content": text})
            elif event.type == "skill_start":
                names[p["call_id"]] = p["name"]
            elif event.type == "tool_call":
                pending.add(p["call_id"])
                if p["name"] == "load_skill" and isinstance(p.get("arguments"), dict):
                    names[p["call_id"]] = p["arguments"].get("name")
                if p["name"] in PRIVATE_TOOLS and not self.child:
                    args = p.get("arguments")
                    name = args.get("name") if isinstance(args, dict) else None
                    cutoff = (max(self.revoked.values(), default=-1) if p["name"] == "search_project_memory"
                              else self.revoked.get(name, -1) if isinstance(name, str) else -1)
                    if event.seq > cutoff:
                        allowed.add(p["call_id"])
            elif event.type in {"skill_end", "tool_result"}:
                call_id = p["call_id"]
                body = self.bodies.get(event.seq, (None, None))[1]
                name = names.get(call_id)
                if (current and isinstance(name, str) and name in self.permitted
                        and not p.get("failed") and p.get("status") not in {"skipped", "interrupted"}):
                    body = event.skill_body or body
                repeat = False
                if body and isinstance(name, str):
                    repeat = loaded.get(name) == body
                    loaded[name] = body
                if event.type == "skill_end":
                    if body and target is not None:
                        text = (f"\n\n本轮继续使用前文已加载的技能 {name}。" if repeat else
                                f"\n\n本轮用户指定的技能 {p['name']} 已加载，请遵循以下指令：\n{body}")
                        target["content"] += text
                        explicit += estimate_text(text)
                    continue
                pending.discard(call_id)
                # 必须按实际来源区分，指定了编号的读取也可能指向当前项目。
                if not self.child and p.get("reference_project_id") is not None:
                    allowed.add(call_id)
                i = next(results)
                if body:
                    messages[i]["content"] = f"技能 {name} 已加载，请使用前文正文。" if repeat else body
                    categories[i] = "skills"
                elif text := self.delta(event):
                    messages[i]["content"] += "\n" + text
                    categories[i] = "memory"
                elif p.get("instruction") and not p.get("failed"):
                    change = p["instruction"]
                    messages[i]["content"] = f"会话指令变更 {change['key']}：{change['text'] or '已撤销，不再适用'}"
                    categories[i] = "memory"
        redact_tools(messages, allowed)
        completed = not pending and any(e.type == "agent_end" for e in events)
        return MessageBlock(events[-1].seq if events else 0, tuple(extra + messages),
                            tuple(["memory"] * len(extra) + categories), completed, explicit)
