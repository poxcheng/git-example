from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import aiosqlite


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id        INTEGER UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    cwd             TEXT NOT NULL,
    status          TEXT NOT NULL,
    sdk_session_id  TEXT,
    pid             INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    ts         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""


TaskStatus = str  # running | paused | stopped | done | failed


@dataclass
class Task:
    id: int
    topic_id: int
    title: str
    cwd: str
    status: TaskStatus
    sdk_session_id: Optional[str]
    pid: Optional[int]
    created_at: int
    updated_at: int


def _row_to_task(row: aiosqlite.Row) -> Task:
    return Task(
        id=row["id"],
        topic_id=row["topic_id"],
        title=row["title"],
        cwd=row["cwd"],
        status=row["status"],
        sdk_session_id=row["sdk_session_id"],
        pid=row["pid"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not connected")
        return self._conn

    async def create_task(self, topic_id: int, title: str, cwd: str) -> Task:
        now = int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO tasks (topic_id, title, cwd, status, created_at, updated_at)
            VALUES (?, ?, ?, 'running', ?, ?)
            """,
            (topic_id, title, cwd, now, now),
        )
        await self.conn.commit()
        task_id = cur.lastrowid
        assert task_id is not None
        row = await (await self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
        assert row is not None
        return _row_to_task(row)

    async def get_task(self, task_id: int) -> Optional[Task]:
        row = await (await self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
        return _row_to_task(row) if row else None

    async def get_task_by_topic(self, topic_id: int) -> Optional[Task]:
        row = await (
            await self.conn.execute("SELECT * FROM tasks WHERE topic_id = ?", (topic_id,))
        ).fetchone()
        return _row_to_task(row) if row else None

    async def list_tasks(self, statuses: Optional[list[str]] = None) -> list[Task]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = await (
                await self.conn.execute(
                    f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY id",
                    statuses,
                )
            ).fetchall()
        else:
            rows = await (await self.conn.execute("SELECT * FROM tasks ORDER BY id")).fetchall()
        return [_row_to_task(r) for r in rows]

    async def update_task(
        self,
        task_id: int,
        *,
        status: Optional[str] = None,
        sdk_session_id: Optional[str] = None,
        pid: Optional[int] = None,
    ) -> None:
        fields: list[str] = []
        params: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if sdk_session_id is not None:
            fields.append("sdk_session_id = ?")
            params.append(sdk_session_id)
        if pid is not None or pid == 0:
            # Treat 0 as "clear"
            fields.append("pid = ?")
            params.append(pid if pid else None)
        if not fields:
            return
        fields.append("updated_at = ?")
        params.append(int(time.time()))
        params.append(task_id)
        await self.conn.execute(
            f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?",
            params,
        )
        await self.conn.commit()

    async def record_event(self, task_id: int, kind: str, payload: dict) -> None:
        await self.conn.execute(
            "INSERT INTO events (task_id, kind, payload, ts) VALUES (?, ?, ?, ?)",
            (task_id, kind, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )
        await self.conn.commit()
