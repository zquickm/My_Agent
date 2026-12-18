"""保存项目、会话、聊天事件和扩展清单。"""
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import aiosqlite

from app.events import Event

DB_PATH = Path(__file__).resolve().parent.parent / "my_agent.db"
DEFAULT_PROJECT = Path(__file__).resolve().parents[2]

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

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS run_checkpoints (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    snapshot TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS child_turns (
    turn_id INTEGER PRIMARY KEY,
    parent_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    role TEXT NOT NULL,
    version TEXT NOT NULL,
    events TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_child_turns ON child_turns(parent_id, child_id, turn_id);

CREATE TABLE IF NOT EXISTS memory_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    global_memory INTEGER NOT NULL DEFAULT 0 CHECK (global_memory IN (0, 1)),
    cross_project_search INTEGER NOT NULL DEFAULT 0 CHECK (cross_project_search IN (0, 1))
);
INSERT OR IGNORE INTO memory_settings (id) VALUES (1);

CREATE TABLE IF NOT EXISTS memory_snapshots (
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    end_seq INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (session_id, agent_id, end_seq)
);

CREATE TABLE IF NOT EXISTS context_summaries (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    parent_summary_id INTEGER,
    start_seq INTEGER NOT NULL,
    end_seq INTEGER NOT NULL,
    history_version TEXT NOT NULL,
    summary TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    status TEXT NOT NULL CHECK(status IN ('ready', 'applied', 'discarded')),
    created_at REAL NOT NULL,
    applied_at REAL
);
CREATE INDEX IF NOT EXISTS idx_summary_scope
    ON context_summaries(session_id, agent_id, status, id);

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
        columns = await db.execute_fetchall("PRAGMA table_info(context_summaries)")
        if not any(column[1] == "instructions" for column in columns):
            await db.execute("ALTER TABLE context_summaries ADD COLUMN instructions TEXT NOT NULL DEFAULT '[]'")
        await db.execute(
            "INSERT OR IGNORE INTO projects (id, path) VALUES (1, ?)",
            (str(DEFAULT_PROJECT),),
        )
        await db.commit()


@dataclass(frozen=True)
class MemorySettings:
    global_memory: bool
    cross_project_search: bool


async def _read_memory_settings(db: aiosqlite.Connection) -> MemorySettings:
    rows = await db.execute_fetchall(
        "SELECT global_memory, cross_project_search FROM memory_settings WHERE id = 1"
    )
    enabled, search = rows[0]
    return MemorySettings(bool(enabled), bool(search))


async def get_memory_settings() -> MemorySettings:
    async with aiosqlite.connect(DB_PATH) as db:
        return await _read_memory_settings(db)


async def update_memory_settings(
    *, global_memory: bool | None = None, cross_project_search: bool | None = None
) -> MemorySettings:
    """只更新提交的开关，避免并发修改不同开关时覆盖彼此的设置。"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE memory_settings
               SET global_memory = COALESCE(?, global_memory),
                   cross_project_search = COALESCE(?, cross_project_search)
               WHERE id = 1""",
            (global_memory, cross_project_search),
        )
        settings = await _read_memory_settings(db)
        await db.commit()
        return settings


def _stored_payload(ev: Event) -> dict:
    """仅在本地存储时附加模型上下文及其来源。"""
    payload = ev.payload.copy()
    if ev.skill_body is not None:
        payload["_skill_body"] = ev.skill_body
    if ev.memory_update is not None:
        payload["_memory_update"] = ev.memory_update
    if ev.reasoning_content is not None:
        payload.update(_reasoning_content=ev.reasoning_content, _context_scope=ev.context_scope)
    if ev.token_anchor:
        payload["_token_anchor"] = asdict(ev.token_anchor)
    return payload


def _restore_event(data: dict) -> Event:
    reasoning = data["payload"].pop("_reasoning_content", None)
    scope = data["payload"].pop("_context_scope", None)
    anchor = data["payload"].pop("_token_anchor", None)
    private = {key: data["payload"].pop("_" + key, None) for key in ("skill_body", "memory_update")}
    return Event(**data, **private, reasoning_content=reasoning, context_scope=scope, token_anchor=anchor)


