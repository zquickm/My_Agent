"""在模型请求边界选择历史，保留运行轮次并延迟应用后台摘要。"""

import asyncio
import logging
from dataclasses import dataclass

from app import llm, models, store, tools
from app.agent_manager import MAX_REPORT_CHARS
from app.compaction import Snapshot, SummaryJob, compactions, history_version, retry_delay
from app.events import Event
from app.session import SessionLog
from app.message_builder import ContextView, MessageBuilder, profile_at, project_index, turn_start
from app.memory import skills
from app.memory.manager import DISABLED, Memory
from app.memory.profile import PROFILE_KEY, Profile
from app.token_counter import Measurement, TokenCounter, Usage, encode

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


def compression_end(view: ContextView, keep: int, schemas: list[dict], model: str, effort: str | None) -> int:
    """用实际投影的消息计量，至少保留最近一个完整轮次。"""
    remaining = keep
    extra = int(keep * models.catalog.compaction.keep_overflow_ratio)
    protected = False
    for block in reversed(view.blocks):
        if not block.completed:
            continue
        prepared, _ = llm.prepare_messages(list(block.messages), schemas, model, effort)
        cost = (len(encode(prepared)) + 3) // 4
        if protected and (remaining <= 0 or cost > remaining + extra):
            return block.end_seq
        remaining -= cost
        protected = True
    return view.base.end_seq


