"""`SqliteMetadataStore`: the run log in a sqlite file. For local development; deployments use `PostgresMetadataStore`."""

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import AsyncGenerator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from featherweight.db import (
    FINAL,
    STATUS_EVENT,
    AttemptFinish,
    AttemptRecord,
    AttemptRow,
    EventType,
    JobEvent,
    JobLost,
    JobOwner,
    JobRecord,
    JobRow,
    MetadataStore,
    StuckReason,
    now,
)
from featherweight.errors import SetupError
from featherweight.migrations import MIGRATIONS, Migration
from featherweight.models import Status

logger = logging.getLogger(__name__)

BUSY_TIMEOUT = 30.0  # seconds that a connection waits for another one's write lock, for a migration among others


def statements(script: str) -> list[str]:
    """The statements of a migration, one by one, so that they can run in a transaction that was begun by hand."""
    found, current = [], ""
    *parts, last = script.split(";")
    for part in parts:
        current += part + ";"
        if sqlite3.complete_statement(current):  # a `;` inside a quote or a trigger body does not end one
            found.append(current.strip())
            current = ""
    rest = (current + last).strip()
    if any(line.strip() and not line.strip().startswith("--") for line in rest.splitlines()):
        found.append(rest)  # what follows the last `;`, unless it is only blank lines and comments
    return found


DIALECT = "sqlite"


# What makes a job stuck, for each reason (docs/specs/submitted-jobs.md#what-is-stuck). The parameter is the time that its age is
# measured against. The statuses are written out, as in the index of the unfinished jobs, so that sqlite can use that index.
_STUCK = {
    StuckReason.WORKER_LOST: "status = 'RUNNING' AND lease_expires_at < ?",  # NULL, no lease, is never less
    StuckReason.NOT_CONFIRMED_QUEUED: "status = 'INIT' AND queued_at IS NULL AND executions = 0 AND created_at < ?",
}
_LIST_STUCK = (
    "SELECT *, CASE status WHEN 'RUNNING' THEN lease_expires_at ELSE created_at END AS since FROM jobs "
    f"WHERE status IN ('INIT', 'RUNNING') AND (({_STUCK[StuckReason.WORKER_LOST]}) "
    f"OR ({_STUCK[StuckReason.NOT_CONFIRMED_QUEUED]})) ORDER BY since, job_id LIMIT ?"
)


