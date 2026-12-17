"""会话快照只保留调度状态。操作内容和结果由已有的有序事件日志恢复。"""

import asyncio
import json

import aiosqlite

from app import store
from app.events import Event


class Checkpointer:
    def __init__(self, sid: str):
        self.sid = sid
        self.lock = asyncio.Lock()

    async def save(self, snapshot: dict | None):
        # 同会话快照按提交顺序写入，避免较早的暂停覆盖较新的恢复。
        async with self.lock:
            async with aiosqlite.connect(store.DB_PATH) as db:
                if snapshot is None:
                    await db.execute("DELETE FROM run_checkpoints WHERE session_id=?", (self.sid,))
                else:
                    await db.execute(
                        """INSERT INTO run_checkpoints(session_id, snapshot)
                           SELECT id, ? FROM sessions WHERE id=?
                           ON CONFLICT(session_id) DO UPDATE SET snapshot=excluded.snapshot""",
                        (json.dumps(snapshot, ensure_ascii=False), self.sid),
                    )
                await db.commit()

    @staticmethod
    async def load_all():
        async with aiosqlite.connect(store.DB_PATH) as db:
            rows = await db.execute_fetchall("SELECT session_id, snapshot FROM run_checkpoints")
        return [(sid, json.loads(data)) for sid, data in rows]


def turn_events(history: list[Event], run_id: str) -> list[Event]:
    for i in range(len(history) - 1, -1, -1):
        ev = history[i]
        if ev.type == "turn_start" and ev.payload.get("run_id") == run_id:
            return history[i:]
    return []


def unresolved(events: list[Event]) -> dict:
    """仅重放状态，绝不在恢复扫描阶段调用工具。"""
    running = {}
    for event in events:
        key = event.payload.get("operation_id")
        if event.type == "operation_start":
            running[key] = event.payload
        elif event.type in {"operation_end", "tool_result", "skill_end"}:
            running.pop(key, None)
    return running


def pending_calls(events: list[Event]) -> list[Event]:
    pending = {}
    for event in events:
        key = event.payload.get("call_id")
        if event.type in {"tool_call", "skill_start"}:
            pending[key] = event
        elif event.type in {"tool_result", "skill_end"}:
            pending.pop(key, None)
    return list(pending.values())
