"""The migrations, the schema, and the promise that no table holds data. Fake models only."""

import asyncio
import hashlib
import sqlite3

import pytest
from fakes import Echo, EchoInput, runner_with
from pydantic import ValidationError
from test_resume import model, run_steps
from test_streaming import Chat, say

from featherweight.db import AttemptFinish, AttemptRecord, AttemptRow, JobEvent, JobOwner, JobRow, MetadataStore
from featherweight.errors import SetupError
from featherweight.jobs import JobContext
from featherweight.migrations import MIGRATIONS, Migration
from featherweight.models import Status
from featherweight.sqlite import SqliteMetadataStore


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def columns(path, table: str) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


# the migrations


async def test_connect_makes_the_schema_and_records_the_baseline(tmp_path):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        async with db.conn.execute("SELECT version, name FROM schema_migrations") as cur:
            assert [tuple(r) for r in await cur.fetchall()] == [(m.version, m.name) for m in MIGRATIONS]
    assert {"jobs", "attempts", "results", "schema_migrations"} <= {
        row[0]
        for row in sqlite3.connect(tmp_path / "f.db").execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


async def test_a_second_connect_applies_nothing_and_keeps_the_rows(tmp_path):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        job = await db.create_job("p")
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        assert (await db.get_job(job)) is not None
        async with db.conn.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
            row = await cur.fetchone()
            assert row is not None and row[0] == len(MIGRATIONS)


async def test_a_new_migration_is_applied_once_in_order_and_the_old_rows_stay(tmp_path, monkeypatch):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        job = await db.create_job("p")
    last = MIGRATIONS[-1].version  # the migrations of the release come first, whatever their number
    later = [
        *MIGRATIONS,
        Migration(version=last + 2, name="third", sql={"sqlite": "CREATE TABLE third (x INTEGER);"}),
        Migration(version=last + 1, name="second", sql={"sqlite": "CREATE TABLE second (x INTEGER);"}),
    ]
    monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", later)
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        assert await db.get_job(job) is not None
        async with db.conn.execute("SELECT version, name FROM schema_migrations ORDER BY applied_at, version") as cur:
            assert [tuple(r) for r in await cur.fetchall()] == [
                *[(m.version, m.name) for m in MIGRATIONS],
                (last + 1, "second"),
                (last + 2, "third"),
            ]
    async with SqliteMetadataStore(tmp_path / "f.db") as db:  # and not again
        async with db.conn.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
            row = await cur.fetchone()
            assert row is not None and row[0] == len(MIGRATIONS) + 2


async def test_a_migration_that_fails_is_rolled_back_and_the_database_stays_usable(tmp_path, monkeypatch):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        job = await db.create_job("p")
    bad = Migration(
        version=MIGRATIONS[-1].version + 1,
        name="bad",
        sql={"sqlite": "CREATE TABLE half (x INTEGER); SELECT nope FROM nowhere;"},
    )
    monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", [*MIGRATIONS, bad])
    with pytest.raises(sqlite3.OperationalError):
        await SqliteMetadataStore(tmp_path / "f.db").connect()
    assert "half" not in {r[0] for r in sqlite3.connect(tmp_path / "f.db").execute("SELECT name FROM sqlite_master")}
    monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", MIGRATIONS)
    async with SqliteMetadataStore(tmp_path / "f.db") as db:  # the failed one left no trace
        assert await db.get_job(job) is not None


async def test_a_database_from_before_migrations_is_refused_and_left_alone(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, input TEXT, output TEXT);")
    conn.commit()
    conn.close()
    with pytest.raises(SetupError, match="before migrations.*Delete it"):
        await SqliteMetadataStore(path).connect()
    assert "schema_migrations" not in {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}


async def test_the_jobs_of_a_database_from_before_triggers_keep_their_rows_and_have_no_trigger(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", MIGRATIONS[:6])  # the schema before triggers
    async with SqliteMetadataStore(path) as db:
        old = [await db.create_job("p"), await db.create_job("p")]
    monkeypatch.undo()
    async with SqliteMetadataStore(path) as db:
        for job_id in old:
            row = await db.get_job(job_id)
            assert row is not None
            assert (row.trigger_source, row.trigger_id, row.scheduled_for, row.queued_at) == (None, None, None, None)
        async with db.conn.execute("SELECT name FROM schema_migrations WHERE version = 7") as cur:
            assert [r[0] for r in await cur.fetchall()] == ["triggers"]


@pytest.mark.parametrize("scheduled", [None, "2026-11-27T07:30:00.000000+00:00"], ids=["no scheduled_for", "scheduled"])
async def test_the_database_itself_refuses_a_second_job_for_a_trigger(tmp_path, scheduled):
    insert = (
        "INSERT INTO jobs (job_id, name, status, created_at, trigger_source, trigger_id, scheduled_for) "
        "VALUES (?, 'p', 'INIT', 'now', 'mail', 'm-1', ?)"
    )
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        await db.conn.execute(insert, ("first", scheduled))
        with pytest.raises(sqlite3.IntegrityError):
            await db.conn.execute(insert, ("second", scheduled))


async def test_connections_that_report_one_trigger_at_once_make_one_job(tmp_path):
    dbs = [SqliteMetadataStore(tmp_path / "f.db") for _ in range(8)]  # as processes: each has its own connection
    for db in dbs:
        await db.connect()
    try:
        for trial in range(10):
            made = await asyncio.gather(
                *(
                    db.create_or_find_job("p", trigger_source="mail", trigger_id=str(trial), input_hash=sha("i"))
                    for db in dbs
                )
            )
            assert [created for _, created in made].count(True) == 1
            assert len({row.job_id for row, _ in made}) == 1
            assert [e.type for e in await dbs[0].list_job_events(made[0][0].job_id)] == ["queued"]
    finally:
        for db in dbs:
            await db.close()


# older code reads newer rows


async def read_while_a_newer_version_adds_columns(db: MetadataStore, add_column) -> None:
    """What a running process does when a newer version adds a column to a table that it reads. `add_column(table)` does it
    from another connection."""
    job = await db.create_job("p", resumable=True)
    await db.create_attempt(start(job_id=job))
    await db.finish_attempt("r", AttemptFinish(status=Status.SUCCESS))

    async def trigger():
        return await db.create_or_find_job("p", trigger_source="mail", trigger_id="m-1", input_hash=sha("i"))

    await trigger()

    async def read():
        return (
            await db.get_job(job),
            await db.list_job_events(job),
            await db.poll_job_events([job]),
            await db.get_attempt("r"),
            await db.list_attempts(),
            await db.list_attempts(job_id=job),
            await db.find_reusable_attempt(job, sha("a"), sha("i"), None),
            await trigger(),
        )

    # often enough for psycopg to prepare the queries, as it does in a process that has run for a while
    before = [await read() for _ in range(8)][-1]
    for table in ("jobs", "job_events", "attempts"):
        await add_column(table)
    assert await read() == before
    other = await db.create_job("p")  # and writing goes on
    assert await db.start_job(other) is True
    row = await db.get_job(other)
    assert row is not None and row.status is Status.RUNNING


async def test_a_column_that_a_newer_version_adds_does_not_stop_reading(tmp_path):
    path = tmp_path / "f.db"

    async def add_column(table: str) -> None:
        conn = sqlite3.connect(path)
        conn.execute(f"ALTER TABLE {table} ADD COLUMN added_later TEXT DEFAULT 'new'")
        conn.commit()
        conn.close()

    async with SqliteMetadataStore(path) as db:
        await read_while_a_newer_version_adds_columns(db, add_column)
    for table in ("jobs", "job_events", "attempts"):
        assert "added_later" in columns(path, table)


@pytest.mark.parametrize("model", [JobRow, JobEvent, AttemptRow])
def test_a_model_that_reads_a_row_ignores_a_column_that_it_does_not_know(model):
    assert model.model_config["extra"] == "ignore" and model.model_config["frozen"]


def test_a_model_that_a_caller_writes_stays_strict():
    with pytest.raises(ValidationError):
        JobOwner.model_validate({"worker_id": "w", "executions": 1, "added_later": 1})
    for record in (AttemptRecord, AttemptFinish, JobOwner):
        assert record.model_config["extra"] == "forbid"


# the schema holds no data


EXPECTED_RUN_COLUMNS = {
    "seq", "attempt_id", "run_id", "attempt", "job_id", "parent_attempt_id", "depth", "agent_name",
    "agent_version", "agent_hash", "system_prompt_hash", "tools_hash", "provider", "model_name", "reported_model_name",
    "reasoning", "settings", "input_hash", "identity_hash", "output_hash", "reused_from_attempt_id", "job_execution", "thread_id", "group_id", "status", "error_type",
    "error_hash", "input_tokens", "output_tokens", "latency_ms", "created_at", "started_at", "completed_at",
}  # fmt: skip


async def test_the_tables_have_exactly_the_documented_columns_and_none_of_them_is_data(tmp_path):
    async with SqliteMetadataStore(tmp_path / "f.db"):
        pass
    runs = set(columns(tmp_path / "f.db", "attempts"))
    assert runs == EXPECTED_RUN_COLUMNS
    jobs = set(columns(tmp_path / "f.db", "jobs"))
    assert jobs == {
        "job_id", "name", "status", "resumable", "resumed_from", "parent_attempt_id", "job_version", "job_hash", "input_hash", "cancel_requested",
        "worker_id", "lease_expires_at", "executions", "error_type", "error_hash", "created_at", "started_at", "completed_at",
        "trigger_source", "trigger_id", "scheduled_for", "queued_at",
    }  # fmt: skip
    for table_columns in (runs, jobs):
        assert not {"input", "output", "tool_names", "error", "messages"} & table_columns


SECRETS = ("secret question", "secret answer", "secret failure", "secret tool")


async def dump(path) -> str:
    conn = sqlite3.connect(path)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return "\n".join(
            repr(row) for table in tables if table != "results" for row in conn.execute(f"SELECT * FROM {table}")
        )
    finally:
        conn.close()


async def test_no_table_but_the_result_store_holds_an_input_an_output_or_an_error_text(tmp_path):
    import json

    from fakes import Reactive, structured_reply

    def answer(user_text, call_number):
        text = json.loads(user_text)["text"]
        if text == "secret failure":
            return RuntimeError("secret failure: the model said secret answer")
        return structured_reply("EchoOutput", {"echoed": "secret answer"})

    path = tmp_path / "f.db"
    async with SqliteMetadataStore(path) as db:
        runner = runner_with(db, Reactive(respond=answer, delay_s=0), max_attempts=1)
        job = await db.create_job("p", resumable=True)
        await JobContext(runner=runner, job_id=job).run(Echo, EchoInput(text="secret question"))  # success
        failed = await JobContext(runner=runner, job_id=job).run(Echo, EchoInput(text="secret failure"))  # failure
        assert "secret failure" in (failed.error or "")  # the caller still gets the text
        retry = await db.create_job("p", resume_from=job)
        reused = await JobContext(runner=runner, job_id=retry).run(Echo, EchoInput(text="secret question"))  # reused
        assert reused.reused
        streaming = runner_with(db, __import__("fakes").Streams(turns=[["secret answer"]]))
        async for _ in JobContext(runner=streaming, job_id=job).stream(Chat, say("secret question")):
            pass
        await db.set_job_status(job, Status.FAILED, error_type="RuntimeError", error_hash=sha("secret failure"))

    text = await dump(path)
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} is in the run log"
    assert "RuntimeError" in text  # the type of the error is


# the typed records


def start(**changes) -> AttemptRecord:
    fields = {
        "attempt_id": "r", "run_id": "i", "attempt": 1, "agent_name": "a", "agent_version": "1",
        "agent_hash": sha("a"), "system_prompt_hash": sha("p"), "tools_hash": sha("t"), "provider": "fake",
        "model_name": "m", "reasoning": "low", "settings": {}, "input_hash": sha("i"),
    }  # fmt: skip
    return AttemptRecord(**{**fields, **changes})


@pytest.mark.parametrize(
    "change",
    [
        {"agent_hash": "not a hash"},
        {"tools_hash": sha("t").upper()},
        {"input_hash": "abc"},
        {"attempt": 0},
        {"depth": 0},
        {"unknown_field": 1},
    ],
)
def test_a_run_start_with_a_malformed_field_is_refused(change):
    with pytest.raises(ValidationError):
        start(**change)


def test_a_run_start_is_frozen():
    with pytest.raises(ValidationError):
        start().attempt = 2


@pytest.mark.parametrize(
    "end",
    [
        {"status": Status.RUNNING},
        {"status": Status.INIT},
        {"status": Status.FAILED, "error_type": "ValueError"},  # a type without its hash
        {"status": Status.FAILED, "error_hash": sha("x")},
        {"status": Status.SUCCESS, "input_tokens": -1},
        {"status": Status.SUCCESS, "latency_ms": -0.5},
        {"status": Status.SUCCESS, "output_hash": "nope"},
        {"status": Status.SUCCESS, "output": {"text": "data"}},  # no output in a record
    ],
)
def test_a_run_end_with_a_malformed_field_is_refused(end):
    with pytest.raises(ValidationError):
        AttemptFinish(**end)


async def test_the_database_itself_refuses_what_the_schema_forbids(tmp_path):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        with pytest.raises(sqlite3.IntegrityError):
            await db.conn.execute(
                "INSERT INTO jobs (job_id, name, status, created_at) VALUES ('j', 'p', 'BOGUS', 'now')"
            )
        await db.create_attempt(start())
        with pytest.raises(sqlite3.IntegrityError):
            await db.conn.execute("UPDATE attempts SET input_tokens = -1")


def test_a_database_that_misses_a_method_cannot_be_built():
    class Half(MetadataStore):
        async def connect(self) -> None: ...

    with pytest.raises(TypeError, match="abstract"):
        Half()  # ty: ignore[abstract-class-instantiation]


async def test_a_failed_connect_closes_the_connection(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE attempts (x TEXT);")
    conn.close()
    db = SqliteMetadataStore(path)
    with pytest.raises(SetupError):
        await db.connect()
    with pytest.raises(RuntimeError, match="not connected"):
        db.conn  # noqa: B018


async def test_a_resumed_job_is_still_traced_without_data(tmp_path):
    async with SqliteMetadataStore(tmp_path / "f.db") as db:
        first = await run_steps(db, "a")
        second = await run_steps(db, "a", model(), resume_from=first.job_id)
        rows = await db.list_attempts(job_id=second.job_id)
        assert [bool(r.reused_from_attempt_id) for r in rows] == [True]
        assert rows[0].output_hash == (await db.list_attempts(job_id=first.job_id))[0].output_hash


async def test_a_database_from_before_the_attempts_rename_keeps_its_rows_under_the_new_names(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr(
        "featherweight.sqlite.MIGRATIONS", MIGRATIONS[:3]
    )  # a database made by the release before the rename
    async with SqliteMetadataStore(path):
        pass
    monkeypatch.undo()
    digest = hashlib.sha256(b"x").hexdigest()
    conn = sqlite3.connect(path)
    conn.execute(
        """INSERT INTO agent_runs (agent_run_id, invocation_id, attempt, depth, agent_name, agent_version, agent_hash,
               system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at)
           VALUES ('old-attempt', 'old-run', 2, 1, 'echo', '1', ?, ?, ?, 'fake', 'fake-model', 'low', '{}', ?, 'SUCCESS', '2026-11-20T00:00:00')""",
        (digest, digest, digest, digest),
    )
    columns = "(agent_run_id, invocation_id, attempt, depth, agent_name, agent_version, agent_hash, system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at"
    rest = "'echo', '1', ?, ?, ?, 'fake', 'fake-model', 'low', '{}', ?, 'SUCCESS', '2026-11-20T00:00:00'"
    conn.execute(  # a launched agent: its attempt has a parent
        f"INSERT INTO agent_runs {columns}, parent_agent_run_id) VALUES ('old-child', 'old-run-2', 1, 2, {rest}, 'old-attempt')",
        (digest, digest, digest, digest),
    )
    conn.execute(  # a step that a resume answered: its attempt names the one it reused
        f"INSERT INTO agent_runs {columns}, reused_from_agent_run_id) VALUES ('old-reused', 'old-run-3', 1, 1, {rest}, 'old-attempt')",
        (digest, digest, digest, digest),
    )
    conn.execute(
        "INSERT INTO jobs (job_id, name, status, created_at, parent_agent_run_id) VALUES ('old-job', 'bg', 'INIT', '2026-11-20T00:00:00', 'old-attempt')"
    )
    conn.commit()
    conn.close()

    async with SqliteMetadataStore(path) as db:
        row = await db.get_attempt("old-attempt")
        assert (
            row is not None and row.run_id == "old-run" and row.attempt == 2
        )  # what was an invocation id is the run id
        child, reused = await db.get_attempt("old-child"), await db.get_attempt("old-reused")
        assert child is not None and child.parent_attempt_id == "old-attempt" and child.depth == 2
        assert reused is not None and reused.reused_from_attempt_id == "old-attempt"
        job = await db.get_job("old-job")
        assert job is not None and job.parent_attempt_id == "old-attempt"  # a job that an attempt started
        async with db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
            tables = {r[0] for r in await cur.fetchall()}
        assert "attempts" in tables and "agent_runs" not in tables
        async with db.conn.execute("SELECT version, name FROM schema_migrations ORDER BY version") as cur:
            assert (4, "attempts") in [tuple(r) for r in await cur.fetchall()]


# processes that connect at once


@pytest.mark.parametrize("from_version", [0, 3], ids=["a new file", "a file at version 3"])
async def test_connections_that_open_one_file_at_once_all_succeed_and_it_ends_at_the_last_version(
    tmp_path, monkeypatch, from_version
):
    for trial in range(6):  # a race: some trials may get lucky
        path = tmp_path / f"race-{trial}.db"
        if from_version:
            monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", MIGRATIONS[:from_version])
            async with SqliteMetadataStore(path):
                pass
            monkeypatch.undo()

        dbs = [SqliteMetadataStore(path) for _ in range(8)]  # each has its own thread and its own connection
        results = await asyncio.gather(*(db.connect() for db in dbs), return_exceptions=True)
        failed = [r for r in results if isinstance(r, BaseException)]
        for db in dbs:
            await db.close()

        assert not failed, f"trial {trial}: {failed[0]!r}"
        conn = sqlite3.connect(path)
        assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == [
            m.version for m in MIGRATIONS
        ]
        conn.close()


def test_a_migration_is_split_into_its_statements():
    from featherweight.sqlite import statements

    assert statements("CREATE TABLE a (x INTEGER); CREATE TABLE b (y TEXT DEFAULT ';');\n-- the end\n") == [
        "CREATE TABLE a (x INTEGER);",
        "CREATE TABLE b (y TEXT DEFAULT ';');",
    ]
    assert statements("SELECT 1") == ["SELECT 1"]
    trigger = "CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE a SET x = 1; END;"
    assert statements(trigger + " SELECT 2;") == [trigger, "SELECT 2;"]


async def test_a_database_from_before_groups_keeps_its_runs_and_they_have_no_group(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr("featherweight.sqlite.MIGRATIONS", MIGRATIONS[:8])  # the schema before groups
    async with SqliteMetadataStore(path) as db:
        job_id = await db.create_job("p")
        await db.conn.execute(
            "INSERT INTO attempts (attempt_id, run_id, attempt, job_id, depth, agent_name, agent_version, agent_hash, "
            "system_prompt_hash, tools_hash, provider, model_name, reasoning, settings, input_hash, status, created_at) "
            "VALUES ('old', 'r', 1, ?, 1, 'a', '1', ?, ?, ?, 'fake', 'm', 'low', '{}', ?, 'SUCCESS', ?)",
            (job_id, *(sha(x) for x in "apti"), "2026-01-01T00:00:00.000000+00:00"),
        )
        await db.conn.commit()
    monkeypatch.undo()

    async with SqliteMetadataStore(path) as db:
        old = await db.get_attempt("old")
        assert old is not None and (old.job_id, old.group_id) == (job_id, None)  # nothing is filled in
        async with db.conn.execute("SELECT name FROM schema_migrations WHERE version = 9") as cursor:
            assert [r[0] for r in await cursor.fetchall()] == ["groups"]
        async with db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'") as cursor:
            indexes = {r[0] for r in await cursor.fetchall()}
        assert {"idx_attempts_group", "idx_jobs_parent"} <= indexes