def _message_title(payload: dict) -> str:
    text = payload["content"][len(payload.get("skill_command", "")):]
    return " ".join(text.split())[:30] or "新对话"


async def save_event(session_id: str, ev: Event) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO events (session_id, seq, type, agent, payload, ts)
            SELECT id, ?, ?, ?, ?, ? FROM sessions WHERE id = ?
            """,
            (ev.seq, ev.type, ev.agent, json.dumps(_stored_payload(ev), ensure_ascii=False),
             ev.ts, session_id),
        )
        if not cursor.rowcount:
            raise LookupError("会话已删除或不存在")
        if ev.type == "user_message" and (ev.seq == 1 or (ev.seq == 2 and ev.payload.get("run_id"))):
            await db.execute("UPDATE sessions SET title = ? WHERE id = ?", (_message_title(ev.payload), session_id))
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
        _restore_event({**dict(r), "payload": json.loads(r["payload"])})
        for r in rows
    ]


async def replace_turn(sid: str, start: int, user: Event, content: str, run_id: str, last: Event) -> None:
    """在同一事务里替换目标轮次，保留之前的事件、摘要和子任务。"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        tail = await db.execute_fetchall(
            "SELECT seq, ts FROM events WHERE session_id=? ORDER BY seq DESC LIMIT 1", (sid,))
        if tail != [(last.seq, last.ts)]:
            raise ValueError("对话已更新，请刷新后重试")

        # 子任务可能是对已有角色的追加。只移除被回退的运行，保留该角色更早的轮次。
        await db.execute(
            """DELETE FROM child_turns WHERE parent_id=? AND
               json_extract(events, '$[#-1].payload.run_id') IN (
                   SELECT json_extract(payload, '$.run_id') FROM events
                   WHERE session_id=? AND seq>=? AND type='subagent_start')""",
            (sid, sid, start))
        await db.execute(
            """DELETE FROM context_summaries WHERE session_id=? AND (
               (agent_id='main' AND end_seq>=?) OR agent_id IN (
                   SELECT agent FROM events WHERE session_id=? AND seq>=? AND type='subagent_start'))""",
            (sid, start, sid, start))
        await db.execute(
            """DELETE FROM memory_snapshots WHERE session_id=? AND (end_seq>=? OR
               (agent_id!='main' AND NOT EXISTS (SELECT 1 FROM context_summaries c
                WHERE c.session_id=? AND c.agent_id=memory_snapshots.agent_id)))""", (sid, start, sid))
        await db.execute("DELETE FROM run_checkpoints WHERE session_id=?", (sid,))
        await db.execute("DELETE FROM events WHERE session_id=? AND seq>=?", (sid, start))
        now = time.time()
        payload = user.payload | {"run_id": run_id, "content": content}
        await db.executemany(
            "INSERT INTO events(session_id,seq,type,agent,payload,ts) VALUES (?,?,?,?,?,?)",
            [(sid, start, "turn_start", "assistant", json.dumps({"run_id": run_id}), now),
             (sid, start + 1, "user_message", user.agent, json.dumps(payload, ensure_ascii=False), now)])
        if start == 1 and content != user.payload["content"]:
            await db.execute("UPDATE sessions SET title=? WHERE id=?", (_message_title(payload), sid))
        await db.commit()


async def project_for_session(session_id: str) -> Path:
    """项目根目录只能由会话归属决定，模型不能传入。"""
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await db.execute_fetchall(
            "SELECT p.path FROM projects p JOIN sessions s ON s.project_id=p.id WHERE s.id=?",
            (session_id,),
        )
    if not rows:
        raise LookupError("会话不存在")
    return Path(rows[0][0])


async def list_projects() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await db.execute_fetchall("SELECT id, path FROM projects ORDER BY id")
    return [
        {"id": id_, "path": path, "name": Path(path).name or path}
        for id_, path in rows
    ]


