"""PostgresMetadataStore: the same contract as sqlite, with native types, in its own schema. Needs FTW_TEST_POSTGRES_URL (the
compose service `postgres` provides it in Docker); without it the tests that need a server are skipped."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import uuid
from typing import Any

import psycopg
import pytest
from fakes import Echo, EchoInput, Reactive, structured_reply
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.sql import SQL, Identifier
from psycopg_pool import PoolTimeout

from featherweight import testing
from featherweight.db import AttemptRecord
from featherweight.errors import SetupError
from featherweight.jobs import JobContext
from featherweight.migrations import MIGRATIONS, Migration
from featherweight.models import Status
from featherweight.postgres import PostgresMetadataStore
from featherweight.runner import AgentRunner
from featherweight.testing import MemoryResultStore, check_metadata_store

URL = os.environ.get("FTW_TEST_POSTGRES_URL")
needs_postgres = pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL (docker compose up -d postgres)")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
async def schema():
    """A schema of its own for each test, dropped after it."""
    name = f"ftw_test_{uuid.uuid4().hex[:12]}"
    yield name
    async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
        await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(name)))


@contextlib.asynccontextmanager
async def own_connection(schema: str):
    """A connection that is not the database's: what it reads was committed, and what it holds blocks the database's calls."""
    async with await psycopg.AsyncConnection.connect(URL, autocommit=True, row_factory=dict_row) as conn:
        await conn.execute(SQL("SET search_path TO {}").format(Identifier(schema)))
        yield conn


async def query(schema: str, sql: Any, *params: Any):
    async with own_connection(schema) as conn:
        return await (await conn.execute(sql, params)).fetchall()


async def execute(schema: str, sql: Any, *params: Any) -> None:
    async with own_connection(schema) as conn:
        await conn.execute(sql, params or None)


# the contract


@needs_postgres
async def test_postgres_follows_the_database_contract(schema):
    await check_metadata_store(lambda: PostgresMetadataStore(URL, schema=schema))


# migrations


@needs_postgres
async def test_connect_makes_the_schema_in_its_own_schema_and_records_the_baseline(schema):
    async with PostgresMetadataStore(URL, schema=schema):
        pass
    assert await query(schema, "SELECT version, name FROM schema_migrations ORDER BY version") == [
        {"version": m.version, "name": m.name} for m in MIGRATIONS
    ]
    tables = {
        r["table_name"]
        for r in await query(schema, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", schema)
    }
    assert tables == {
        "jobs",
        "attempts",
        "job_events",
        "schema_migrations",
    }  # no results table: we ship no Postgres result store
    public = await query(
        "public",
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'attempts'",
    )
    assert public == []  # nothing in the application's own schema


@needs_postgres
async def test_a_second_connect_applies_nothing_and_keeps_the_rows(schema):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        job = await db.create_job("p")
    async with PostgresMetadataStore(URL, schema=schema) as db:
        assert await db.get_job(job) is not None
    assert (await query(schema, "SELECT COUNT(*) AS n FROM schema_migrations"))[0]["n"] == len(MIGRATIONS)


@needs_postgres
async def test_processes_that_connect_at_the_same_moment_to_a_fresh_schema_all_connect(schema):
    """An API and several workers started together on an empty database: one makes the schema, the rest wait for it."""

    async def connect() -> bool:
        async with PostgresMetadataStore(URL, schema=schema):
            return True

    assert await asyncio.gather(*(connect() for _ in range(6))) == [True] * 6
    assert await query(schema, "SELECT version FROM schema_migrations ORDER BY version") == [
        {"version": m.version} for m in MIGRATIONS
    ]  # applied once


@needs_postgres
async def test_a_new_migration_is_applied_once_and_a_failing_one_is_rolled_back(schema, monkeypatch):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        job = await db.create_job("p")
    last = MIGRATIONS[-1].version
    good = Migration(
        version=last + 1, name="second", sql={"sqlite": "", "postgres": "CREATE TABLE second (x integer);"}
    )
    monkeypatch.setattr("featherweight.postgres.MIGRATIONS", [*MIGRATIONS, good])
    async with PostgresMetadataStore(URL, schema=schema) as db:
        assert await db.get_job(job) is not None
    assert [r["version"] for r in await query(schema, "SELECT version FROM schema_migrations ORDER BY version")] == [
        *[m.version for m in MIGRATIONS],
        last + 1,
    ]

    bad = Migration(
        version=last + 2,
        name="bad",
        sql={"sqlite": "", "postgres": "CREATE TABLE half (x integer); SELECT nope FROM nowhere;"},
    )
    monkeypatch.setattr("featherweight.postgres.MIGRATIONS", [*MIGRATIONS, good, bad])
    failed = PostgresMetadataStore(URL, schema=schema)
    with pytest.raises(psycopg.errors.UndefinedTable, match="nowhere"):
        await failed.connect()
    with pytest.raises(RuntimeError, match="not connected"):
        await failed.get_job(job)
    async with own_connection(schema) as conn:  # the lock that connect() takes is free for the next process
        cur = await conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS free", (f"featherweight:{schema}",)
        )
        assert (await cur.fetchone())["free"] is True
    tables = {
        r["table_name"]
        for r in await query(schema, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", schema)
    }
    assert "half" not in tables and [
        r["version"] for r in await query(schema, "SELECT version FROM schema_migrations")
    ] == [*[m.version for m in MIGRATIONS], last + 1]


@needs_postgres
async def test_a_schema_from_before_migrations_is_refused_and_left_alone(schema):
    import psycopg

    async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
        await conn.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        await conn.execute(SQL("CREATE TABLE {}.attempts (attempt_id text)").format(Identifier(schema)))
    with pytest.raises(SetupError, match="before migrations"):
        await PostgresMetadataStore(URL, schema=schema).connect()
    tables = {
        r["table_name"]
        for r in await query(schema, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", schema)
    }
    assert tables == {"attempts"}


# native types, and no data


@needs_postgres
async def test_the_columns_have_native_types_and_there_is_no_content_column(schema):
    async with PostgresMetadataStore(URL, schema=schema):
        pass
    types = {
        (r["table_name"], r["column_name"]): r["data_type"]
        for r in await query(
            schema,
            "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = %s",
            schema,
        )
    }
    assert types[("attempts", "created_at")] == "timestamp with time zone"
    assert types[("attempts", "settings")] == "jsonb"
    assert types[("attempts", "seq")] == "bigint"
    assert types[("attempts", "latency_ms")] == "double precision"
    assert types[("jobs", "resumable")] == "boolean"
    assert types[("jobs", "completed_at")] == "timestamp with time zone"
    run_columns = {column for (table, column) in types if table == "attempts"}
    from test_migrations import EXPECTED_RUN_COLUMNS

    assert run_columns == EXPECTED_RUN_COLUMNS


@needs_postgres
async def test_the_database_itself_refuses_what_the_schema_forbids(schema):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        with pytest.raises(psycopg.errors.CheckViolation):
            await execute(
                schema, "INSERT INTO jobs (job_id, name, status, created_at) VALUES ('j', 'p', 'BOGUS', now())"
            )
        await db.create_attempt(
            AttemptRecord(
                attempt_id="r",
                run_id="i",
                attempt=1,
                agent_name="a",
                agent_version="1",
                agent_hash=sha("a"),
                system_prompt_hash=sha("p"),
                tools_hash=sha("t"),
                provider="fake",
                model_name="m",
                reasoning="low",
                settings={},
                input_hash=sha("i"),
            )  # fmt: skip
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            await execute(schema, "UPDATE attempts SET input_tokens = -1")


@needs_postgres
async def test_timestamps_come_back_timezone_aware_and_in_order(schema):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        job = await db.create_job("p")
        row = await db.get_job(job)
        assert row is not None and row.created_at.tzinfo is not None and row.created_at.utcoffset().total_seconds() == 0


# triggers, and older code on a newer schema


@needs_postgres
async def test_the_jobs_of_a_schema_from_before_triggers_keep_their_rows_and_have_no_trigger(schema, monkeypatch):
    monkeypatch.setattr("featherweight.postgres.MIGRATIONS", MIGRATIONS[:6])  # the schema before triggers
    async with PostgresMetadataStore(URL, schema=schema) as db:
        old = [await db.create_job("p"), await db.create_job("p")]
    monkeypatch.undo()
    async with PostgresMetadataStore(URL, schema=schema) as db:
        for job_id in old:
            row = await db.get_job(job_id)
            assert row is not None
            assert (row.trigger_source, row.trigger_id, row.scheduled_for, row.queued_at) == (None, None, None, None)
    types = {
        r["column_name"]: r["data_type"]
        for r in await query(
            schema,
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = 'jobs'",
            schema,
        )
    }
    assert types["scheduled_for"] == types["queued_at"] == "timestamp with time zone"
    assert types["trigger_source"] == types["trigger_id"] == "text"


@needs_postgres
@pytest.mark.parametrize("scheduled", [None, "2026-11-27T07:30:00+00:00"], ids=["no scheduled_for", "scheduled"])
async def test_postgres_itself_refuses_a_second_job_for_a_trigger(schema, scheduled):
    insert = (
        "INSERT INTO jobs (job_id, name, status, created_at, trigger_source, trigger_id, scheduled_for) "
        "VALUES (%s, 'p', 'INIT', now(), 'mail', 'm-1', %s)"
    )
    async with PostgresMetadataStore(URL, schema=schema):
        await execute(schema, insert, "first", scheduled)
        with pytest.raises(psycopg.errors.UniqueViolation):
            await execute(schema, insert, "second", scheduled)


@needs_postgres
@pytest.mark.parametrize("connections", [1, 6], ids=["one process", "several processes"])
async def test_calls_that_report_one_trigger_at_once_make_one_job(schema, connections):
    dbs = [PostgresMetadataStore(URL, schema=schema) for _ in range(connections)]
    for db in dbs:
        await db.connect()
    try:
        for trial in range(10):
            made = await asyncio.gather(
                *(
                    dbs[n % connections].create_or_find_job(
                        "p", trigger_source="mail", trigger_id=str(trial), input_hash=sha("i")
                    )
                    for n in range(8)
                )
            )
            assert [created for _, created in made].count(True) == 1
            assert len({row.job_id for row, _ in made}) == 1
            assert [e.type for e in await dbs[0].list_job_events(made[0][0].job_id)] == ["queued"]
    finally:
        for db in dbs:
            await db.close()


@needs_postgres
async def test_a_column_that_a_newer_version_adds_does_not_stop_a_connection_that_is_open(schema):
    import psycopg
    from test_migrations import read_while_a_newer_version_adds_columns

    async def add_column(table: str) -> None:
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(
                SQL("ALTER TABLE {}.{} ADD COLUMN added_later text DEFAULT 'new'").format(
                    Identifier(schema), Identifier(table)
                )
            )

    async with PostgresMetadataStore(URL, schema=schema) as db:
        await read_while_a_newer_version_adds_columns(db, add_column)


# the runner on Postgres


@needs_postgres
async def test_a_runner_on_postgres_runs_resumes_and_keeps_no_content(schema):
    from fakes import FakeSettings, runner_with, use_model  # noqa: F401  (the fake model is registered by runner_with)

    def answer(user_text, call_number):
        return structured_reply("EchoOutput", {"echoed": json.loads(user_text)["text"]})

    store = MemoryResultStore()
    async with PostgresMetadataStore(URL, schema=schema) as db:
        fake = Reactive(respond=answer, delay_s=0)
        runner = runner_with(db, fake, max_attempts=1, results=store)
        assert runner.results is store
        job = await db.create_job("p", resumable=True)
        result = await JobContext(runner=runner, job_id=job).run(Echo, EchoInput(text="secret question"))
        assert result.status is Status.SUCCESS
        retry = await db.create_job("p", resume_from=job)
        again = await JobContext(runner=runner, job_id=retry).run(Echo, EchoInput(text="secret question"))
        assert again.reused and sum(fake.counts.values()) == 1  # the second run called no model
        (first, second) = await db.list_attempts()
        assert first.output_hash == second.output_hash and second.reused_from_attempt_id == first.attempt_id

    dump = json.dumps(
        [await query(schema, f"SELECT * FROM {table}") for table in ("jobs", "attempts", "schema_migrations")],
        default=str,
    )
    assert "secret question" not in dump


@needs_postgres
async def test_postgres_has_no_default_result_store(schema):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        assert AgentRunner(db).results is None  # the user passes `results=`
        job = await db.create_job("p", resumable=True)
        retry = await db.create_job("p", resume_from=job)
        from fakes import runner_with

        runner = runner_with(
            db, Reactive(respond=lambda *_: structured_reply("EchoOutput", {"echoed": "a"}), delay_s=0), results=None
        )
        with pytest.raises(SetupError, match="no result store"):
            await JobContext(runner=runner, job_id=retry).run(Echo, EchoInput(text="a"))


# no server needed


def test_a_schema_name_must_be_a_plain_identifier():
    for bad in ("Has-Dash", "1starts", "x; DROP TABLE y", "", "UPPER"):
        with pytest.raises(ValueError, match="schema"):
            PostgresMetadataStore("postgresql://x", schema=bad)
    assert PostgresMetadataStore("postgresql://x").schema == "featherweight"


async def test_a_missing_psycopg_says_which_extra_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(SetupError, match=r"featherweight\[postgres\]"):
        await PostgresMetadataStore("postgresql://x").connect()


def test_it_is_on_the_package_without_importing_psycopg():
    import subprocess
    from pathlib import Path

    code = "import sys, featherweight as ftw; ftw.PostgresMetadataStore; print('psycopg' in sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env).stdout
    assert out.strip() == "False"


@needs_postgres
async def test_a_database_from_before_the_attempts_rename_keeps_its_rows_under_the_new_names(schema, monkeypatch):
    import psycopg

    monkeypatch.setattr("featherweight.postgres.MIGRATIONS", MIGRATIONS[:3])  # the release before the rename
    async with PostgresMetadataStore(URL, schema=schema):
        pass
    monkeypatch.undo()
    digest = sha("x")
    async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
        await conn.execute(SQL("SET search_path TO {}").format(Identifier(schema)))
        await conn.execute(
            """INSERT INTO agent_runs (agent_run_id, invocation_id, attempt, depth, agent_name, agent_version, agent_hash,
                   system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at)
               VALUES ('old-attempt', 'old-run', 2, 1, 'echo', '1', %s, %s, %s, 'fake', 'fake-model', 'low', '{}', %s,
                   'SUCCESS', now())""",
            (digest, digest, digest, digest),
        )
        columns = "(agent_run_id, invocation_id, attempt, depth, agent_name, agent_version, agent_hash, system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at"
        rest = "'echo', '1', %s, %s, %s, 'fake', 'fake-model', 'low', '{}', %s, 'SUCCESS', now()"
        await conn.execute(  # a launched agent: its attempt has a parent
            f"INSERT INTO agent_runs {columns}, parent_agent_run_id) VALUES ('old-child', 'old-run-2', 1, 2, {rest}, 'old-attempt')",
            (digest, digest, digest, digest),
        )
        await conn.execute(  # a step that a resume answered: its attempt names the one it reused
            f"INSERT INTO agent_runs {columns}, reused_from_agent_run_id) VALUES ('old-reused', 'old-run-3', 1, 1, {rest}, 'old-attempt')",
            (digest, digest, digest, digest),
        )
        await conn.execute(
            "INSERT INTO jobs (job_id, name, status, created_at, parent_agent_run_id) VALUES ('old-job', 'bg', 'INIT', now(), 'old-attempt')"
        )
    async with PostgresMetadataStore(URL, schema=schema) as db:
        row = await db.get_attempt("old-attempt")
        child, reused, job = (
            await db.get_attempt("old-child"),
            await db.get_attempt("old-reused"),
            await db.get_job("old-job"),
        )
    assert row is not None and row.run_id == "old-run" and row.attempt == 2
    assert child is not None and child.parent_attempt_id == "old-attempt" and child.depth == 2
    assert reused is not None and reused.reused_from_attempt_id == "old-attempt"
    assert job is not None and job.parent_attempt_id == "old-attempt"  # a job that an attempt started
    tables = {
        r["table_name"]
        for r in await query(schema, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", schema)
    }
    assert "attempts" in tables and "agent_runs" not in tables


@needs_postgres
async def test_the_constraints_and_the_indexes_of_attempts_do_not_carry_the_retired_table_name(schema):
    async with PostgresMetadataStore(URL, schema=schema):
        pass
    names = [
        r["name"]
        for r in await query(
            schema,
            "SELECT conname AS name FROM pg_constraint WHERE connamespace = %s::regnamespace "
            "UNION SELECT indexname FROM pg_indexes WHERE schemaname = %s "
            "UNION SELECT sequencename FROM pg_sequences WHERE schemaname = %s",
            schema,
            schema,
            schema,
        )
    ]
    assert names and not [n for n in names if "agent_run" in n], names
    assert {"attempts_pkey", "attempts_status_check", "attempts_job_id_fkey"} <= set(names)


# the connection pool, and calls made at the same time


def labelled(schema: str, **more: str) -> str:
    """A connection string whose server connections can be told from all others, by their `application_name`."""
    return make_conninfo(URL, application_name=schema, **more)


async def server_connections(schema: str) -> list[int]:
    rows = await query("public", "SELECT pid FROM pg_stat_activity WHERE application_name = %s", schema)
    return [row["pid"] for row in rows]


async def until(condition) -> None:
    async with asyncio.timeout(5):
        while not await condition():
            await asyncio.sleep(0.01)


class OneSharedConnection(PostgresMetadataStore):
    """What a `PostgresMetadataStore` was before the pool: every call on one connection, so their transactions overlap."""

    async def connect(self) -> None:
        await super().connect()
        self.shared = await psycopg.AsyncConnection.connect(self.dsn, autocommit=True, row_factory=dict_row)
        await self._configure(self.shared)

    async def close(self) -> None:
        await self.shared.close()
        await super().close()

    @contextlib.asynccontextmanager
    async def _connection(self):
        yield self.shared


@needs_postgres
@pytest.mark.parametrize("check", ["_check_creates_together", "_check_steps_together", "_check_failure_beside_writes"])
async def test_each_check_of_calls_made_together_fails_on_one_shared_connection(schema, check):
    async with OneSharedConnection(URL, schema=schema) as db:
        with pytest.raises(AssertionError):
            await asyncio.wait_for(getattr(testing, check)(db), 10)


@needs_postgres
async def test_the_kit_fails_a_database_on_one_shared_connection(schema):
    with pytest.raises(AssertionError, match="together"):
        await asyncio.wait_for(check_metadata_store(lambda: OneSharedConnection(URL, schema=schema)), 30)


@needs_postgres
async def test_what_calls_made_together_write_is_read_from_a_second_connection(schema):
    async with PostgresMetadataStore(URL, schema=schema) as db:
        jobs = await asyncio.gather(*(db.create_job("p") for _ in range(12)))
        results = await asyncio.gather(
            db.set_job_status("no-such-job", Status.RUNNING),
            *(db.set_job_status(job, Status.RUNNING) for job in jobs),
            return_exceptions=True,
        )
        assert isinstance(results[0], LookupError) and results[1:] == [None] * 12
        # read while the database is still open: nothing waits in an open transaction
        assert await query(schema, "SELECT status, count(*) AS n FROM jobs GROUP BY status") == [
            {"status": "RUNNING", "n": 12}
        ]
        assert await query(schema, "SELECT type, count(*) AS n FROM job_events GROUP BY type ORDER BY type") == [
            {"type": "queued", "n": 12},
            {"type": "running", "n": 12},
        ]


@needs_postgres
async def test_every_connection_of_the_pool_is_set_up_alike(schema):
    elsewhere = labelled(schema, options="-c timezone=Asia/Tokyo -c search_path=public")
    async with PostgresMetadataStore(elsewhere, schema=schema, pool_size=3) as db:
        async with db._connection() as first, db._connection() as second, db._connection() as third:
            for conn in (first, second, third):
                assert conn.autocommit is True
                assert await (await conn.execute("SHOW search_path")).fetchone() == {"search_path": schema}
                assert await (await conn.execute("SHOW timezone")).fetchone() == {"TimeZone": "UTC"}
            assert len({c.info.backend_pid for c in (first, second, third)}) == 3


@needs_postgres
async def test_a_terminated_connection_is_replaced_by_one_set_up_alike(schema):
    dsn = labelled(schema, options="-c timezone=Asia/Tokyo")
    async with PostgresMetadataStore(dsn, schema=schema, pool_size=1) as db:
        job = await db.create_job("p")
        (dead,) = await server_connections(schema)
        await query("public", "SELECT pg_terminate_backend(%s)", dead)
        await until(lambda: gone(schema, dead))

        row = await asyncio.wait_for(db.get_job(job), 10)  # not handed the dead one: no error, and the schema is found

        assert row is not None and row.created_at.utcoffset().total_seconds() == 0
        (new,) = await server_connections(schema)
        assert new != dead
        other = await db.create_job("p")
        assert len(await query(schema, "SELECT 1 FROM jobs WHERE job_id = %s", other)) == 1  # each statement commits


async def gone(schema: str, pid: int) -> bool:
    return pid not in await server_connections(schema)


@needs_postgres
@pytest.mark.parametrize("cancels", [1, 2], ids=["cancelled once", "cancelled twice"])
async def test_a_call_that_is_cancelled_writes_nothing_and_gives_the_pool_back_what_it_took(schema, cancels):
    dsn = labelled(schema)

    async def blocked() -> bool:
        rows = await query(
            "public", "SELECT 1 FROM pg_stat_activity WHERE application_name = %s AND wait_event_type = 'Lock'", schema
        )
        return bool(rows)

    async with PostgresMetadataStore(dsn, schema=schema, pool_size=1) as db:
        job = await db.create_job("p")
        async with own_connection(schema) as holder:
            async with holder.transaction():
                await holder.execute("SELECT 1 FROM jobs WHERE job_id = %s FOR UPDATE", (job,))
                call = asyncio.create_task(db.set_job_status(job, Status.RUNNING))
                await until(blocked)  # in its transaction, waiting for the row
                for _ in range(cancels):
                    call.cancel()
                    await asyncio.sleep(0)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(call, 10)
        # the one connection of the pool (or the one that replaced it) serves the next calls, outside any transaction
        row = await asyncio.wait_for(db.get_job(job), 10)
        assert row is not None and row.status is Status.INIT
        assert [e.type for e in await db.list_job_events(job)] == ["queued"]
        await asyncio.wait_for(db.set_job_status(job, Status.RUNNING), 10)
        assert await query(schema, "SELECT status FROM jobs") == [{"status": "RUNNING"}]
        assert len(await server_connections(schema)) == 1


@needs_postgres
async def test_a_call_that_is_cancelled_while_it_waits_for_a_connection_loses_none(schema):
    async with PostgresMetadataStore(URL, schema=schema, pool_size=1) as db:
        async with db._connection():
            call = asyncio.create_task(db.create_job("p", job_id="cancelled"))
            await asyncio.sleep(0.05)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert await asyncio.wait_for(db.get_job("cancelled"), 5) is None


@needs_postgres
async def test_a_full_pool_makes_a_call_wait_and_a_long_wait_is_a_warning(schema, monkeypatch, caplog):
    monkeypatch.setattr("featherweight.postgres.LONG_WAIT_S", 0.1)
    async with PostgresMetadataStore(URL, schema=schema, pool_size=1) as db:
        with caplog.at_level(logging.WARNING, logger="featherweight.postgres"):
            await db.create_job("p")
            assert "db_pool_wait" not in caplog.text  # a free connection is not a wait
            async with db._connection():
                call = asyncio.create_task(db.create_job("p", job_id="waited"))
                await asyncio.sleep(0.3)
                assert not call.done()
            assert await asyncio.wait_for(call, 5) == "waited"
        (warning,) = [r for r in caplog.records if r.message.startswith("db_pool_wait")]
        assert warning.levelno == logging.WARNING and f"schema={schema}" in warning.message
        assert "pool_size=1" in warning.message


@needs_postgres
async def test_a_call_that_gets_no_connection_fails_with_the_pools_error_and_warns(schema, monkeypatch, caplog):
    monkeypatch.setattr("featherweight.postgres.LONG_WAIT_S", 0.1)
    async with PostgresMetadataStore(URL, schema=schema, pool_size=1) as db:
        db._pool.timeout = 0.2  # 30 seconds is the pool's own default
        async with db._connection():
            with pytest.raises(PoolTimeout):
                await db.create_job("p")
        assert "db_pool_wait" in caplog.text
        await db.create_job("p")


@needs_postgres
async def test_the_pool_opens_no_more_server_connections_than_its_size_and_close_ends_them(schema):
    seen: list[int] = []
    async with PostgresMetadataStore(labelled(schema), schema=schema, pool_size=2) as db:

        async def watch() -> None:
            while True:
                seen.append(len(await server_connections(schema)))
                await asyncio.sleep(0.005)

        watcher = asyncio.create_task(watch())
        await asyncio.gather(*(db.create_job("p") for _ in range(100)))
        watcher.cancel()
        assert max(seen) <= 2 and len(await server_connections(schema)) == 2
    await until(lambda: none_left(schema))
    with pytest.raises(RuntimeError, match="not connected"):
        await db.get_job("x")
    async with db:  # connect() again opens a new pool
        assert await db.get_job("x") is None


async def none_left(schema: str) -> bool:
    return not await server_connections(schema)


@needs_postgres
@pytest.mark.parametrize(
    "argument, variable, size", [(None, None, 5), (None, "2", 2), (3, "2", 3)], ids=["default", "variable", "argument"]
)
async def test_the_size_of_the_pool(schema, monkeypatch, argument, variable, size):
    if variable is None:
        monkeypatch.delenv("FTW_PG_POOL_SIZE", raising=False)
    else:
        monkeypatch.setenv("FTW_PG_POOL_SIZE", variable)
    async with PostgresMetadataStore(URL, schema=schema, pool_size=argument) as db:
        assert db.pool_size == size and (db._pool.min_size, db._pool.max_size) == (1, size)


def test_a_pool_size_that_is_not_a_positive_count_is_refused(monkeypatch):
    with pytest.raises(ValueError, match="pool_size"):
        PostgresMetadataStore("postgresql://x", pool_size=0)
    monkeypatch.setenv("FTW_PG_POOL_SIZE", "many")
    with pytest.raises(ValueError, match="FTW_PG_POOL_SIZE"):
        PostgresMetadataStore("postgresql://x")


async def test_a_wrong_connection_string_raises_its_own_error():
    db = PostgresMetadataStore("host=127.0.0.1 port=1 user=nobody connect_timeout=2")
    with pytest.raises(psycopg.OperationalError, match="(?i)connection refused") as raised:
        await asyncio.wait_for(db.connect(), 10)
    assert not isinstance(raised.value, PoolTimeout)


@needs_postgres
async def test_a_database_that_does_not_exist_raises_its_own_error():
    db = PostgresMetadataStore(make_conninfo(URL, dbname="no_such_database"))
    with pytest.raises(psycopg.OperationalError, match="no_such_database") as raised:
        await asyncio.wait_for(db.connect(), 10)
    assert not isinstance(raised.value, PoolTimeout)


def test_there_is_no_one_connection_to_give():
    assert not hasattr(PostgresMetadataStore("postgresql://x"), "conn")


async def test_a_missing_psycopg_pool_says_which_extra_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg_pool", None)
    with pytest.raises(SetupError, match=r"psycopg_pool is not installed.*featherweight\[postgres\]"):
        await PostgresMetadataStore("postgresql://x").connect()


@needs_postgres
async def test_a_database_from_before_groups_keeps_its_runs_and_they_have_no_group(schema, monkeypatch):
    monkeypatch.setattr("featherweight.postgres.MIGRATIONS", MIGRATIONS[:8])  # the schema before groups
    async with PostgresMetadataStore(URL, schema=schema) as db:
        job_id = await db.create_job("p")
    await execute(
        schema,
        "INSERT INTO attempts (attempt_id, run_id, attempt, job_id, depth, agent_name, agent_version, agent_hash, "
        "system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at) "
        "VALUES ('old', 'r', 1, %s, 1, 'a', '1', %s, %s, %s, 'fake', 'm', 'low', '{}', %s, 'SUCCESS', now())",
        job_id,
        *(sha(x) for x in "apti"),
    )
    monkeypatch.undo()

    async with PostgresMetadataStore(URL, schema=schema) as db:
        old = await db.get_attempt("old")
        assert old is not None and (old.job_id, old.group_id) == (job_id, None)  # nothing is filled in
    indexes = {
        r["indexname"] for r in await query(schema, "SELECT indexname FROM pg_indexes WHERE schemaname = %s", schema)
    }
    assert {"idx_attempts_group", "idx_jobs_parent"} <= indexes
