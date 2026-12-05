"""`PostgresMetadataStore`: the run log in Postgres, for a deployment. `SqliteMetadataStore` is the one for local development.

It implements the same `MetadataStore` abstract class with the same records and rows, with native types (timestamptz, jsonb,
boolean, an identity column). The tables live in their own schema (default `featherweight`), so they never collide with an
application's tables. There is no result store for Postgres: where a deployment keeps the outputs that resuming needs is for
the user to decide, so pass `results=` to the runner. Needs the extra `featherweight[postgres]` (`psycopg`, version 3, and
`psycopg_pool`).

Calls can be concurrent: a database keeps a pool of connections, and each call takes one of its own
(docs/specs/persistence.md#the-connection-pool).
"""

import contextlib
import logging
import re
from collections.abc import AsyncGenerator, Mapping, Sequence
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from featherweight import config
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
from featherweight.migrations import MIGRATIONS
from featherweight.model_settings import require
from featherweight.models import Status

logger = logging.getLogger(__name__)

DIALECT = "postgres"
SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
LONG_WAIT_S = 1.0  # a call that waited this long for a connection logs a warning: a call holds one for milliseconds

# What is read is named, column by column. psycopg prepares a query that it repeats, and Postgres refuses a prepared `SELECT *` once its
# table has a new column ("cached plan must not change result type"): a process that was running would fail when a newer one migrates.
JOB_COLUMNS = ", ".join(JobRow.model_fields)
EVENT_COLUMNS = ", ".join(JobEvent.model_fields)
ATTEMPT_COLUMNS = ", ".join(AttemptRow.model_fields)

# `scheduled_for` as the unique index of a trigger reads it: it must be written the same way to be found by that index.
SCHEDULE_KEY = "COALESCE({}, '-infinity'::timestamptz)"


# What makes a job stuck, for each reason (docs/specs/submitted-jobs.md#what-is-stuck). `{}` is the time that its age is measured
# against. The statuses are written out, as in the index of the unfinished jobs, so that Postgres can use that index.
_STUCK = {
    StuckReason.WORKER_LOST: "status = 'RUNNING' AND lease_expires_at < {}",  # NULL, no lease, is never less
    StuckReason.NOT_CONFIRMED_QUEUED: "status = 'INIT' AND queued_at IS NULL AND executions = 0 AND created_at < {}",
}
# The database's clock says what `stuck_before` is, as it says when a lease ends.
_LIST_STUCK = (
    f"SELECT {JOB_COLUMNS}, stuck_before, CASE status WHEN 'RUNNING' THEN lease_expires_at ELSE created_at END AS since "
    "FROM jobs, (SELECT now() - %s AS stuck_before) AS asked WHERE status IN ('INIT', 'RUNNING') "
    f"AND (({_STUCK[StuckReason.WORKER_LOST].format('stuck_before')}) "
    f"OR ({_STUCK[StuckReason.NOT_CONFIRMED_QUEUED].format('stuck_before')})) ORDER BY since, job_id LIMIT %s"
)


