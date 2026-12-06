"""`SqliteScheduleStore`: schedules in a sqlite file, for local development."""

import asyncio
import builtins
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from featherweight.jobs import Job, JobsLookup
from featherweight.migrations import Migration
from featherweight.models import AgentBase
from featherweight.scheduler.stored import COLUMNS, Change, ScheduleRow, StoredScheduleStore
from featherweight.sqlite import BUSY_TIMEOUT, statements

logger = logging.getLogger(__name__)

MIGRATIONS = (
    Migration(
        version=1,
        name="schedules",
        sql={
            "sqlite": """
CREATE TABLE schedules (
    id              TEXT PRIMARY KEY,
    job             TEXT NOT NULL,
    input           TEXT NOT NULL,
    identity        TEXT,
    identity_kind   TEXT,
    cron            TEXT,
    every           TEXT,
    start_at        TEXT,
    timezone        TEXT NOT NULL,
    paused          INTEGER NOT NULL CHECK (paused IN (0, 1)),
    next_due        TEXT NOT NULL,
    last_job_id     TEXT,
    skip_if_running INTEGER NOT NULL CHECK (skip_if_running IN (0, 1)),
    max_late        REAL
);
CREATE INDEX schedules_due ON schedules (next_due, id) WHERE paused = 0;
"""
        },
    ),
)


def _stamp(moment: datetime) -> str:
    """UTC, always with microseconds, so that the texts sort and compare as the times do."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _text(value: Any) -> str | None:
    return json.dumps(value) if value is not None else None


class SqliteScheduleStore(StoredScheduleStore):
    """`SqliteScheduleStore(path, jobs=(), jobs_lookup=None, identity_type=None)`. `path` is a sqlite file (it may be the run
    log's), or `":memory:"`. It has tables and migrations of its own. It keeps the input and the identity of every schedule."""

    def __init__(
        self,
        path: str | Path,
        *,
        jobs: Sequence[type[Job] | type[AgentBase]] = (),
        jobs_lookup: JobsLookup | None = None,
        identity_type: Any = None,
    ):
        super().__init__(jobs=jobs, jobs_lookup=jobs_lookup, identity_type=identity_type)
        self.path = Path(path)
        self.in_memory = str(path) == ":memory:"
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()  # one write transaction at a time: they share one connection

    @property
    def _open(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("ScheduleStore is not connected; call connect() first")
        return self._conn

    async def connect(self) -> None:
        if not self.in_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(":memory:" if self.in_memory else self.path, timeout=BUSY_TIMEOUT)
        self._conn.row_factory = aiosqlite.Row
        try:
            await self._migrate()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[aiosqlite.Connection]:
        """A write transaction that holds the file's write lock from its first statement."""
        async with self._lock:
            try:  # `BEGIN` is inside: a cancel that lands while it waits for the lock must not leave a transaction open
                await self._open.execute("BEGIN IMMEDIATE")
                yield self._open
                await self._open.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._open.execute("ROLLBACK")
                raise

    async def _migrate(self) -> None:
        await self._open.execute(
            "CREATE TABLE IF NOT EXISTS schedule_migrations "
            "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        await self._open.commit()
        for migration in MIGRATIONS:
            applied = "SELECT 1 FROM schedule_migrations WHERE version = ?"
            async with self._open.execute(applied, (migration.version,)) as cur:
                if await cur.fetchone() is not None:
                    continue
            async with self._transaction() as conn:
                async with conn.execute(applied, (migration.version,)) as cur:
                    if await cur.fetchone() is not None:  # another process applied it while this one waited
                        continue
                for statement in statements(migration.sql["sqlite"]):
                    await conn.execute(statement)
                await conn.execute(
                    "INSERT INTO schedule_migrations VALUES (?, ?, ?)",
                    (migration.version, migration.name, _stamp(datetime.now(UTC))),
                )
            logger.info("schedule_store_migrated version=%d name=%s", migration.version, migration.name)

    def _decode(self, raw: Mapping[str, Any]) -> ScheduleRow:
        values = {column: raw[column] for column in COLUMNS}
        for column in ("input", "identity", "every"):
            if values[column] is not None:
                values[column] = json.loads(values[column])
        for column in ("paused", "skip_if_running"):
            values[column] = bool(values[column])
        return ScheduleRow.model_validate(values)

    async def _fetch(self, sql: str, parameters: Sequence[Any] = ()) -> builtins.list[Mapping[str, Any]]:
        async with self._lock:  # not in the middle of a write on the same connection
            async with self._open.execute(sql, parameters) as cur:
                return [dict(row) for row in await cur.fetchall()]

    async def _read(self, schedule_id: str) -> Mapping[str, Any] | None:
        rows = await self._fetch("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        return rows[0] if rows else None

    async def _read_all(self) -> builtins.list[Mapping[str, Any]]:
        return await self._fetch("SELECT * FROM schedules ORDER BY id")

    async def _read_due(
        self, now: datetime, after: Mapping[str, Any] | None, limit: int
    ) -> builtins.list[Mapping[str, Any]]:
        sql, parameters = "SELECT * FROM schedules WHERE paused = 0 AND next_due <= ?", [_stamp(now)]
        if after is not None:
            sql += " AND (next_due, id) > (?, ?)"
            parameters += [after["next_due"], after["id"]]
        return await self._fetch(sql + " ORDER BY next_due, id LIMIT ?", [*parameters, limit])

    async def _modify(self, schedule_id: str, change: Change, *, replace_unreadable: bool = False) -> None:
        async with self._transaction() as conn:
            async with conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)) as cur:
                found = await cur.fetchone()
            row = change(self._existing(dict(found) if found is not None else None, replace_unreadable))
            if row is None:
                return
            values = (
                row.id,
                row.job,
                json.dumps(row.input),
                _text(row.identity),
                row.identity_kind,
                row.cron,
                _text(row.every.model_dump(exclude_none=True) if row.every else None),
                _stamp(row.start_at) if row.start_at else None,
                row.timezone,
                int(row.paused),
                _stamp(row.next_due),
                row.last_job_id,
                int(row.skip_if_running),
                row.max_late.total_seconds() if row.max_late else None,
            )
            await conn.execute(
                f"INSERT OR REPLACE INTO schedules ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                values,
            )

    async def _pause_row(self, schedule_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute("UPDATE schedules SET paused = 1 WHERE id = ?", (schedule_id,))
            return cur.rowcount == 1

    async def _delete(self, schedule_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
            return cur.rowcount == 1

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute(
                "UPDATE schedules SET next_due = ?, last_job_id = COALESCE(?, last_job_id) WHERE id = ? AND next_due = ?",
                (_stamp(next_due), job_id, schedule_id, _stamp(expected)),
            )
            return cur.rowcount == 1
