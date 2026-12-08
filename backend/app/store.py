"""SQLite 事件存储：events 表就是系统的全部记忆。

append-only，和内存版同一个心智模型——只是把日志放到了磁盘上。
ponytail: 每次操作新开连接，聊天量级足够；升级路径是共享一个
aiosqlite 连接（它自带写队列）。
"""
import json
from pathlib import Path

import aiosqlite

from app.events import Event

DB_PATH = Path(__file__).resolve().parent.parent / "my_agent.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plugin_manifest (
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    version TEXT NOT NULL,
    PRIMARY KEY (kind, name)
);

CREATE TABLE IF NOT EXISTS skill_bodies (
    path TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    agent TEXT NOT NULL,
    payload TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, seq);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(_SCHEMA)


async def save_event(session_id: str, ev: Event) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO events (session_id, seq, type, agent, payload, ts) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, ev.seq, ev.type, ev.agent,
             json.dumps(ev.payload, ensure_ascii=False), ev.ts),
        )
        await db.commit()


async def load_events(session_id: str) -> list[Event]:
    """按会话取全部事件，按 seq 排序——这就是"从日志重建"的原料。"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT seq, type, agent, payload, ts FROM events WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [
        Event(type=r["type"], agent=r["agent"], payload=json.loads(r["payload"]),
              seq=r["seq"], ts=r["ts"])
        for r in rows
    ]


async def list_sessions() -> list[dict]:
    """会话列表：id、事件数、最后活动时间、标题（取第一条用户消息）。"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT session_id, COUNT(*) AS n, MAX(ts) AS updated "
            "FROM events GROUP BY session_id ORDER BY updated DESC"
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for r in rows:
            async with db.execute(
                "SELECT payload FROM events WHERE session_id = ? AND type = 'user_message' "
                "ORDER BY seq LIMIT 1",
                (r["session_id"],),
            ) as cur:
                row = await cur.fetchone()
            title = json.loads(row["payload"]).get("content", "")[:30] if row else "(空会话)"
            out.append({"session_id": r["session_id"], "title": title,
                        "n_events": r["n"], "updated": r["updated"]})
    return out

async def save_plugin_manifest(
    rows: list[tuple[str, str, str, str]],
    skill_updates: list[tuple[str, str, str]],
) -> None:
    """在同一事务中发布清单和新正文，并删除已撤销的正文。"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM plugin_manifest")
        await db.executemany(
            "INSERT INTO plugin_manifest (kind, name, path, version) VALUES (?, ?, ?, ?)",
            rows,
        )
        await db.executemany(
            "INSERT INTO skill_bodies (path, version, body) VALUES (?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET version = excluded.version, body = excluded.body",
            skill_updates,
        )
        await db.execute(
            "DELETE FROM skill_bodies WHERE NOT EXISTS ("
            "SELECT 1 FROM plugin_manifest "
            "WHERE kind = 'skill' AND plugin_manifest.path = skill_bodies.path)"
        )
        await db.commit()


async def load_skill_body(path: Path, version: str) -> str:
    """按注册路径和版本读取已经发布的技能正文。"""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT body FROM skill_bodies WHERE path = ? AND version = ?",
            (str(path), version),
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        raise RuntimeError(f"已注册技能缺少正文：{path.name}（{version}）")
    return row[0]
