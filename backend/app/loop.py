"""按名称加载技能，在本轮内回填正文和工具结果。"""

import json
from collections.abc import AsyncIterator

from app import llm, plugins, tools
from app.events import sse
from app.session import SessionLog, to_llm_messages

SYSTEM_PROMPT = (
    "你是 My_Agent，一个能调用工具的助手。"
    "需要事实信息时先调用工具，基于工具结果回答，不要编造。"
)
LOAD_SKILL = "load_skill"
MAX_TOOL_STEPS = 8
LOAD_SKILL_SCHEMA = {
    "type": "function",
    "function": {
        "name": LOAD_SKILL,
        "description": "按名称读取已注册技能的完整操作指令。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}


def _prepare_turn(
    skill_instructions: str,
) -> tuple[str, list[dict], dict[str, plugins.Entry]]:
    """构建本轮提示词、工具定义和可查找的技能目录。"""
    schemas = [
        schema for schema in tools.openai_schemas()
        if schema["function"]["name"] != LOAD_SKILL
    ]
    if skill_instructions:
        prompt = SYSTEM_PROMPT + "\n\n本轮用户指定的技能指令：\n" + skill_instructions
        return prompt, schemas, {}

    skills = {skill.name: skill for skill in plugins.entries("skill")}
    if not skills:
        return SYSTEM_PROMPT, schemas, skills

    schemas.append(LOAD_SKILL_SCHEMA)
    catalog = [
        {"name": skill.name, "description": skill.description}
        for skill in skills.values()
    ]
    prompt = (
        SYSTEM_PROMPT
        + "\n\n当前任务匹配某项技能时，先单独调用 load_skill 读取正文。"
        "在本轮使用当前版本，每项技能本轮加载一次即可。"
        "\n技能目录：\n"
        + json.dumps(catalog, ensure_ascii=False)
    )
    return prompt, schemas, skills


async def _run_tool_batch(
    log: SessionLog,
    calls: list[llm.ToolCall],
    skills: dict[str, plugins.Entry],
    skill_outputs: dict[str, str],
) -> AsyncIterator[str]:
    """执行一批调用，保存结果，并收集仅供本轮使用的技能正文。"""
    # 先记录整批调用，确保会话投影能把它们合成一条模型消息。
    for call in calls:
        yield sse(await log.append(
            "tool_call", call_id=call.id, name=call.name, arguments=call.arguments,
        ))

    loading_skill = bool(skills) and any(call.name == LOAD_SKILL for call in calls)
    for call in calls:
        if call.name == LOAD_SKILL:
            args = call.arguments
            name = args.get("name") if isinstance(args, dict) else None
            skill = skills.get(name) if isinstance(name, str) else None
            if skill is None:
                output = "未找到该技能，请使用目录中的名称。"
            else:
                skill_outputs[call.id] = await plugins.read_skill_body(skill)
                output = f"已加载技能 {skill.name}（{skill.version}）"
        elif loading_skill:
            output = "请读完本批技能正文，再重新请求此工具。"
        else:
            output = await tools.execute(call.name, call.arguments)

        yield sse(await log.append(
            "tool_result", call_id=call.id, name=call.name, output=output,
        ))


async def run_turn(log: SessionLog, skill_instructions: str = "") -> AsyncIterator[str]:
    """循环向模型请求回复，直到模型停止调用工具。"""
    system_prompt, schemas, skills = _prepare_turn(skill_instructions)
    skill_outputs: dict[str, str] = {}

    for step in range(MAX_TOOL_STEPS + 1):
        messages = [
            {"role": "system", "content": system_prompt},
            *to_llm_messages(log.events),
        ]

        # 正文只回填到本轮模型消息，日志保留加载摘要。
        for message in messages:
            call_id = message.get("tool_call_id")
            if call_id in skill_outputs:
                message["content"] = skill_outputs[call_id]

        finish = None
        calls: list[llm.ToolCall] = []
        async for chunk in llm.stream_completion(messages, schemas):
            if chunk.text:
                yield sse(await log.append("text_delta", content=chunk.text))
            if chunk.finish:
                finish, calls = chunk.finish, chunk.tool_calls

        if finish != "tool_calls" or not calls:
            return
        if step == MAX_TOOL_STEPS:
            raise RuntimeError("已达到本轮工具调用上限")

        async for frame in _run_tool_batch(log, calls, skills, skill_outputs):
            yield frame
