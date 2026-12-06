"""`PostgresScheduleStore`: schedules in Postgres, for deployment. Needs the `postgres` extra."""

import builtins
import contextlib
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from featherweight import config
from featherweight.jobs import Job, JobsLookup
from featherweight.migrations import Migration
from featherweight.model_settings import require
from featherweight.models import AgentBase
from featherweight.postgres import SCHEMA_NAME
from featherweight.scheduler.stored import COLUMNS, Change, ScheduleRow, StoredScheduleStore

logger = logging.getLogger(__name__)

MIGRATIONS = (
    Migration(
        version=1,
        name="schedules",
        sql={
            "postgres": """
CREATE TABLE schedules (
    id              text PRIMARY KEY,
    job             text NOT NULL,
    input           json NOT NULL,
    identity        json,
    identity_kind   text,
    cron            text,
    every           json,
    start_at        timestamptz,
    timezone        text NOT NULL,
    paused          boolean NOT NULL,
    next_due        timestamptz NOT NULL,
    last_job_id     text,
    skip_if_running boolean NOT NULL,
    max_late        double precision
);
CREATE INDEX schedules_due ON schedules (next_due, id) WHERE NOT paused;
"""
        },
    ),
)

SELECT = f"SELECT {', '.join(COLUMNS)} FROM schedules"


class PostgresScheduleStore(StoredScheduleStore):
    """`PostgresScheduleStore(dsn, schema="featherweight", pool_size=None, *, jobs=(), jobs_lookup=None, identity_type=None)`. It has
    tables and migrations of its own, and may share a schema with the run log. It keeps the input and the identity of every schedule.
    Its pool holds `pool_size` connections at most (else `FTW_PG_POOL_SIZE`, else 5), as the pool of `PostgresMetadataStore` does."""

    def __init__(
        self,
        dsn: str,
        schema: str = "featherweight",
        pool_size: int | None = None,
        *,
        jobs: Sequence[type[Job] | type[AgentBase]] = (),
        jobs_lookup: JobsLookup | None = None,
        identity_type: Any = None,
    ):
        super().__init__(jobs=jobs, jobs_lookup=jobs_lookup, identity_type=identity_type)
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
        async with await psycopg.AsyncConnection.connect(self.dsn, **settings) as conn:
            await self._migrate(conn)
        pool = pools.AsyncConnectionPool(
            self.dsn,
            kwargs=settings,
            min_size=1,
            max_size=self.pool_size,
            configure=self._configure,
            check=pools.AsyncConnectionPool.check_connection,
            name=f"featherweight-schedules:{self.schema}",
            open=False,
        )
        try:
            await pool.open(wait=True)
        except BaseException:
            await pool.close()
            raise
        self._pool = pool

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()

    async def _configure(self, conn: Any) -> None:
        await conn.execute(f"SET search_path TO {self.schema}")
        await conn.execute("SET TIME ZONE 'UTC'")

    async def _migrate(self, conn: Any) -> None:
        # one process at a time, by an advisory lock that the session holds and the end of the connection releases
        key = f"featherweight:{self.schema}"  # the run log's lock too: both may create the schema
        await conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
            await self._configure(conn)
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schedule_migrations "
                "(version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL)"
            )
            cur = await conn.execute("SELECT version FROM schedule_migrations")
            applied = {row["version"] for row in await cur.fetchall()}
            for migration in MIGRATIONS:
                if migration.version in applied:
                    continue
                async with conn.transaction():
                    await conn.execute(migration.sql["postgres"])
                    await conn.execute(
                        "INSERT INTO schedule_migrations (version, name, applied_at) VALUES (%s, %s, %s)",
                        (migration.version, migration.name, datetime.now(UTC)),
                    )
                logger.info("schedule_store_migrated version=%d name=%s", migration.version, migration.name)
        finally:
            with contextlib.suppress(Exception):
                await conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    @contextlib.asynccontextmanager
    async def _connection(self) -> AsyncGenerator[Any]:
        if self._pool is None:
            raise RuntimeError("ScheduleStore is not connected; call connect() first")
        async with self._pool.connection() as conn:
            yield conn

    def _decode(self, raw: Mapping[str, Any]) -> ScheduleRow:
        values = {column: raw[column] for column in COLUMNS}
        if values["max_late"] is not None:
            values["max_late"] = timedelta(seconds=values["max_late"])
        return ScheduleRow.model_validate(values)

    async def _fetch(self, sql: str, parameters: Sequence[Any] = ()) -> builtins.list[Mapping[str, Any]]:
        async with self._connection() as conn:
            cur = await conn.execute(sql, parameters)
            return await cur.fetchall()

    async def _read(self, schedule_id: str) -> Mapping[str, Any] | None:
        rows = await self._fetch(f"{SELECT} WHERE id = %s", (schedule_id,))
        return rows[0] if rows else None

    async def _read_all(self) -> builtins.list[Mapping[str, Any]]:
        return await self._fetch(f'{SELECT} ORDER BY id COLLATE "C"')

    async def _read_due(
        self, now: datetime, after: Mapping[str, Any] | None, limit: int
    ) -> builtins.list[Mapping[str, Any]]:
        sql, parameters = f"{SELECT} WHERE NOT paused AND next_due <= %s", [now]
        if after is not None:
            sql += " AND (next_due, id) > (%s, %s)"
            parameters += [after["next_due"], after["id"]]
        return await self._fetch(sql + " ORDER BY next_due, id LIMIT %s", [*parameters, limit])

    async def _modify(self, schedule_id: str, change: Change, *, replace_unreadable: bool = False) -> None:
        wrap = require("psycopg.types.json", "postgres").Json
        async with self._connection() as conn, conn.transaction():
            # also for an id that has no row yet, which `FOR UPDATE` cannot lock
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"schedule:{schedule_id}",))
            cur = await conn.execute(f"{SELECT} WHERE id = %s FOR UPDATE", (schedule_id,))
            found = await cur.fetchone()
            row = change(self._existing(found, replace_unreadable))
            if row is None:
                return
            values = (
                row.id,
                row.job,
                wrap(row.input),
                wrap(row.identity) if row.identity is not None else None,
                row.identity_kind,
                row.cron,
                wrap(row.every.model_dump(exclude_none=True)) if row.every else None,
                row.start_at,
                row.timezone,
                row.paused,
                row.next_due,
                row.last_job_id,
                row.skip_if_running,
                row.max_late.total_seconds() if row.max_late else None,
            )
            updates = ", ".join(f"{column} = excluded.{column}" for column in COLUMNS[1:])
            await conn.execute(
                f"INSERT INTO schedules ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
                f"ON CONFLICT (id) DO UPDATE SET {updates}",
                values,
            )

    async def _pause_row(self, schedule_id: str) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute("UPDATE schedules SET paused = true WHERE id = %s", (schedule_id,))
            return cur.rowcount == 1

    async def _delete(self, schedule_id: str) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute("DELETE FROM schedules WHERE id = %s", (schedule_id,))
            return cur.rowcount == 1

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        async with self._connection() as conn:
            cur = await conn.execute(
                "UPDATE schedules SET next_due = %s, last_job_id = COALESCE(%s, last_job_id) "
                "WHERE id = %s AND next_due = %s",
                (next_due, job_id, schedule_id, expected),
            )
            return cur.rowcount == 1
