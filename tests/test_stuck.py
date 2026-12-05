"""Stuck jobs (docs/specs/submitted-jobs.md#stuck-jobs): `client.list_stuck` and `client.fail_stuck`, the two `MetadataStore` methods
under them on sqlite and Postgres, and the index that the search uses. `testing.check_metadata_store` checks the rules of the two methods
(each reason and its age, the order, what changed after a listing, a takeover at the same time as a fail). No model is called."""

import asyncio
import contextlib
import os
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fakes import Reactive, runner_with
from psycopg.sql import SQL, Identifier
from pydantic import BaseModel, ValidationError

import featherweight
from featherweight import AgentRunner, JobAlreadyExists, JobClient, StuckJob, StuckReason, Trigger, run_job
from featherweight.db import AttemptRecord, JobLost, JobOwner, JobRow, MetadataStore
from featherweight.fingerprint import input_hash, text_hash
from featherweight.jobs import Job, JobContext
from featherweight.migrations import MIGRATIONS
from featherweight.models import Status
from featherweight.postgres import _LIST_STUCK as POSTGRES_LIST_STUCK
from featherweight.postgres import PostgresMetadataStore
from featherweight.queue import JobMessage
from featherweight.sqlite import _LIST_STUCK as SQLITE_LIST_STUCK
from featherweight.sqlite import SqliteMetadataStore
from featherweight.testing import MemoryQueue, MemoryResultStore
from featherweight.worker import JobWorker

URL = os.environ.get("FTW_TEST_POSTGRES_URL")
SHORT = 0.05  # seconds: a lease that is about to end
AGE = timedelta(seconds=SHORT)


class In(BaseModel):
    text: str


class Out(BaseModel):
    shouted: str


RAN: list[str] = []  # the inputs that jobs ran with


class Shout(Job):
    name = "shout"
    version = "1"
    input_model = In
    output_model = Out

    async def run(self, ctx: JobContext, input: In) -> Out:
        RAN.append(input.text)
        return Out(shouted=input.text.upper())


class Wait(Job):
    """Waits until the test lets it go."""

    name = "wait"
    version = "1"
    input_model = In
    output_model = Out
    reached: asyncio.Event
    go: asyncio.Event

    async def run(self, ctx: JobContext, input: In) -> Out:
        Wait.reached.set()
        await Wait.go.wait()
        return Out(shouted="done")


MAIL = Trigger(source="mail:a", id="m-1")


@pytest.fixture(autouse=True)
def fresh():
    RAN.clear()
    Wait.reached, Wait.go = asyncio.Event(), asyncio.Event()


def runner(db: MetadataStore) -> AgentRunner:
    """A runner for jobs that run no agent: its model is never called."""
    return runner_with(db, Reactive(respond=lambda text, n: AssertionError("no model is called")))