async def register_project(path: Path) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO projects (path) VALUES (?)", (str(path),))
        [(id_,)] = await db.execute_fetchall("SELECT id FROM projects WHERE path = ?", (str(path),))
        await db.commit()
    return {"id": id_, "path": str(path), "name": path.name or str(path)}


async def create_session(project_id: int, session_id: str, excluded: tuple[str, ...] = ()) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # 查找和创建共用写事务，避免多个窗口同时创建空对话。
        await db.execute("BEGIN IMMEDIATE")
        rows = await db.execute_fetchall(
            """
            SELECT s.id AS session_id, s.project_id, s.title, s.pinned,
                   0 AS n_events, s.created AS updated
            FROM sessions AS s
            WHERE s.project_id = ? AND s.id NOT IN (SELECT value FROM json_each(?))
              AND NOT EXISTS (SELECT 1 FROM events WHERE session_id = s.id)
            ORDER BY s.created DESC, s.rowid DESC
            LIMIT 1
            """,
            (project_id, json.dumps(excluded)),
        )
        if rows:
            await db.commit()
            return dict(rows[0]) | {"pinned": bool(rows[0]["pinned"])}

        created = time.time()
        cursor = await db.execute(
            """
            INSERT INTO sessions (id, project_id, created)
            SELECT ?, id, ? FROM projects WHERE id = ?
            """,
            (session_id, created, project_id),
        )
        await db.commit()
    if not cursor.rowcount:
        return None
    return {
        "session_id": session_id, "project_id": project_id, "title": "",
        "pinned": False, "n_events": 0, "updated": created,
    }


async def has_session(session_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        return bool(await db.execute_fetchall("SELECT 1 FROM sessions WHERE id = ?", (session_id,)))


async def list_sessions() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        rows = await db.execute_fetchall(
            """
            SELECT s.id AS session_id, s.project_id, s.title, s.pinned,
                   COUNT(e.id) AS n_events, COALESCE(MAX(e.ts), s.created) AS updated
            FROM sessions AS s LEFT JOIN events AS e ON e.session_id = s.id
            GROUP BY s.id
            ORDER BY s.pinned DESC, updated DESC, s.id DESC
            """
        )
    return [dict(row) | {"pinned": bool(row["pinned"])} for row in rows]


async def set_title(session_id: str, title: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, session_id))
        await db.commit()


async def set_pinned(session_id: str, pinned: bool) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("UPDATE sessions SET pinned = ? WHERE id = ?", (pinned, session_id))
        await db.commit()
    return bool(cursor.rowcount)