class ContextManager:
    def __init__(self, log: SessionLog, model: str | None, effort: str | None,
                 system: str, schemas: list[dict], settings: store.MemorySettings = DISABLED):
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
        self.memory = Memory(settings)
        self.snapshot: dict = {}
        self.builder = MessageBuilder({}, child=log.child)
        self.view: ContextView

    @property
    def pending(self) -> asyncio.Task[dict] | None:
        return self.job.task if self.job else None

    async def load(self, catalog=None):
        events = self.log.events
        key = self.log.scope
        if not self.log.child:
            try:
                await self.memory.load()
            except (OSError, ValueError):
                logger.warning("项目记忆不可用，本轮跳过同步")
        if catalog:
            self.builder.permitted = set(catalog)
            # 分支只能恢复自己的技能，不能继承父智能体的私有正文。
            own = [e for e in events if not self.log.child or e.agent == self.log.session_id]
            self.builder.bodies = await skills.restore(own, catalog)
        if self.history and not self.log.temporary:
            self.previous = await store.latest_summary(key, "applied")
            self.job = compactions.jobs.get(key)
            if self.pending is None:
                self.ready = await store.latest_summary(key, "ready")
        await self.load_snapshot()
        await self.sync_index(events)
        self.builder.observe(events)
        if self.previous and not self.matches_history(self.previous):
            await self.invalidate()
        else:
            self.rebuild_prefix()

    async def invalidate(self):
        # 原始事件仍在，撤销或版本不匹配时可以从初始快照重新投影。
        await compactions.cancel(*self.log.scope)
        if not self.log.temporary:
            await store.invalidate_summaries(self.log.scope)
        self.job = self.ready = self.previous = self.cutoff = None
        await self.load_snapshot()
        self.rebuild_prefix()

    async def on_delete(self, event: Event):
        self.builder.observe([event])
        if self.previous or self.job or self.ready:
            await self.invalidate()
        else:
            self.rebuild_prefix()

    async def new_snapshot(self, index: dict, record: dict | None) -> dict:
        project = self.memory.project
        agents = await project.run(project.agents) if project else ""
        return dict(agents=agents, index=index, instructions=record["instructions"] if record else [])

    async def load_snapshot(self):
        if self.log.child or self.log.temporary:
            self.snapshot = await self.new_snapshot({}, self.previous)
            return
        end = self.previous["end_seq"] if self.previous else 0
        saved = await store.memory_snapshot(self.log.scope, end)
        if saved is None:
            initial = await self.new_snapshot(self.memory.index(), self.previous)
            if self.memory.profile is not None:
                initial["profile"] = self.memory.profile.snapshot()
            saved = await store.memory_snapshot(self.log.scope, end, initial)
        self.snapshot = saved

    async def sync_index(self, events: list[Event]):
        """每轮首次请求前同步一次。恢复中途执行的轮次时保留原来已经发送的消息。"""
        if self.log.child:
            return
        end = self.previous["end_seq"] if self.previous else 0
        profile = self.memory.profile
        previous = profile_at(self.snapshot, events, end) if profile is not None else None
        if self.log.resuming:
            # 重启后仍依据模型当时看到的版本写入，不能借用磁盘新版本覆盖并发修改。
            self.memory.profile = Profile(**previous) if previous is not None else None
            return
        user = next((e for e in events[self.start:] if e.type == "user_message"), None)
        if not user or user.memory_update is not None:
            return
        changes = {}
        if self.memory.available:
            old = project_index(self.snapshot["index"], events, end)
            new = self.memory.index()
            changes = {k: new.get(k) for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)}
        if profile is not None and profile.snapshot() != previous:
            changes[PROFILE_KEY] = profile.snapshot()
        if changes:
            await store.bind_memory_update(self.log.session_id, user, changes)

    def matches_history(self, record: dict) -> bool:
        end = record["end_seq"]
        return (any(e.seq == end for e in self.history)
                and record["history_version"] == history_version(
                    self.history, end, max(self.builder.revoked.values(), default=0), frozenset(self.builder.bodies)))

    def rebuild_prefix(self):
        self.view = self.builder.build(self.system, self.snapshot, self.previous, self.history)

    def build(self) -> tuple[list[dict], Measurement]:
        events = self.log.events_from(self.start)
        current = self.builder.build_turn(events, current=True)
        messages, categories = self.view.with_current(current)
        prepared, _ = llm.prepare_messages(messages, self.schemas, self.model, self.effort)
        scope = llm.context_scope(self.model) + str(self.effort)
        count = self.counter.measure(scope, self.schemas, prepared, categories)
        for block in (*self.view.blocks, current):
            if block.explicit_tokens:
                key = "current_task" if block is current else "history"
                size = min(count.breakdown.get(key, 0), block.explicit_tokens)
                count.breakdown[key] -= size
                count.breakdown["skills"] = count.breakdown.get("skills", 0) + size
        return messages, count

    def start_summary(self, *, standalone: bool = False):
        if self.cutoff is None:
            self.cutoff = compression_end(self.view, self.budget.keep, self.schemas, self.model, self.effort)
        if self.cutoff <= (self.previous["end_seq"] if self.previous else 0):
            return
        if self.pending is None and self.ready is None and not self.failed:
            snapshot = Snapshot.capture(
                self.log.scope, self.history, self.previous, self.cutoff, self.model, self.log.temporary,
                view=self.view, schemas=self.schemas, effort=self.effort, standalone=standalone,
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
            baseline = None
            if valid:
                index = project_index(self.snapshot["index"], self.history, self.view.base.end_seq, record["end_seq"])
                baseline = await self.new_snapshot(index, record)
                if not self.log.child:
                    baseline["profile"] = profile_at(self.snapshot, self.history, self.view.base.end_seq,
                                                     record["end_seq"])
            if not self.log.temporary:
                saved = await store.finish_summary(self.log.scope, record["id"], apply=valid,
                                                   snapshot=None if self.log.child else baseline)
                valid = valid and saved
            if valid:
                self.snapshot = baseline
                self.previous = record
                self.rebuild_prefix()
                return True
        self.failed = True
        return False

    async def prepare_request(self) -> tuple[list[dict], Measurement]:
        messages, count = self.build()
        if self.budget:
            if count.tokens >= self.budget.precompact:
                self.start_summary()
            # 跨轮取回的候选可能只覆盖部分旧历史。必要时再合并一次新增历史。
            while count.tokens >= self.budget.compact and await self.apply():
                messages, count = self.build()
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

    async def check_tools(self, tokens: int, calls: list[llm.ToolCall]):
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
        before = self.build()[1].tokens
        while tokens >= self.budget.compact and await self.apply():
            after = self.build()[1].tokens
            tokens += after - before
            before = after
        if tokens + allowance > self.budget.hard:
            raise llm.TurnError("工具批次可能超出可用上下文，请减小本次任务范围。")