class Queue(MemoryQueue):
    """A `MemoryQueue` that can refuse a send, and says what was acknowledged."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse = False
        self.acked: list[str] = []

    async def enqueue(self, message: JobMessage) -> None:
        if self.refuse:
            raise ConnectionError("the queue is away")
        await super().enqueue(message)

    async def ack(self, delivery) -> None:
        await super().ack(delivery)
        self.acked.append(delivery.message.job_id)


@contextlib.asynccontextmanager
async def postgres_schema() -> AsyncGenerator[str]:
    if not URL:
        pytest.skip("needs FTW_TEST_POSTGRES_URL (docker compose up -d postgres)")
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    try:
        yield schema
    finally:
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


@pytest.fixture(params=["sqlite", "postgres"])
async def either(request, db):
    """Each of our databases. The Postgres one needs FTW_TEST_POSTGRES_URL, which the compose service gives."""
    if request.param == "sqlite":
        yield db
        return
    async with postgres_schema() as schema, PostgresMetadataStore(URL, schema=schema) as postgres:
        yield postgres


async def row_of(db: MetadataStore, job_id: str) -> JobRow:
    row = await db.get_job(job_id)
    assert row is not None
    return row


async def events_of(db: MetadataStore, job_id: str) -> list[str]:
    return [e.type for e in await db.list_job_events(job_id)]


async def stuck(client: JobClient, older_than: timedelta = AGE) -> dict[str, StuckJob]:
    return {job.job_id: job for job in await client.list_stuck(older_than=older_than)}


async def lose(db: MetadataStore, job_id: str) -> None:
    """A worker takes the job, and is not heard from again: its lease ends."""
    assert await db.start_job(job_id, worker_id="w1", lease=SHORT)


async def attempt_of(db: MetadataStore, job_id: str) -> str:
    """An attempt of a job that its worker never finished."""
    digest = text_hash("x")
    attempt_id = await db.create_attempt(
        AttemptRecord(
            attempt_id=uuid.uuid4().hex,
            run_id=uuid.uuid4().hex,
            attempt=1,
            job_id=job_id,
            agent_name="echo",
            agent_version="1",
            agent_hash=digest,
            system_prompt_hash=digest,
            tools_hash=digest,
            provider="fake",
            model_name="fake",
            reasoning="low",
            settings={},
            input_hash=digest,
        )
    )
    await db.start_attempt(attempt_id)
    return attempt_id


@contextlib.asynccontextmanager
async def worker_on(db: MetadataStore, queue: Queue) -> AsyncGenerator[JobWorker]:
    worker = JobWorker(db, queue, runner(db), [Shout], results=MemoryResultStore())
    task = asyncio.create_task(worker.run())
    try:
        yield worker
    finally:
        await worker.stop(grace=1)
        await asyncio.wait_for(task, timeout=5)


async def acknowledged(queue: Queue, job_id: str) -> None:
    async with asyncio.timeout(5):
        while job_id not in queue.acked:
            await asyncio.sleep(0.02)


# listing


async def test_each_reason_is_listed_with_its_trigger_and_what_can_be_done(either):
    db, queue = either, Queue()
    client = JobClient(db, queue, MemoryResultStore())
    scheduled = Trigger(source="schedule:report", id="daily", scheduled_for=datetime(2026, 11, 27, 9, tzinfo=UTC))
    queue.refuse = True
    for trigger in (MAIL, scheduled):
        with pytest.raises(ConnectionError):
            await client.trigger(Shout, In(text="a"), trigger=trigger, resumable=True)
    queue.refuse = False
    unsent = await db.create_job("shout")  # created, and never submitted or started: nothing sets it apart
    plain = await client.submit(Shout, In(text="a"))
    await lose(db, plain)
    resumable = await client.submit(Shout, In(text="a"), resumable=True)
    await lose(db, resumable)
    triggered = await client.trigger(Shout, In(text="a"), trigger=Trigger(source="mail:a", id="m-2"), resumable=True)
    await lose(db, triggered)
    await asyncio.sleep(SHORT * 4)

    found = await stuck(client)

    def of(job: StuckJob) -> tuple[StuckReason, Trigger | None, bool, bool]:
        return job.reason, job.trigger, job.can_trigger_again, job.can_resume

    never, lost = StuckReason.NOT_CONFIRMED_QUEUED, StuckReason.WORKER_LOST
    by_trigger = {job.trigger.id: of(job) for job in found.values() if job.trigger and job.reason is never}
    # resumable, but it never ran: calling `trigger` again queues it, and there is nothing to resume
    assert by_trigger == {"m-1": (never, MAIL, True, False), "daily": (never, scheduled, True, False)}
    assert of(found[unsent]) == (never, None, False, False)
    assert of(found[plain]) == (lost, None, False, False)
    assert of(found[resumable]) == (lost, None, False, True)
    assert of(found[triggered]) == (lost, Trigger(source="mail:a", id="m-2"), False, True)
    assert len(found) == 6 and {job.name for job in found.values()} == {"shout"}
    now = datetime.now(UTC)
    assert all(now - timedelta(seconds=5) < job.stuck_before < now for job in found.values())
    assert await stuck(client, timedelta(minutes=10)) == {}, "none of them is that old"
    with pytest.raises(ValidationError):
        found[unsent].reason = lost  # frozen


async def test_a_waiting_job_a_job_in_your_process_and_one_put_back_are_not_listed(either):
    db, queue = either, Queue()
    client = JobClient(db, queue)
    waiting = await client.submit(Shout, In(text="a"))
    put_back = await client.submit(Shout, In(text="a"))
    await lose(db, put_back)
    await db.set_job_status(put_back, Status.INIT)
    here = await db.create_job("wait", input_hash=input_hash(In(text="a")))
    running = asyncio.create_task(run_job(runner(db), Wait, In(text="a"), job_id=here))
    await asyncio.wait_for(Wait.reached.wait(), timeout=5)
    await asyncio.sleep(SHORT * 4)

    assert await stuck(client) == {}
    assert (await row_of(db, here)).status is Status.RUNNING and (await row_of(db, waiting)).status is Status.INIT
    Wait.go.set()
    assert (await running).status is Status.SUCCESS


async def test_the_oldest_are_listed_first_and_no_more_than_the_limit(either):
    client = JobClient(either, Queue())
    first = await either.create_job("p")
    ids = [await either.create_job("p") for _ in range(101)]
    await asyncio.sleep(SHORT * 4)

    assert [job.job_id for job in await client.list_stuck(older_than=AGE, limit=1)] == [first]
    assert len(await client.list_stuck(older_than=AGE)) == 100, "the default limit"
    assert len(await client.list_stuck(older_than=AGE, limit=500)) == len(ids) + 1
    assert await client.list_stuck(older_than=AGE, limit=0) == []


async def test_a_lost_job_is_as_old_as_the_end_of_its_lease(either):
    client = JobClient(either, Queue())
    early = await either.create_job("p")
    await asyncio.sleep(SHORT * 2)
    late = await either.create_job("p")
    await lose(either, late)  # its lease ends after `early` was created, and before `last` is
    await asyncio.sleep(SHORT * 3)
    last = await either.create_job("p")
    await asyncio.sleep(SHORT * 2)

    listed = await client.list_stuck(older_than=timedelta(seconds=SHORT))
    assert [job.job_id for job in listed] == [early, late, last]


async def test_the_limit_of_age_is_required_and_more_than_zero(db):
    client = JobClient(db, Queue())
    with pytest.raises(TypeError):
        await client.list_stuck()  # ty: ignore[missing-argument]
    for bad in (timedelta(0), timedelta(seconds=-1)):
        with pytest.raises(ValueError, match="older_than must be more than zero"):
            await client.list_stuck(older_than=bad)
    with pytest.raises(ValueError, match="limit must not be negative"):
        await client.list_stuck(older_than=AGE, limit=-1)


def test_the_names_are_on_the_package():
    assert {"StuckJob", "StuckReason"} <= set(featherweight.__all__)
    assert [r.value for r in StuckReason] == ["WORKER_LOST", "NOT_CONFIRMED_QUEUED"]


# failing


async def test_a_failed_lost_job_ends_as_stuck_and_its_message_is_not_run(either):
    db, queue, results = either, Queue(), MemoryResultStore()
    client = JobClient(db, queue, results)
    job_id = await client.submit(Shout, In(text="a"), resumable=True)
    await lose(db, job_id)
    attempt_id = await attempt_of(db, job_id)
    await asyncio.sleep(SHORT * 4)
    queued_at = (await row_of(db, job_id)).queued_at
    [job] = await client.list_stuck(older_than=AGE)

    assert await client.fail_stuck([job]) == [job_id]

    row = await row_of(db, job_id)
    assert (row.status, row.error_type, row.error_hash) == (Status.FAILED, "Stuck", text_hash("Stuck"))
    assert row.queued_at == queued_at and row.lease_expires_at is None
    assert await events_of(db, job_id) == ["queued", "running", "failed"]
    attempt = await db.get_attempt(attempt_id)
    assert attempt is not None and attempt.status is Status.CANCELLED
    with pytest.raises(JobLost):  # the worker that only stalled
        await db.set_job_status(job_id, Status.SUCCESS, owner=JobOwner(worker_id="w1", executions=1))
    assert await client.fail_stuck([job]) == [] and await client.list_stuck(older_than=AGE) == []

    async with worker_on(db, queue):  # the message arrives now
        await acknowledged(queue, job_id)
    assert RAN == [] and (await row_of(db, job_id)).status is Status.FAILED

    assert job.can_resume
    again = await client.submit(Shout, In(text="a"), resume_from=job_id)
    assert (await row_of(db, again)).resumed_from == job_id


async def test_a_failed_trigger_job_ends_its_trigger(either):
    db, queue = either, Queue()
    client = JobClient(db, queue)
    queue.refuse = True
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    queue.refuse = False
    await asyncio.sleep(SHORT * 4)
    [job] = await client.list_stuck(older_than=AGE)
    assert job.can_trigger_again

    assert await client.fail_stuck([job]) == [job.job_id]

    row = await row_of(db, job.job_id)
    assert (row.status, row.error_type) == (Status.FAILED, "Stuck") and row.queued_at is not None
    assert await events_of(db, job.job_id) == ["queued", "failed"]
    with pytest.raises(JobAlreadyExists) as raised:
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert raised.value.job_id == job.job_id


async def test_calling_trigger_again_queues_a_listed_job_which_is_then_not_failed(either):
    db, queue = either, Queue()
    client = JobClient(db, queue)
    queue.refuse = True
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    queue.refuse = False
    await asyncio.sleep(SHORT * 4)
    [job] = await client.list_stuck(older_than=AGE)
    assert job.trigger is not None

    assert await client.trigger(Shout, In(text="a"), trigger=job.trigger) == job.job_id

    assert await client.fail_stuck([job]) == []
    async with worker_on(db, queue):
        await acknowledged(queue, job.job_id)
    assert RAN == ["a"] and (await row_of(db, job.job_id)).status is Status.SUCCESS
    assert await client.fail_stuck([job]) == [], "nor once it finished"


async def test_failing_a_job_that_was_sent_and_not_confirmed_drops_its_message(db, monkeypatch):
    """A known limit: `submit` sends, and then cannot write `queued_at`."""

    async def away(*args: Any) -> bool:
        raise ConnectionError("the database is away")

    queue = Queue()
    client = JobClient(db, queue)
    monkeypatch.setattr(db, "mark_job_queued", away)
    job_id = await client.submit(Shout, In(text="a"))
    await asyncio.sleep(SHORT * 4)
    [job] = await client.list_stuck(older_than=AGE)

    assert job.reason is StuckReason.NOT_CONFIRMED_QUEUED and await client.fail_stuck([job]) == [job_id]
    async with worker_on(db, queue):
        await acknowledged(queue, job_id)
    assert RAN == []


async def test_only_the_jobs_that_are_still_stuck_are_failed_and_their_ids_returned(db):
    client = JobClient(db, Queue())
    ids = [await db.create_job("p", input_hash=text_hash("in")) for _ in range(3)]
    await asyncio.sleep(SHORT * 4)
    jobs = await client.list_stuck(older_than=AGE)
    assert await db.mark_job_queued(ids[1], text_hash("in"))
    unknown = jobs[0].model_copy(update={"job_id": "no-such-job"})

    assert await client.fail_stuck([jobs[0], unknown, jobs[1], jobs[2], jobs[0]]) == [ids[0], ids[2]]
    assert (await row_of(db, ids[1])).status is Status.INIT
    assert await client.fail_stuck([]) == []


async def test_a_job_built_by_hand_cannot_fail_one_whose_worker_is_alive(either):
    client = JobClient(either, Queue())
    job_id = await either.create_job("p")
    assert await either.start_job(job_id, worker_id="w1", lease=30)
    by_hand = StuckJob(
        job_id=job_id,
        name="p",
        reason=StuckReason.WORKER_LOST,
        trigger=None,
        can_trigger_again=False,
        can_resume=False,
        stuck_before=datetime.now(UTC) + timedelta(days=1),
    )
    assert await client.fail_stuck([by_hand]) == []
    assert (await row_of(either, job_id)).status is Status.RUNNING
    with pytest.raises(ValidationError):
        StuckJob(**{**by_hand.model_dump(), "stuck_before": datetime(2026, 11, 27, 9)})  # no time zone


# the check and the write are one step: another transaction changes the job while the fail waits for it

Change = Callable[[str, str], contextlib.AbstractAsyncContextManager[None]]

TAKEN_OVER = "worker_id = 'w2', executions = executions + 1, lease_expires_at = '2099-01-01T00:00:00+00:00'"
QUEUED = "queued_at = '2026-11-27T09:00:00+00:00'"


@pytest.fixture(params=["sqlite", "postgres"])
async def contended(request, tmp_path) -> AsyncGenerator[tuple[MetadataStore, Change]]:
    """A database, and a second connection that changes a job and holds its transaction open until the `async with` ends."""
    if request.param == "sqlite":
        path = tmp_path / "shared.db"
        async with SqliteMetadataStore(path) as db, SqliteMetadataStore(path) as other:

            @contextlib.asynccontextmanager
            async def sqlite_change(job_id: str, assignments: str) -> AsyncGenerator[None]:
                async with other.transaction() as conn:
                    await conn.execute(f"UPDATE jobs SET {assignments} WHERE job_id = ?", (job_id,))
                    yield

            yield db, sqlite_change
        return
    async with postgres_schema() as schema, PostgresMetadataStore(URL, schema=schema) as db:

        @contextlib.asynccontextmanager
        async def postgres_change(job_id: str, assignments: str) -> AsyncGenerator[None]:
            async with await psycopg.AsyncConnection.connect(URL) as conn:  # commits when it closes
                await conn.execute(SQL("SET search_path TO {}").format(Identifier(schema)))
                await conn.execute(f"UPDATE jobs SET {assignments} WHERE job_id = %s", (job_id,))
                yield

        yield db, postgres_change


@pytest.mark.parametrize(
    ("reason", "assignments"),
    [(StuckReason.WORKER_LOST, TAKEN_OVER), (StuckReason.NOT_CONFIRMED_QUEUED, QUEUED)],
    ids=["taken over", "queued"],
)
async def test_a_job_that_changes_while_it_is_failed_is_left_alone(contended, reason, assignments):
    db, change = contended
    client = JobClient(db, Queue())
    job_id = await db.create_job("p")
    if reason is StuckReason.WORKER_LOST:
        await lose(db, job_id)
    await asyncio.sleep(SHORT * 4)
    [job] = await client.list_stuck(older_than=AGE)
    assert job.reason is reason
    before = await events_of(db, job_id)

    async with change(job_id, assignments):  # not committed yet: a read still sees the job as it was listed
        failing = asyncio.create_task(client.fail_stuck([job]))
        await asyncio.sleep(0.3)
        assert not failing.done(), "the fail waits for the other transaction"

    assert await asyncio.wait_for(failing, timeout=10) == []
    assert (await row_of(db, job_id)).status is not Status.FAILED and await events_of(db, job_id) == before


# the index


async def test_the_search_uses_the_index_of_the_unfinished_jobs_on_sqlite(db):
    async with db.conn.execute(f"EXPLAIN QUERY PLAN {SQLITE_LIST_STUCK}", ("a", "a", 1)) as cur:
        plan = " ".join(row["detail"] for row in await cur.fetchall())
    assert "idx_jobs_unfinished" in plan


async def test_the_search_uses_the_index_of_the_unfinished_jobs_on_postgres():
    async with postgres_schema() as schema:
        async with PostgresMetadataStore(URL, schema=schema):
            pass
        async with await psycopg.AsyncConnection.connect(URL) as conn:
            await conn.execute(SQL("SET search_path TO {}").format(Identifier(schema)))
            await conn.execute("SET enable_seqscan = off")  # an empty table is read whole otherwise
            cur = await conn.execute(f"EXPLAIN {POSTGRES_LIST_STUCK}", (AGE, 1))
            plan = " ".join(row[0] for row in await cur.fetchall())
    assert "idx_jobs_unfinished" in plan


@pytest.mark.parametrize("database", ["sqlite", "postgres"])
async def test_the_jobs_from_before_the_index_are_found(database, tmp_path, monkeypatch):
    before = MIGRATIONS[:7]  # the schema before the index
    async with postgres_schema() if database == "postgres" else contextlib.nullcontext("") as schema:

        def connect() -> MetadataStore:
            if database == "postgres":
                return PostgresMetadataStore(URL, schema=schema)
            return SqliteMetadataStore(tmp_path / "old.db")

        monkeypatch.setattr(f"featherweight.{database}.MIGRATIONS", before)
        async with connect() as db:
            job_id = await db.create_job("p")
        monkeypatch.undo()
        await asyncio.sleep(SHORT * 2)
        async with connect() as db:
            [job] = await JobClient(db, Queue(), None).list_stuck(older_than=AGE)
    assert job.job_id == job_id and MIGRATIONS[7].name == "unfinished_jobs"