class PostgresMetadataStore(MetadataStore):
    def __init__(self, dsn: str, schema: str = "featherweight", pool_size: int | None = None):
        """`pool_size` is the most connections that the pool holds (`FTW_PG_POOL_SIZE`, else 5). One of them is kept when
        idle."""
        if not SCHEMA_NAME.match(schema):
            raise ValueError(
                f"The schema {schema!r} must be lowercase letters, digits and underscores, starting with a letter"
            )
        self.dsn = dsn
        self.schema = schema
        self.pool_size = int(config.PG_POOL_SIZE.read(pool_size) or 0)  # FTW_PG_POOL_SIZE
        self._pool: Any = None

    async def connect(self) -> None:
        psycopg = require("psycopg", "postgres")
        rows = require("psycopg.rows", "postgres")
        pools = require("psycopg_pool", "postgres")
        settings = {"autocommit": True, "row_factory": rows.dict_row}
        # The migrations have a connection of their own: a wrong connection string raises its own error here (the pool would
        # only say that it timed out), and the advisory lock, which a session holds, never stays in the pool.
        async with await psycopg.AsyncConnection.connect(self.dsn, **settings) as conn:
            await self._prepare_schema(conn)
        pool = pools.AsyncConnectionPool(
            self.dsn,
            kwargs=settings,
            min_size=1,
            max_size=self.pool_size,
            configure=self._configure,  # every connection, also one that replaces a dead one
            check=pools.AsyncConnectionPool.check_connection,
            name=f"featherweight:{self.schema}",
            open=False,
        )
        try:
            await pool.open(wait=True)
        except BaseException:
            await pool.close()
            raise
        self._pool = pool
        logger.info("db_connected dsn=postgres schema=%s pool_size=%d", self.schema, self.pool_size)

    async def _configure(self, conn: Any) -> None:
        await conn.execute(f"SET search_path TO {self.schema}")
        await conn.execute("SET TIME ZONE 'UTC'")

    @contextlib.asynccontextmanager
    async def _connection(self) -> AsyncGenerator[Any]:
        """A connection of the pool for one call, which gives it back at the end."""
        if self._pool is None:
            raise RuntimeError("MetadataStore is not connected; call connect() first")
        asked = monotonic()
        waiting = True
        try:
            async with self._pool.connection() as conn:
                waiting = False
                self._warn_of_a_long_wait(asked)
                yield conn
        finally:
            if waiting:  # no connection came: the pool gave up, or the caller did
                self._warn_of_a_long_wait(asked)

    def _warn_of_a_long_wait(self, asked: float) -> None:
        waited = monotonic() - asked
        if waited >= LONG_WAIT_S:
            logger.warning("db_pool_wait schema=%s waited_s=%.2f pool_size=%d", self.schema, waited, self.pool_size)

    async def _prepare_schema(self, conn: Any) -> None:
        key = f"featherweight:{self.schema}"
        # Processes that connect to a fresh database at the same moment (an API and workers started together) would race to make
        # the schema and the tables. One at a time, by an advisory lock on the schema: the others wait, then find it all done.
        await conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
            await self._configure(conn)
            await self._migrate(conn)
        finally:  # closing the connection releases it too, so a failure to unlock here is harmless
            with contextlib.suppress(Exception):
                await conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    async def _tables(self, conn: Any) -> set[str]:
        cur = await conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (self.schema,)
        )
        return {row["table_name"] for row in await cur.fetchall()}

    async def _migrate(self, conn: Any) -> None:
        tables = await self._tables(conn)
        if "schema_migrations" not in tables and "attempts" in tables:
            raise SetupError(
                f"The schema {self.schema!r} is from before migrations (an older version of the run log). Drop it and run "
                "again: nothing is carried over."
            )
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL)"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        applied = {row["version"] for row in await cur.fetchall()}
        for migration in sorted(MIGRATIONS, key=lambda m: m.version):
            if migration.version in applied:
                continue
            async with conn.transaction():  # a failing migration leaves nothing behind
                await conn.execute(migration.sql[DIALECT])
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (%s, %s, %s)",
                    (migration.version, migration.name, now()),
                )
            logger.info("db_migrated version=%d name=%s", migration.version, migration.name)

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()
            logger.info("db_closed schema=%s", self.schema)

    # jobs

    async def _write_event(
        self,
        conn: Any,
        job_id: str,
        type: EventType,
        status: Status,
        error_type: str | None = None,
        error_hash: str | None = None,
    ) -> JobEvent:
        """Write an event in the transaction that is open on `conn`. The caller publishes it after the commit."""
        at = now()
        cur = await conn.execute(
            "INSERT INTO job_events (job_id, type, status, error_type, error_hash, at) VALUES (%s, %s, %s, %s, %s, %s) "
            "RETURNING seq",
            (job_id, type, status.value, error_type, error_hash, at),
        )
        row = await cur.fetchone()
        return JobEvent(
            seq=row["seq"], job_id=job_id, type=type, status=status, error_type=error_type, error_hash=error_hash, at=at
        )

    async def insert_job(self, job: JobRecord) -> str:
        job_id, name, resumed_from, resumable = job.job_id, job.name, job.resumed_from, job.resumable
        job_version, job_hash, input_hash = job.job_version, job.job_hash, job.input_hash
        parent_attempt_id = job.parent_attempt_id
        async with self._connection() as conn:
            async with conn.transaction():  # the job and its event, or neither
                await conn.execute(
                    "INSERT INTO jobs (job_id, name, status, resumable, resumed_from, job_version, job_hash, input_hash, "
                    "parent_attempt_id, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        job_id,
                        name,
                        Status.INIT.value,
                        resumable,
                        resumed_from,
                        job_version,
                        job_hash,
                        input_hash,
                        parent_attempt_id,
                        now(),
                    ),
                )
                event = await self._write_event(conn, job_id, "queued", Status.INIT)
            self._publish(event)
        logger.info("job_created job_id=%s name=%s resumed_from=%s resumable=%s", job_id, name, resumed_from, resumable)
        return job_id

    async def insert_or_find_job(self, job: JobRecord) -> tuple[JobRow, bool]:
        job_id, name, resumed_from, resumable = job.job_id, job.name, job.resumed_from, job.resumable
        job_version, job_hash, input_hash = job.job_version, job.job_hash, job.input_hash
        trigger_source, trigger_id, scheduled_for = job.trigger_source, job.trigger_id, job.scheduled_for
        at = now()
        async with self._connection() as conn:
            # One statement writes the job and its event, or neither: it needs no transaction block.
            cur = await conn.execute(
                "WITH job AS (INSERT INTO jobs (job_id, name, status, resumable, resumed_from, job_version, job_hash, input_hash, "
                "trigger_source, trigger_id, scheduled_for, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                f"ON CONFLICT (name, trigger_source, trigger_id, ({SCHEDULE_KEY.format('scheduled_for')})) DO NOTHING "
                "RETURNING job_id) "
                "INSERT INTO job_events (job_id, type, status, at) SELECT job_id, 'queued', 'INIT', %s FROM job RETURNING seq",
                (
                    job_id,
                    name,
                    Status.INIT.value,
                    resumable,
                    resumed_from,
                    job_version,
                    job_hash,
                    input_hash,
                    trigger_source,
                    trigger_id,
                    scheduled_for,
                    at,
                    at,
                ),
            )
            written = await cur.fetchone()
            if written is not None:  # committed: publish before anything else is awaited
                self._publish(JobEvent(seq=written["seq"], job_id=job_id, type="queued", status=Status.INIT, at=at))
            cur = await conn.execute(
                f"SELECT {JOB_COLUMNS} FROM jobs WHERE name = %s AND trigger_source = %s AND trigger_id = %s "
                f"AND {SCHEDULE_KEY.format('scheduled_for')} = {SCHEDULE_KEY.format('%s::timestamptz')}",
                (name, trigger_source, trigger_id, scheduled_for),
            )
            found_job = JobRow(**await cur.fetchone())  # it was there, or this call wrote it, and jobs are not deleted
        if written is not None:
            logger.info(
                "job_created job_id=%s name=%s resumed_from=%s resumable=%s", job_id, name, resumed_from, resumable
            )
        return found_job, written is not None

    async def rewrite_unqueued_job(
        self,
        job_id: str,
        input_hash: str,
        job_version: str | None,
        job_hash: str | None,
        resumed_from: str | None,
        resumable: bool,
    ) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute(
                "UPDATE jobs SET input_hash = %s, job_version = %s, job_hash = %s, resumed_from = %s, resumable = %s "
                "WHERE job_id = %s AND status = %s AND queued_at IS NULL",
                (input_hash, job_version, job_hash, resumed_from, resumable, job_id, Status.INIT.value),
            )
            return cur.rowcount == 1

    async def mark_job_queued(self, job_id: str, input_hash: str) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute(
                "UPDATE jobs SET queued_at = %s WHERE job_id = %s AND queued_at IS NULL AND input_hash = %s",
                (now(), job_id, input_hash),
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
        who = " AND worker_id = %s AND executions = %s" if owner is not None else ""
        moment = now()
        return await self._take(
            job_id,
            "UPDATE jobs SET status = %s, completed_at = %s, error_type = %s, error_hash = %s, lease_expires_at = NULL, "
            f"queued_at = COALESCE(queued_at, %s) WHERE job_id = %s AND input_hash = %s AND status = %s{who}",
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
        started = ", started_at = %s" if status in (Status.RUNNING, Status.INIT) else ""
        extra = ""
        if status is Status.INIT:
            extra = ", worker_id = NULL, lease_expires_at = NULL"  # back in the queue: nobody owns it
        elif status in FINAL:
            extra = ", lease_expires_at = NULL"
        who = " AND worker_id = %s AND executions = %s AND status = %s" if owner is not None else ""
        async with self._connection() as conn:
            async with conn.transaction():  # the status and its event, or neither
                cur = await conn.execute(
                    f"UPDATE jobs SET status = %s, completed_at = %s, error_type = %s, error_hash = %s{started}{extra} "
                    f"WHERE job_id = %s{who}",
                    (
                        status.value,
                        now() if status in FINAL else None,
                        error_type if failed else None,
                        error_hash if failed else None,
                        *([now() if status is Status.RUNNING else None] if started else []),
                        job_id,
                        *([owner.worker_id, owner.executions, Status.RUNNING.value] if owner is not None else []),
                    ),
                )
                if cur.rowcount == 0:
                    exists = await (await conn.execute("SELECT 1 FROM jobs WHERE job_id = %s", (job_id,))).fetchone()
                    if exists is None:
                        raise LookupError(f"No such job: {job_id}")
                    raise JobLost(f"Job {job_id} is not owned by {owner} any more")
                event = await self._write_event(
                    conn,
                    job_id,
                    STATUS_EVENT[status],
                    status,
                    error_type if failed else None,
                    error_hash if failed else None,
                )
            self._publish(event)
        log = logger.warning if failed else logger.info
        log("job_status job_id=%s status=%s error_type=%s", job_id, status.value, error_type if failed else None)

    async def request_job_cancel(self, job_id: str) -> bool:
        async with self._connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "SELECT status, cancel_requested FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,)
                )
                row = await cur.fetchone()
                if row is None or Status(row["status"]) in FINAL:
                    return False
                if row["cancel_requested"]:
                    return True  # asked already: nothing changes, no second event
                await conn.execute("UPDATE jobs SET cancel_requested = true WHERE job_id = %s", (job_id,))
                event = await self._write_event(conn, job_id, "cancel_requested", Status(row["status"]))
            self._publish(event)
        logger.info("job_cancel_requested job_id=%s", job_id)
        return True

    @staticmethod
    def _from_message(input_hash: str | None) -> tuple[str, str, list[datetime], list[str]]:
        """What a step adds for the message that a worker received, with the input hash `input_hash`: to its `SET` and to its
        `WHERE`, with the parameters of each. Nothing without a hash."""
        if input_hash is None:
            return "", "", [], []
        return ", queued_at = COALESCE(queued_at, %s)", " AND input_hash = %s", [now()], [input_hash]

    async def start_job(
        self, job_id: str, worker_id: str | None = None, lease: float | None = None, *, input_hash: str | None = None
    ) -> bool:
        # The lease ends by the database's own clock, so that workers on different machines agree on when it does.
        expires = "now() + make_interval(secs => %s)" if lease is not None else "NULL"
        queued, current, queued_params, current_params = self._from_message(input_hash)
        return await self._take(
            job_id,
            "UPDATE jobs SET status = %s, started_at = %s, completed_at = NULL, error_type = NULL, error_hash = NULL, "
            f"worker_id = %s, lease_expires_at = {expires}, executions = executions + 1{queued} "
            f"WHERE job_id = %s AND status = %s AND NOT cancel_requested{current}",
            (
                Status.RUNNING.value,
                now(),
                worker_id,
                *([lease] if lease is not None else []),
                *queued_params,
                job_id,
                Status.INIT.value,
                *current_params,
            ),
            "running",
            Status.RUNNING,
        )

    async def take_over_job(self, job_id: str, worker_id: str, lease: float, *, input_hash: str | None = None) -> bool:
        queued, current, queued_params, current_params = self._from_message(input_hash)
        # The expiry is compared with the database's own clock, which also wrote it, so workers on different machines agree.
        async with self._connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE jobs SET started_at = %s, completed_at = NULL, error_type = NULL, error_hash = NULL, worker_id = %s, "
                    f"lease_expires_at = now() + make_interval(secs => %s), executions = executions + 1{queued} "
                    f"WHERE job_id = %s AND status = %s AND lease_expires_at IS NOT NULL AND lease_expires_at < now(){current}",
                    (now(), worker_id, lease, *queued_params, job_id, Status.RUNNING.value, *current_params),
                )
                if cur.rowcount == 0:
                    return False
                # The worker was lost: the job goes back to the queue, and is taken at once.
                lost = await self._write_event(conn, job_id, "lost", Status.INIT)
                running = await self._write_event(conn, job_id, "running", Status.RUNNING)
            self._publish(lost)
            self._publish(running)
        logger.warning("job_taken_over job_id=%s worker_id=%s", job_id, worker_id)
        return True

    async def fail_queued_job(self, job_id: str, error_type: str, error_hash: str) -> bool:
        return await self._take(
            job_id,
            "UPDATE jobs SET status = %s, completed_at = %s, error_type = %s, error_hash = %s, lease_expires_at = NULL, "
            "queued_at = COALESCE(queued_at, %s) "
            "WHERE job_id = %s AND (status = %s OR (status = %s AND lease_expires_at IS NOT NULL AND lease_expires_at < now()))",
            (
                Status.FAILED.value,
                now(),
                error_type,
                error_hash,
                now(),
                job_id,
                Status.INIT.value,
                Status.RUNNING.value,
            ),
            "failed",
            Status.FAILED,
            error_type,
            error_hash,
        )

    async def list_stuck_jobs(self, older_than: timedelta, limit: int) -> list[tuple[JobRow, StuckReason, datetime]]:
        async with self._connection() as conn:
            cur = await conn.execute(_LIST_STUCK, (older_than, limit))
            rows = await cur.fetchall()
        reasons = {Status.RUNNING: StuckReason.WORKER_LOST, Status.INIT: StuckReason.NOT_CONFIRMED_QUEUED}
        jobs = ((JobRow(**row), row["stuck_before"]) for row in rows)
        return [(job, reasons[job.status], stuck_before) for job, stuck_before in jobs]

    async def fail_stuck_job(
        self, job_id: str, reason: StuckReason, stuck_before: datetime, error_type: str, error_hash: str
    ) -> bool:
        # A `stuck_before` that is later than now must not end a job whose lease is alive. Postgres checks the whole `WHERE` again
        # on a row that another transaction changed while this one waited for it, so the check and the write are one step.
        expired = " AND lease_expires_at < now()" if reason == StuckReason.WORKER_LOST else ""
        moment = now()
        return await self._take(
            job_id,
            "UPDATE jobs SET status = %s, completed_at = %s, error_type = %s, error_hash = %s, lease_expires_at = NULL, "
            f"queued_at = COALESCE(queued_at, %s) WHERE job_id = %s AND {_STUCK[reason].format('%s')}{expired}",
            (Status.FAILED.value, moment, error_type, error_hash, moment, job_id, stuck_before),
            "failed",
            Status.FAILED,
            error_type,
            error_hash,
        )

    async def renew_job_leases(self, worker_id: str, jobs: Mapping[str, int], lease: float) -> set[str]:
        if not jobs:
            return set()
        pairs = ", ".join("(%s, %s)" for _ in jobs)
        held = [value for job_id, executions in jobs.items() for value in (job_id, executions)]
        async with self._connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE jobs SET lease_expires_at = now() + make_interval(secs => %s) "
                    "WHERE worker_id = %s AND status = %s "
                    f"AND (job_id, executions) IN (VALUES {pairs}) RETURNING job_id",
                    [lease, worker_id, Status.RUNNING.value, *held],
                )
                return {row["job_id"] for row in await cur.fetchall()}

    async def owns_job(self, job_id: str, owner: JobOwner) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM jobs WHERE job_id = %s AND worker_id = %s AND executions = %s AND status = %s",
                (job_id, owner.worker_id, owner.executions, Status.RUNNING.value),
            )
            return await cur.fetchone() is not None

    async def cancel_queued_job(self, job_id: str) -> bool:
        return await self._take(
            job_id,
            "UPDATE jobs SET status = %s, completed_at = %s WHERE job_id = %s AND status = %s",
            (Status.CANCELLED.value, now(), job_id, Status.INIT.value),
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
        async with self._connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(sql, params)
                if cur.rowcount == 0:
                    return False
                event = await self._write_event(conn, job_id, type, status, error_type, error_hash)
            self._publish(event)
        logger.info("job_status job_id=%s status=%s", job_id, status.value)
        return True

    async def list_cancel_requested(self, job_ids: Sequence[str]) -> set[str]:
        if not job_ids:
            return set()
        async with self._connection() as conn:
            cur = await conn.execute(
                "SELECT job_id FROM jobs WHERE job_id = ANY(%s) AND cancel_requested AND status <> ALL(%s)",
                (list(job_ids), [status.value for status in FINAL]),
            )
            return {row["job_id"] for row in await cur.fetchall()}

    async def get_job(self, job_id: str) -> JobRow | None:
        async with self._connection() as conn:
            cur = await conn.execute(f"SELECT {JOB_COLUMNS} FROM jobs WHERE job_id = %s", (job_id,))
            row = await cur.fetchone()
            return JobRow(**row) if row else None

    # job events

    async def list_job_events(self, job_id: str, after: int = 0, limit: int | None = None) -> list[JobEvent]:
        sql = f"SELECT {EVENT_COLUMNS} FROM job_events WHERE job_id = %s AND seq > %s ORDER BY seq"
        params: list[Any] = [job_id, after]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        async with self._connection() as conn:
            cur = await conn.execute(sql, params)
            return [JobEvent(**row) for row in await cur.fetchall()]

    async def poll_job_events(self, job_ids: Sequence[str], after: int = 0) -> list[JobEvent]:
        if not job_ids:
            return []
        async with self._connection() as conn:
            cur = await conn.execute(
                f"SELECT {EVENT_COLUMNS} FROM job_events WHERE job_id = ANY(%s) AND seq > %s ORDER BY seq",
                (list(job_ids), after),
            )
            return [JobEvent(**row) for row in await cur.fetchall()]

    # attempts

    async def create_attempt(self, run: AttemptRecord) -> str:
        jsonb = require("psycopg.types.json", "postgres").Jsonb
        async with self._connection() as conn:
            await conn.execute(
                """INSERT INTO attempts (
                       attempt_id, run_id, attempt, job_id, parent_attempt_id, depth, agent_name, agent_version,
                       agent_hash, system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash,
                       identity_hash, reused_from_attempt_id, job_execution, thread_id, group_id, status, created_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                             COALESCE(%s, (SELECT executions FROM jobs WHERE job_id = %s)), %s, %s, %s, %s)""",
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
                    jsonb(run.settings),
                    run.input_hash,
                    run.identity_hash,
                    run.reused_from_attempt_id,
                    run.job_execution,
                    run.job_id,  # no execution given: the job's `executions` now
                    run.thread_id,
                    run.group_id,
                    Status.INIT.value,
                    now(),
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
        await self._set_run(attempt_id, status=Status.RUNNING.value, started_at=now())
        logger.info("attempt_running attempt_id=%s", attempt_id)

    async def finish_attempt(self, attempt_id: str, end: AttemptFinish) -> None:
        await self._set_run(
            attempt_id,
            status=end.status.value,
            completed_at=now(),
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
        async with self._connection() as conn:
            cur = await conn.execute(f"SELECT {ATTEMPT_COLUMNS} FROM attempts WHERE attempt_id = %s", (attempt_id,))
            row = await cur.fetchone()
            return AttemptRow(**row) if row else None

    async def job_has_other_identity(self, job_id: str, identity_hash: str | None) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM attempts WHERE job_id = %s AND identity_hash IS DISTINCT FROM %s LIMIT 1",
                (job_id, identity_hash),
            )
            return await cur.fetchone() is not None

    async def find_reusable_attempt(
        self,
        job_id: str,
        agent_hash: str,
        input_hash: str,
        identity_hash: str | None,
        before_execution: int | None = None,
    ) -> AttemptRow | None:
        bound = " AND job_execution < %s" if before_execution is not None else ""
        async with self._connection() as conn:
            cur = await conn.execute(
                f"""SELECT {ATTEMPT_COLUMNS} FROM attempts WHERE job_id = %s AND agent_hash = %s AND input_hash = %s
                   AND identity_hash IS NOT DISTINCT FROM %s AND status = %s AND depth = 1{bound} ORDER BY seq LIMIT 1""",
                (
                    job_id,
                    agent_hash,
                    input_hash,
                    identity_hash,
                    Status.SUCCESS.value,
                    *([before_execution] if bound else []),
                ),
            )
            row = await cur.fetchone()
            return AttemptRow(**row) if row else None

    async def list_jobs(self, *, group_id: str) -> list[JobRow]:
        sql = (
            f"SELECT {JOB_COLUMNS} FROM jobs WHERE parent_attempt_id IN (SELECT attempt_id FROM attempts WHERE group_id = %s) "
            "ORDER BY created_at, job_id"
        )
        async with self._connection() as conn:
            cur = await conn.execute(sql, (group_id,))
            return [JobRow(**row) for row in await cur.fetchall()]

    async def list_attempts(
        self, *, job_id: str | None = None, run_id: str | None = None, group_id: str | None = None
    ) -> list[AttemptRow]:
        where, params = [], []
        if job_id is not None:
            where.append("job_id = %s")
            params.append(job_id)
        if run_id is not None:
            where.append("run_id = %s")
            params.append(run_id)
        if group_id is not None:
            where.append("group_id = %s")
            params.append(group_id)
        sql = f"SELECT {ATTEMPT_COLUMNS} FROM attempts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq"
        async with self._connection() as conn:
            cur = await conn.execute(sql, params)
            return [AttemptRow(**row) for row in await cur.fetchall()]

    async def _set_run(self, attempt_id: str, **columns: Any) -> None:
        assignments = ", ".join(f"{column} = %s" for column in columns)
        async with self._connection() as conn:
            cur = await conn.execute(
                f"UPDATE attempts SET {assignments} WHERE attempt_id = %s", (*columns.values(), attempt_id)
            )
            if cur.rowcount == 0:
                raise LookupError(f"No such run: {attempt_id}")