def _stamp(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


class SqliteMetadataStore(MetadataStore):
    def __init__(self, path: str | Path):
        """`path` is the sqlite file, or `":memory:"` for a database that lives in memory (no file, gone when it closes)."""
        self.path = Path(path)
        self.in_memory = str(path) == ":memory:"
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()  # one write transaction at a time: they share one connection

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("MetadataStore is not connected; call connect() first")
        return self._conn

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncGenerator[aiosqlite.Connection]:
        """One write transaction at a time on the connection, committed at the end and rolled back on any error. Everything
        that writes (the run log, the result store, the queue) goes through it, so that two tasks writing at once cannot
        commit or roll back each other's half-done work."""
        async with self._lock:
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def connect(self) -> None:
        if not self.in_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(":memory:" if self.in_memory else self.path, timeout=BUSY_TIMEOUT)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        try:
            await self._migrate()
        except BaseException:
            await self.close()
            raise
        logger.info("db_connected path=%s", self.path)

    async def _tables(self) -> set[str]:
        async with self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
            return {row["name"] for row in await cur.fetchall()}

    async def _migrate(self) -> None:
        tables = await self._tables()
        if "schema_migrations" not in tables and "attempts" in tables:
            raise SetupError(
                f"{self.path} is from before migrations (an older version of the run log). Delete it and run again: "
                "nothing is carried over."
            )
        await self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        async with self.conn.execute("SELECT version FROM schema_migrations") as cur:
            applied = {row["version"] for row in await cur.fetchall()}
        for migration in sorted(MIGRATIONS, key=lambda m: m.version):
            if migration.version not in applied:  # a database that is up to date takes no lock at all
                await self._apply(migration)

    async def _apply(self, migration: Migration) -> None:
        """One migration, in one transaction that holds the write lock from its first statement. Processes that connect at once
        wait for the lock, and the one that gets it after another has applied this migration finds it done and does nothing."""
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            async with self.conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (migration.version,)
            ) as cur:
                if await cur.fetchone() is not None:
                    await self.conn.execute("ROLLBACK")
                    return
            for statement in statements(migration.sql[DIALECT]):
                await self.conn.execute(statement)
            await self.conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?, ?)", (migration.version, migration.name, now().isoformat())
            )
            await self.conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(Exception):
                await self.conn.execute("ROLLBACK")
            raise
        logger.info("db_migrated version=%d name=%s", migration.version, migration.name)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            logger.info("db_closed path=%s", self.path)

    # jobs

    async def _write_event(
        self,
        job_id: str,
        type: EventType,
        status: Status,
        error_type: str | None = None,
        error_hash: str | None = None,
    ) -> JobEvent:
        """Write an event in the transaction that is open. The caller commits, and publishes the event after."""
        at = now()
        cur = await self.conn.execute(
            "INSERT INTO job_events (job_id, type, status, error_type, error_hash, at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, type, status.value, error_type, error_hash, at.isoformat()),
        )
        return JobEvent(
            seq=cur.lastrowid or 0,
            job_id=job_id,
            type=type,
            status=status,
            error_type=error_type,
            error_hash=error_hash,
            at=at,
        )

    async def insert_job(self, job: JobRecord) -> str:
        job_id, name, resumed_from, resumable = job.job_id, job.name, job.resumed_from, job.resumable
        job_version, job_hash, input_hash = job.job_version, job.job_hash, job.input_hash
        parent_attempt_id = job.parent_attempt_id
        async with self.transaction():
            await self.conn.execute(
                "INSERT INTO jobs (job_id, name, status, resumable, resumed_from, job_version, job_hash, input_hash, "
                "parent_attempt_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    name,
                    Status.INIT.value,
                    int(resumable),
                    resumed_from,
                    job_version,
                    job_hash,
                    input_hash,
                    parent_attempt_id,
                    now().isoformat(),
                ),
            )
            event = await self._write_event(job_id, "queued", Status.INIT)
        self._publish(event)
        logger.info("job_created job_id=%s name=%s resumed_from=%s resumable=%s", job_id, name, resumed_from, resumable)
        return job_id

    async def insert_or_find_job(self, job: JobRecord) -> tuple[JobRow, bool]:
        job_id, name, resumed_from, resumable = job.job_id, job.name, job.resumed_from, job.resumable
        job_version, job_hash, input_hash = job.job_version, job.job_hash, job.input_hash
        trigger_source, trigger_id, scheduled_for = job.trigger_source, job.trigger_id, job.scheduled_for
        scheduled = _stamp(scheduled_for)
        event = None
        async with self.transaction():
            cur = await self.conn.execute(
                "INSERT INTO jobs (job_id, name, status, resumable, resumed_from, job_version, job_hash, input_hash, "
                "trigger_source, trigger_id, scheduled_for, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (name, trigger_source, trigger_id, COALESCE(scheduled_for, '')) DO NOTHING",
                (
                    job_id,
                    name,
                    Status.INIT.value,
                    int(resumable),
                    resumed_from,
                    job_version,
                    job_hash,
                    input_hash,
                    trigger_source,
                    trigger_id,
                    scheduled,
                    now().isoformat(),
                ),
            )
            if cur.rowcount:
                event = await self._write_event(job_id, "queued", Status.INIT)
            async with self.conn.execute(
                "SELECT * FROM jobs WHERE name = ? AND trigger_source = ? AND trigger_id = ? "
                "AND COALESCE(scheduled_for, '') = COALESCE(?, '')",
                (name, trigger_source, trigger_id, scheduled),
            ) as found:
                row = await found.fetchone()
        assert row is not None  # it was there, or this call wrote it, and jobs are not deleted
        found_job = self._job(row)
        if event is not None:
            self._publish(event)
            logger.info(
                "job_created job_id=%s name=%s resumed_from=%s resumable=%s", job_id, name, resumed_from, resumable
            )
        return found_job, event is not None

    async def rewrite_unqueued_job(
        self,
        job_id: str,
        input_hash: str,
        job_version: str | None,
        job_hash: str | None,
        resumed_from: str | None,
        resumable: bool,
    ) -> bool:
        async with self.transaction() as conn:
            cur = await conn.execute(
                "UPDATE jobs SET input_hash = ?, job_version = ?, job_hash = ?, resumed_from = ?, resumable = ? "
                "WHERE job_id = ? AND status = ? AND queued_at IS NULL",
                (input_hash, job_version, job_hash, resumed_from, int(resumable), job_id, Status.INIT.value),
            )
            return cur.rowcount == 1

    async def mark_job_queued(self, job_id: str, input_hash: str) -> bool:
        async with self.transaction() as conn:
            cur = await conn.execute(
                "UPDATE jobs SET queued_at = ? WHERE job_id = ? AND queued_at IS NULL AND input_hash = ?",
                (now().isoformat(), job_id, input_hash),
            )
            return cur.rowcount == 1

    async def fail_job_from_message(
        self,
        job_id: str,
        input_hash: str,
        error_type: str,
        error_hash: str,
        *,
        owner: JobOwner | None = None,
    ) -> bool:
        who = " AND worker_id = ? AND executions = ?" if owner is not None else ""
        moment = now().isoformat()
        return await self._take(
            job_id,
            "UPDATE jobs SET status = ?, completed_at = ?, error_type = ?, error_hash = ?, lease_expires_at = NULL, "
            f"queued_at = COALESCE(queued_at, ?) WHERE job_id = ? AND input_hash = ? AND status = ?{who}",
            (
                Status.FAILED.value,
                moment,
                error_type,
                error_hash,
                moment,
                job_id,
                input_hash,
                (Status.INIT if owner is None else Status.RUNNING).value,
                *([owner.worker_id, owner.executions] if owner is not None else []),
            ),
            "failed",
            Status.FAILED,
            error_type,
            error_hash,
        )

    async def set_job_status(
        self,
        job_id: str,
        status: Status,
        *,
        error_type: str | None = None,
        error_hash: str | None = None,
        owner: JobOwner | None = None,
    ) -> None:
        status = Status(status)
        failed = status is Status.FAILED
        started = ", started_at = ?" if status in (Status.RUNNING, Status.INIT) else ""
        if status is Status.INIT:
            started += ", worker_id = NULL, lease_expires_at = NULL"  # back in the queue: nobody owns it
        elif status in FINAL:
            started += ", lease_expires_at = NULL"
        who = " AND worker_id = ? AND executions = ? AND status = ?" if owner is not None else ""
        async with self.transaction():
            cur = await self.conn.execute(
                f"UPDATE jobs SET status = ?, completed_at = ?, error_type = ?, error_hash = ?{started} WHERE job_id = ?{who}",
                (
                    status.value,
                    now().isoformat() if status in FINAL else None,
                    error_type if failed else None,
                    error_hash if failed else None,
                    *([now().isoformat() if status is Status.RUNNING else None] if "started_at" in started else []),
                    job_id,
                    *([owner.worker_id, owner.executions, Status.RUNNING.value] if owner is not None else []),
                ),
            )
            if cur.rowcount == 0:
                async with self.conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)) as exists:
                    if await exists.fetchone() is None:
                        raise LookupError(f"No such job: {job_id}")
                raise JobLost(f"Job {job_id} is not owned by {owner} any more")
            event = await self._write_event(
                job_id, STATUS_EVENT[status], status, error_type if failed else None, error_hash if failed else None
            )
        self._publish(event)
        log = logger.warning if failed else logger.info
        log("job_status job_id=%s status=%s error_type=%s", job_id, status.value, error_type if failed else None)

    async def request_job_cancel(self, job_id: str) -> bool:
        async with self.transaction():
            async with self.conn.execute(
                "SELECT status, cancel_requested FROM jobs WHERE job_id = ?", (job_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is None or Status(row["status"]) in FINAL:
                return False
            if row["cancel_requested"]:
                return True  # asked already: nothing changes, no second event
            await self.conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,))
            event = await self._write_event(job_id, "cancel_requested", Status(row["status"]))
        self._publish(event)
        logger.info("job_cancel_requested job_id=%s", job_id)
        return True

    async def start_job(
        self, job_id: str, worker_id: str | None = None, lease: float | None = None, *, input_hash: str | None = None
    ) -> bool:
        started = now()
        expires = (started + timedelta(seconds=lease)).isoformat() if lease is not None else None
        queued, current, queued_params, current_params = self._from_message(input_hash, started)
        return await self._take(
            job_id,
            "UPDATE jobs SET status = ?, started_at = ?, completed_at = NULL, error_type = NULL, error_hash = NULL, "
            f"worker_id = ?, lease_expires_at = ?, executions = executions + 1{queued} "
            f"WHERE job_id = ? AND status = ? AND cancel_requested = 0{current}",
            (
                Status.RUNNING.value,
                started.isoformat(),
                worker_id,
                expires,
                *queued_params,
                job_id,
                Status.INIT.value,
                *current_params,
            ),
            "running",
            Status.RUNNING,
        )

    @staticmethod
    def _from_message(input_hash: str | None, moment: datetime) -> tuple[str, str, list[str], list[str]]:
        """What a step adds for the message that a worker received, with the input hash `input_hash`: to its `SET` and to its
        `WHERE`, with the parameters of each. Nothing without a hash."""
        if input_hash is None:
            return "", "", [], []
        return ", queued_at = COALESCE(queued_at, ?)", " AND input_hash = ?", [moment.isoformat()], [input_hash]

    async def take_over_job(self, job_id: str, worker_id: str, lease: float, *, input_hash: str | None = None) -> bool:
        moment = now()
        queued, current, queued_params, current_params = self._from_message(input_hash, moment)
        async with self.transaction():
            cur = await self.conn.execute(
                "UPDATE jobs SET started_at = ?, completed_at = NULL, error_type = NULL, error_hash = NULL, worker_id = ?, "
                f"lease_expires_at = ?, executions = executions + 1{queued} "
                f"WHERE job_id = ? AND status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?{current}",
                (
                    moment.isoformat(),
                    worker_id,
                    (moment + timedelta(seconds=lease)).isoformat(),
                    *queued_params,
                    job_id,
                    Status.RUNNING.value,
                    moment.isoformat(),
                    *current_params,
                ),
            )
            if cur.rowcount == 0:
                return False
            lost = await self._write_event(job_id, "lost", Status.INIT)  # the worker was lost: back in the queue ...
            running = await self._write_event(job_id, "running", Status.RUNNING)  # ... and taken, at once
        self._publish(lost)
        self._publish(running)
        logger.warning("job_taken_over job_id=%s worker_id=%s", job_id, worker_id)
        return True

    async def fail_queued_job(self, job_id: str, error_type: str, error_hash: str) -> bool:
        return await self._take(
            job_id,
            "UPDATE jobs SET status = ?, completed_at = ?, error_type = ?, error_hash = ?, lease_expires_at = NULL, "
            "queued_at = COALESCE(queued_at, ?) "
            "WHERE job_id = ? AND (status = ? OR (status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?))",
            (
                Status.FAILED.value,
                now().isoformat(),
                error_type,
                error_hash,
                now().isoformat(),
                job_id,
                Status.INIT.value,
                Status.RUNNING.value,
                now().isoformat(),
            ),
            "failed",
            Status.FAILED,
            error_type,
            error_hash,
        )

    async def list_stuck_jobs(self, older_than: timedelta, limit: int) -> list[tuple[JobRow, StuckReason, datetime]]:
        stuck_before = now() - older_than
        before = stuck_before.isoformat()
        async with self.conn.execute(_LIST_STUCK, (before, before, limit)) as cur:
            rows = await cur.fetchall()
        reasons = {Status.RUNNING: StuckReason.WORKER_LOST, Status.INIT: StuckReason.NOT_CONFIRMED_QUEUED}
        return [(job, reasons[job.status], stuck_before) for job in map(self._job, rows)]

    async def fail_stuck_job(
        self, job_id: str, reason: StuckReason, stuck_before: datetime, error_type: str, error_hash: str
    ) -> bool:
        moment = now().isoformat()
        # A `stuck_before` that is later than now must not end a job whose lease is alive.
        expired = [moment] if reason == StuckReason.WORKER_LOST else []
        return await self._take(
            job_id,
            "UPDATE jobs SET status = ?, completed_at = ?, error_type = ?, error_hash = ?, lease_expires_at = NULL, "
            f"queued_at = COALESCE(queued_at, ?) WHERE job_id = ? AND {_STUCK[reason]}"
            f"{' AND lease_expires_at < ?' if expired else ''}",
            (
                Status.FAILED.value,
                moment,
                error_type,
                error_hash,
                moment,
                job_id,
                stuck_before.astimezone(UTC).isoformat(),
                *expired,
            ),
            "failed",
            Status.FAILED,
            error_type,
            error_hash,
        )

    async def renew_job_leases(self, worker_id: str, jobs: Mapping[str, int], lease: float) -> set[str]:
        if not jobs:
            return set()
        expires = (now() + timedelta(seconds=lease)).isoformat()
        pairs = ", ".join("(?, ?)" for _ in jobs)
        held = [value for job_id, executions in jobs.items() for value in (job_id, executions)]
        async with self.transaction() as conn:
            cur = await conn.execute(
                "UPDATE jobs SET lease_expires_at = ? WHERE worker_id = ? AND status = ? "
                f"AND (job_id, executions) IN (VALUES {pairs}) RETURNING job_id",
                [expires, worker_id, Status.RUNNING.value, *held],
            )
            return {row["job_id"] for row in await cur.fetchall()}

    async def owns_job(self, job_id: str, owner: JobOwner) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM jobs WHERE job_id = ? AND worker_id = ? AND executions = ? AND status = ?",
            (job_id, owner.worker_id, owner.executions, Status.RUNNING.value),
        ) as cur:
            return await cur.fetchone() is not None

    async def cancel_queued_job(self, job_id: str) -> bool:
        return await self._take(
            job_id,
            "UPDATE jobs SET status = ?, completed_at = ? WHERE job_id = ? AND status = ?",
            (Status.CANCELLED.value, now().isoformat(), job_id, Status.INIT.value),
            "cancelled",
            Status.CANCELLED,
        )

    async def _take(
        self,
        job_id: str,
        sql: str,
        params: tuple[Any, ...],
        type: EventType,
        status: Status,
        error_type: str | None = None,
        error_hash: str | None = None,
    ) -> bool:
        """A compare-and-set on a job: the update has the old status in its `WHERE`, and the event is written in the same
        transaction only if the update changed a row."""
        async with self.transaction():
            cur = await self.conn.execute(sql, params)
            if cur.rowcount == 0:
                return False
            event = await self._write_event(job_id, type, status, error_type, error_hash)
        self._publish(event)
        logger.info("job_status job_id=%s status=%s", job_id, status.value)
        return True

    async def list_cancel_requested(self, job_ids: Sequence[str]) -> set[str]:
        if not job_ids:
            return set()
        marks = ", ".join("?" for _ in job_ids)
        final = [status.value for status in FINAL]
        async with self.conn.execute(
            f"SELECT job_id FROM jobs WHERE job_id IN ({marks}) AND cancel_requested = 1 "
            f"AND status NOT IN ({', '.join('?' for _ in final)})",
            [*job_ids, *final],
        ) as cur:
            return {row["job_id"] for row in await cur.fetchall()}

    async def get_job(self, job_id: str) -> JobRow | None:
        async with self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)) as cur:
            row = await cur.fetchone()
        return self._job(row) if row else None

    # job events

    async def list_job_events(self, job_id: str, after: int = 0, limit: int | None = None) -> list[JobEvent]:
        sql = "SELECT * FROM job_events WHERE job_id = ? AND seq > ? ORDER BY seq"
        params: list[Any] = [job_id, after]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        async with self.conn.execute(sql, params) as cur:
            return [self._event(row) for row in await cur.fetchall()]

    async def poll_job_events(self, job_ids: Sequence[str], after: int = 0) -> list[JobEvent]:
        if not job_ids:
            return []
        marks = ", ".join("?" for _ in job_ids)
        async with self.conn.execute(
            f"SELECT * FROM job_events WHERE job_id IN ({marks}) AND seq > ? ORDER BY seq", [*job_ids, after]
        ) as cur:
            return [self._event(row) for row in await cur.fetchall()]

    @staticmethod
    def _event(row: aiosqlite.Row) -> JobEvent:
        data: dict[str, Any] = dict(row)
        data["at"] = datetime.fromisoformat(data["at"])
        return JobEvent(**data)

    @staticmethod
    def _job(row: aiosqlite.Row) -> JobRow:
        data: dict[str, Any] = dict(row)
        data["resumable"] = bool(data["resumable"])
        data["cancel_requested"] = bool(data["cancel_requested"])
        for column in ("created_at", "started_at", "completed_at", "lease_expires_at", "scheduled_for", "queued_at"):
            data[column] = datetime.fromisoformat(data[column]) if data[column] else None
        return JobRow(**data)

    # attempts

    async def create_attempt(self, run: AttemptRecord) -> str:
        async with self.transaction() as conn:
            await conn.execute(
                """INSERT INTO attempts (
                       attempt_id, run_id, attempt, job_id, parent_attempt_id, depth, agent_name, agent_version,
                       agent_hash, system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash,
                       identity_hash, reused_from_attempt_id, job_execution, thread_id, group_id, status, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                             COALESCE(?, (SELECT executions FROM jobs WHERE job_id = ?)), ?, ?, ?, ?)""",
                (
                    run.attempt_id,
                    run.run_id,
                    run.attempt,
                    run.job_id,
                    run.parent_attempt_id,
                    run.depth,
                    run.agent_name,
                    run.agent_version,
                    run.agent_hash,
                    run.system_prompt_hash,
                    run.tools_hash,
                    run.provider,
                    run.model_name,
                    run.reasoning,
                    json.dumps(run.settings),
                    run.input_hash,
                    run.identity_hash,
                    run.reused_from_attempt_id,
                    run.job_execution,
                    run.job_id,  # no execution given: the job's `executions` now
                    run.thread_id,
                    run.group_id,
                    Status.INIT.value,
                    now().isoformat(),
                ),
            )
        logger.info(
            "attempt_created attempt_id=%s run_id=%s attempt=%d job_id=%s group_id=%s agent=%s version=%s model=%s "
            "parent_attempt_id=%s depth=%d",
            run.attempt_id,
            run.run_id,
            run.attempt,
            run.job_id,
            run.group_id,
            run.agent_name,
            run.agent_version,
            run.model_name,
            run.parent_attempt_id,
            run.depth,
        )
        return run.attempt_id

    async def start_attempt(self, attempt_id: str) -> None:
        await self._set_run(attempt_id, status=Status.RUNNING.value, started_at=now().isoformat())
        logger.info("attempt_running attempt_id=%s", attempt_id)

    async def finish_attempt(self, attempt_id: str, end: AttemptFinish) -> None:
        await self._set_run(
            attempt_id,
            status=end.status.value,
            completed_at=now().isoformat(),
            output_hash=end.output_hash,
            error_type=end.error_type,
            error_hash=end.error_hash,
            input_tokens=end.input_tokens,
            output_tokens=end.output_tokens,
            latency_ms=end.latency_ms,
            reported_model_name=end.reported_model_name,
        )
        log = logger.warning if end.status is Status.FAILED else logger.info
        log(
            "attempt_finished attempt_id=%s status=%s input_tokens=%s output_tokens=%s latency_ms=%s error_type=%s",
            attempt_id,
            end.status.value,
            end.input_tokens,
            end.output_tokens,
            end.latency_ms,
            end.error_type,
        )

    async def get_attempt(self, attempt_id: str) -> AttemptRow | None:
        async with self.conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)) as cur:
            row = await cur.fetchone()
        return self._attempt(row) if row else None

    async def job_has_other_identity(self, job_id: str, identity_hash: str | None) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM attempts WHERE job_id = ? AND identity_hash IS NOT ? LIMIT 1", (job_id, identity_hash)
        ) as cur:
            return await cur.fetchone() is not None

    async def find_reusable_attempt(
        self,
        job_id: str,
        agent_hash: str,
        input_hash: str,
        identity_hash: str | None,
        before_execution: int | None = None,
    ) -> AttemptRow | None:
        bound = " AND job_execution < ?" if before_execution is not None else ""
        async with self.conn.execute(
            f"""SELECT * FROM attempts WHERE job_id = ? AND agent_hash = ? AND input_hash = ? AND identity_hash IS ?
               AND status = ? AND depth = 1{bound} ORDER BY seq LIMIT 1""",
            (
                job_id,
                agent_hash,
                input_hash,
                identity_hash,
                Status.SUCCESS.value,
                *([before_execution] if bound else []),
            ),
        ) as cur:
            row = await cur.fetchone()
        return self._attempt(row) if row else None

    async def list_jobs(self, *, group_id: str) -> list[JobRow]:
        sql = (
            "SELECT * FROM jobs WHERE parent_attempt_id IN (SELECT attempt_id FROM attempts WHERE group_id = ?) "
            "ORDER BY created_at, job_id"
        )
        async with self.conn.execute(sql, (group_id,)) as cur:
            rows = await cur.fetchall()
        return [self._job(r) for r in rows]

    async def list_attempts(
        self, *, job_id: str | None = None, run_id: str | None = None, group_id: str | None = None
    ) -> list[AttemptRow]:
        where, params = [], []
        if job_id is not None:
            where.append("job_id = ?")
            params.append(job_id)
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if group_id is not None:
            where.append("group_id = ?")
            params.append(group_id)
        sql = "SELECT * FROM attempts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq"
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._attempt(r) for r in rows]

    async def _set_run(self, attempt_id: str, **columns: Any) -> None:
        assignments = ", ".join(f"{c} = ?" for c in columns)
        async with self.transaction() as conn:
            cur = await conn.execute(
                f"UPDATE attempts SET {assignments} WHERE attempt_id = ?", (*columns.values(), attempt_id)
            )
        if cur.rowcount == 0:
            raise LookupError(f"No such run: {attempt_id}")

    @staticmethod
    def _attempt(row: aiosqlite.Row) -> AttemptRow:
        data: dict[str, Any] = dict(row)
        data["settings"] = json.loads(data["settings"])
        for column in ("created_at", "started_at", "completed_at"):
            data[column] = datetime.fromisoformat(data[column]) if data[column] else None
        return AttemptRow(**data)
