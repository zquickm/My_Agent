"""在模型请求边界选择历史，保留运行轮次并延迟应用后台摘要。"""

import asyncio
import logging
from dataclasses import dataclass

from app import llm, models, store, tools
from app.agent_manager import MAX_REPORT_CHARS
from app.compaction import Snapshot, SummaryJob, compactions, history_prefix, history_version, retry_delay
from app.events import Event
from app.session import SessionLog, to_llm_messages
from app.token_counter import Measurement, TokenCounter, Usage, encode, estimate_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Budget:
    window: int
    precompact: int
    compact: int
    keep: int
    hard: int

    @classmethod
    def calculate(cls, limits: models.ContextConfig, policy: models.CompactionConfig) -> "Budget":
        def available(window: int) -> int:
            return window - policy.reserve(window)

        # 软窗口只控制压缩时机，真实窗口还必须给本次输出留出空间。
        hard = min(available(limits.max_context_window),
                   limits.max_input_tokens or limits.max_context_window)
        trigger = min(available(limits.context_window), hard)
        if trigger <= 0:
            raise llm.TurnError("模型上下文没有可用输入空间，请检查窗口和预留量。")
        return cls(limits.context_window, int(trigger * policy.precompact_ratio), trigger,
                   min(policy.keep_max_tokens, int(trigger * policy.keep_ratio)), hard)


def turn_start(event: Event) -> bool:
    # 旧会话没有显式边界，只有这类历史才需要从用户输入推断。
    return event.type == "turn_start" or (event.type == "user_message" and not event.payload.get("run_id"))


def compression_end(history: list[Event], keep: int) -> int:
    """仅考虑当前用户消息之前的历史。完整保留最近一轮，再按预算逆序扩展。"""
    starts = [i for i, event in enumerate(history) if turn_start(event)]
    boundary = len(history)
    remaining = keep
    extra = int(keep * models.catalog.compaction.keep_overflow_ratio)
    protected = False
    for start in reversed(starts):
        turn = history[start:boundary]
        if not any(e.type == "agent_end" for e in turn):
            # 分支继承的运行中任务不消耗近期已完成轮次的额度。
            boundary = start
            continue
        cost = (len(encode(to_llm_messages(turn))) + 3) // 4
        if protected and (remaining <= 0 or cost > remaining + extra):
            break
        remaining -= cost
        protected = True
        boundary = start
    return history[boundary - 1].seq if starts and boundary else 0


