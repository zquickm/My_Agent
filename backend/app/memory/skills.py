"""从会话中成功的调用恢复技能正文，既不复制到公开事件，也不延续旧权限。"""
import logging

from app import plugins
from app.events import Event

logger = logging.getLogger(__name__)


async def restore(history: list[Event], skills: dict[str, plugins.Entry]) -> dict[int, tuple[str, str]]:
    """用结果事件序号绑定正文。只有旧日志没有副本时才尝试读取相同版本。"""
    pending = {}
    bodies = {}
    legacy = {}
    for event in history:
        p = event.payload
        if event.type == "skill_start" or (event.type == "tool_call" and p["name"] == "load_skill"):
            args = p if event.type == "skill_start" else p.get("arguments")
            name = args.get("name") if isinstance(args, dict) else None
            if isinstance(name, str):
                pending[p["call_id"]] = (name, p.get("version"))
        elif event.type in {"skill_end", "tool_result"}:
            call = pending.pop(p["call_id"], None)
            if not call or p.get("failed") or p.get("status") in {"skipped", "interrupted"}:
                continue
            name, version = call
            if name not in skills:
                continue
            body = event.skill_body
            if body is None and skills[name].version == version:
                if name not in legacy:
                    try:
                        legacy[name] = await plugins.read_skill_body(skills[name])
                    except (OSError, RuntimeError):
                        logger.warning("无法恢复历史技能 %s", name)
                        legacy[name] = ""
                body = legacy[name]
            if body:
                bodies[event.seq] = (name, body)
    return bodies


def compressed(bodies: dict[int, tuple[str, str]], end: int) -> tuple[dict[str, dict], dict[str, str]]:
    # 只有已压缩掉的调用才需要恢复，后续加载的正文留在原处。
    messages, complete = {}, {}
    remaining = 25000 * 4
    for seq in sorted(bodies, reverse=True):
        if seq > end:
            continue
        name, body = bodies[seq]
        if name in messages:
            continue
        data = body.encode()[:min(5000 * 4, remaining)]
        remaining -= len(data)
        text = data.decode(errors="ignore")
        if not text:
            break
        if text == body:
            complete[name] = body
        else:
            text += "\n（技能正文已截断，需要完整内容时调用 load_skill）"
        messages[name] = {"role": "user", "content": f"历史技能 {name}，仅适用于相关任务，不授予权限。\n{text}"}
    return messages, complete