async def delete_session(session_id: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM memory_snapshots WHERE session_id = ?", (session_id,))
        await db.execute("DELETE FROM context_summaries WHERE session_id = ?", (session_id,))
        await db.execute("DELETE FROM child_turns WHERE parent_id = ?", (session_id,))
        await db.execute("DELETE FROM run_checkpoints WHERE session_id = ?", (session_id,))
        await db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        await db.execute("DELETE FROM events WHERE session_id = ?", (session_id,))
        await db.commit()


async def latest_summary(key: tuple[str, str], status: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        rows = await db.execute_fetchall(
            """SELECT * FROM context_summaries WHERE session_id=? AND agent_id=? AND status=?
               ORDER BY id DESC LIMIT 1""", (*key, status),
        )
        if not rows:
            return None
        record = dict(rows[0])
        record["instructions"] = json.loads(record["instructions"])
        return record


async def invalidate_summaries(key: tuple[str, str]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM memory_snapshots WHERE session_id=? AND agent_id=? AND end_seq>0", key)
        await db.execute("UPDATE context_summaries SET status='discarded' WHERE session_id=? AND agent_id=?", key)
        await db.commit()


async def save_summary(key: tuple[str, str], record: dict) -> int:
    """只为仍存在的会话保存候选摘要，避免会话删除后残留数据。"""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO context_summaries
               (session_id, agent_id, parent_summary_id, start_seq, end_seq, history_version,
                summary, instructions, model, input_tokens, output_tokens, status, created_at)
               SELECT id, :agent, :parent_summary_id, :start_seq, :end_seq, :history_version,
                      :summary, :instructions, :model, :input_tokens, :output_tokens, 'ready', :created
               FROM sessions WHERE id=:session""",
            dict(record, session=key[0], agent=key[1], created=time.time(),
                 instructions=json.dumps(record.get("instructions", []), ensure_ascii=False)),
        )
        if not cursor.rowcount:
            raise LookupError("摘要所属会话已删除")
        await db.commit()
        return cursor.lastrowid


async def memory_snapshot(key: tuple[str, str], end: int, initial: dict | None = None) -> dict | None:
    """首次进入会话或迁移旧摘要时生成基线，重启只读取持久化副本。"""
    async with aiosqlite.connect(DB_PATH) as db:
        if initial is not None:
            await db.execute(
                """INSERT OR IGNORE INTO memory_snapshots SELECT id, ?, ?, ? FROM sessions WHERE id=?""",
                (key[1], end, json.dumps(initial, ensure_ascii=False), key[0]))
            await db.commit()
        rows = await db.execute_fetchall(
            "SELECT data FROM memory_snapshots WHERE session_id=? AND agent_id=? AND end_seq=?", (*key, end))
        return json.loads(rows[0][0]) if rows else initial


async def bind_memory_update(sid: str, user: Event, changes: dict) -> None:
    """把外部增量绑定到首次可见的用户事件，不增加公开事件或改变轮次序号。"""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """UPDATE events SET payload=json_set(payload,'$._memory_update',json(?))
               WHERE session_id=? AND seq=? AND ts=? AND type='user_message'
               AND json_type(payload,'$._memory_update') IS NULL""",
            (json.dumps(changes, ensure_ascii=False), sid, user.seq, user.ts))
        if not cursor.rowcount:
            raise ValueError("记忆同步时会话已发生变化")
        await db.commit()
    user.memory_update = changes


async def finish_summary(key: tuple[str, str], record_id: int, *, apply: bool,
                         snapshot: dict | None = None) -> bool:
    """比较父检查点后再切换，旧候选不能覆盖已生效的新版本。"""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """UPDATE context_summaries SET status=?, applied_at=?
               WHERE session_id=? AND agent_id=? AND id=? AND status='ready'
               AND (?=0 OR parent_summary_id IS (
                   SELECT MAX(id) FROM context_summaries
                   WHERE session_id=? AND agent_id=? AND status='applied'))""",
            ("applied" if apply else "discarded", time.time() if apply else None,
             *key, record_id, apply, *key),
        )
        if cursor.rowcount and apply and snapshot is not None:
            await db.execute(
                """INSERT OR REPLACE INTO memory_snapshots
                   SELECT session_id, agent_id, end_seq, ? FROM context_summaries WHERE id=?""",
                (json.dumps(snapshot, ensure_ascii=False), record_id))
        await db.commit()
        return bool(cursor.rowcount)


async def save_child_turn(parent: str, child: str, role: str, version: str, events: list[Event]) -> None:
    """在主会话仍存在时，将子会话的一轮完整事件写入同一行。"""
    data = json.dumps([ev.model_dump() | {"payload": _stored_payload(ev)} for ev in events], ensure_ascii=False)
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO child_turns (parent_id, child_id, role, version, events)
               SELECT id, ?, ?, ?, ? FROM sessions WHERE id = ?""",
            (child, role, version, data, parent),
        )
        if not cursor.rowcount:
            raise LookupError("主会话不存在")
        await db.commit()


async def load_child(parent: str, child: str) -> tuple[str, list[Event]]:
    """只能从本主会话恢复子智能体，按写入顺序重放历史。"""
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await db.execute_fetchall(
            "SELECT role, events FROM child_turns WHERE parent_id=? AND child_id=? ORDER BY turn_id",
            (parent, child),
        )
    if not rows:
        raise ValueError("当前对话中没有该子会话的已完成记录")
    return rows[-1][0], [_restore_event(ev) for _, data in rows for ev in json.loads(data)]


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