class ContextManager:
    def __init__(self, log: SessionLog, model: str | None, effort: str | None,
                 system: str, schemas: list[dict]):
        self.log = log
        self.model, self.effort = models.resolve_model(model, effort)
        self.system = system
        self.schemas = schemas
        self.counter = TokenCounter(log.token_anchor)
        limits = models.get_model(self.model).context
        self.budget = Budget.calculate(limits, models.catalog.compaction) if limits else None
        self.previous: dict | None = None
        self.job: SummaryJob | None = None
        self.ready: dict | None = None
        self.failed = False
        events = log.events
        self.start = next((i for i in range(len(events) - 1, -1, -1)
                           if turn_start(events[i])), 0)
        self.history = events[:self.start]
        self.cutoff: int | None = None
        self.prefix: list[dict] = []

    @property
    def pending(self) -> asyncio.Task[dict] | None:
        return self.job.task if self.job else None

    async def load(self):
        if self.budget and self.history and not self.log.temporary:
            key = self.log.scope
            self.previous = await store.latest_summary(key, "applied")
            if self.previous and not self.matches_history(self.previous):
                await store.invalidate_summaries(key)
                self.previous = None
            self.job = compactions.jobs.get(key)
            if self.pending is None:
                self.ready = await store.latest_summary(key, "ready")
        self.rebuild_prefix()

    def matches_history(self, record: dict) -> bool:
        end = record["end_seq"]
        return (any(e.seq == end for e in self.history)
                and record["history_version"] == history_version(self.history, end))

    def rebuild_prefix(self):
        end = self.previous["end_seq"] if self.previous else 0
        self.prefix = history_prefix(self.system, self.previous, [e for e in self.history if e.seq > end])

    def build(self, skill_outputs: dict[str, str]) -> tuple[list[dict], Measurement]:
        events = self.log.events[self.start:]
        current_messages = to_llm_messages(events)
        # 显式技能属于本轮用户请求，正文只写入发送副本，不伪造模型的工具调用。
        instructions = ""
        users = iter(m for m in current_messages if m["role"] == "user")
        target = None
        for event in events:
            if event.type in {"user_message", "user_steer"}:
                target = next(users)
            if event.type == "skill_end" and not event.payload.get("failed"):
                body = skill_outputs.get(event.payload.get("call_id"))
                if body and target is not None:
                    instruction = f"\n\n本轮用户指定的技能 {event.payload['name']} 已加载，请遵循以下指令：\n{body}"
                    instructions += instruction
                    target["content"] += instruction
        messages = self.prefix + current_messages
        categories = []
        for i, message in enumerate(messages):
            current = i >= len(self.prefix)
            call_id = message.get("tool_call_id")
            if current and call_id in skill_outputs:
                message["content"] = skill_outputs[call_id]
                category = "skills"
            elif i == 0:
                category = "system"
            elif message["role"] == "tool":
                category = "tool_results"
            else:
                category = "current_task" if current else "history"
            categories.append(category)

        prepared, _ = llm.prepare_messages(messages, self.schemas, self.model, self.effort)
        scope = llm.context_scope(self.model) + str(self.effort)
        count = self.counter.measure(scope, self.schemas, prepared, categories)
        if instructions:
            # 正文已计入用户消息，只调整分类，不重复计入总量。
            size = min(count.breakdown["current_task"], estimate_text(instructions))
            count.breakdown["current_task"] -= size
            count.breakdown["skills"] = count.breakdown.get("skills", 0) + size
        return messages, count

    def start_summary(self, *, standalone: bool = False):
        if self.cutoff is None:
            self.cutoff = compression_end(self.history, self.budget.keep)
        if self.cutoff <= (self.previous["end_seq"] if self.previous else 0):
            return
        if self.pending is None and self.ready is None and not self.failed:
            snapshot = Snapshot.capture(
                self.log.scope, self.history, self.previous, self.cutoff, self.model, self.log.temporary,
                system=self.system, schemas=self.schemas, effort=self.effort, standalone=standalone,
            )
            self.job = compactions.start(snapshot)

    async def apply(self) -> bool:
        # 生成失败和候选过期共享一次重试额度，取消信号直接向上传递。
        standalone = False
        for attempt in range(2):
            self.start_summary(standalone=standalone)
            if self.job is not None:
                job, self.job = self.job, None
                try:
                    self.ready = await job.task
                except Exception as exc:
                    logger.warning("未能生成摘要：%s", type(exc).__name__)
                    if attempt:
                        break
                    if isinstance(exc, llm.InvalidSummary):
                        standalone = True
                        continue
                    delay = retry_delay(exc)
                    if delay is None:
                        break
                    if delay:
                        await asyncio.sleep(delay)
                    # 瞬时故障重发原始快照，避免热更新改变工具定义和请求前缀。
                    self.job = compactions.start(job.snapshot)
                    continue
            record, self.ready = self.ready, None
            if not record:
                return False
            valid = (record["parent_summary_id"] == (self.previous["id"] if self.previous else None)
                     and (self.previous["end_seq"] if self.previous else 0) < record["end_seq"] <= self.cutoff
                     and self.matches_history(record))
            if not self.log.temporary:
                saved = await store.finish_summary(self.log.scope, record["id"], apply=valid)
                valid = valid and saved
            if valid:
                self.previous = record
                self.rebuild_prefix()
                return True
        self.failed = True
        return False

    async def prepare_request(self, skill_outputs: dict[str, str]) -> tuple[list[dict], Measurement]:
        messages, count = self.build(skill_outputs)
        if self.budget:
            if count.tokens >= self.budget.precompact:
                self.start_summary()
            # 跨轮取回的候选可能只覆盖部分旧历史。必要时再合并一次新增历史。
            while count.tokens >= self.budget.compact and await self.apply():
                messages, count = self.build(skill_outputs)
            if count.tokens > self.budget.hard:
                raise llm.TurnError("上下文超过模型安全容量，已保留完整历史。请缩小任务或选择更大窗口的模型。")
            await self.report(count)
        return messages, count

    async def report(self, count: Measurement, usage: Usage | None = None,
                     output: int = 0, downgraded: bool = False):
        if not self.budget:
            return
        if usage and not downgraded:
            self.counter.calibrate(count, usage)
            self.log.token_anchor = self.counter.anchor
        total = usage.prompt + usage.completion if usage else count.tokens + output
        if total >= self.budget.precompact:
            self.start_summary()
        if self.log.child or not self.log.observer:
            return
        # 仅在请求边界保存和推送用量，刷新时按事件重放。
        parts = count.breakdown.copy()
        if usage:
            output = usage.completion
            if count.tokens:
                parts = {key: int(n * usage.prompt / count.tokens) for key, n in parts.items()}
                parts["system"] += usage.prompt - sum(parts.values())
        parts["current_task"] = parts.get("current_task", 0) + output
        await self.log.append("context_usage", agent="main", model=self.model,
                              used_tokens=total, context_window=self.budget.window,
                              prompt_tokens=usage.prompt if usage else None,
                              cache_hit_tokens=usage.cache_hit if usage else None,
                              estimated=usage is None, breakdown=parts)

    async def check_tools(self, tokens: int, calls: list[llm.ToolCall], skill_outputs: dict[str, str]):
        if not self.budget:
            return
        # 先按每个工具的结果上限预警，技能正文等实际内容在下一次发请求前重新计量。
        allowance = sum(MAX_REPORT_CHARS if call.name == "wait_agent" else tools.MAX_OUTPUT_CHARS
                        for call in calls)
        if tokens + allowance >= self.budget.precompact:
            self.start_summary()
        if tokens + allowance <= self.budget.hard:
            return
        # 到达正式阈值且预估结果放不下时，先等摘要生效，再决定能否执行工具。
        before = self.build(skill_outputs)[1].tokens
        while tokens >= self.budget.compact and await self.apply():
            after = self.build(skill_outputs)[1].tokens
            tokens += after - before
            before = after
        if tokens + allowance > self.budget.hard:
            raise llm.TurnError("工具批次可能超出可用上下文，请减小本次任务范围。")
