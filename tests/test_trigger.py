"""`client.trigger` (docs/specs/submitted-jobs.md#triggers): one job for one trigger, and a call that is made again finishes what an
earlier one left. The retry table, a send that is refused, a process that dies, calls made together, a changed input and definition,
and `submit` setting `queued_at`. Jobs run on a `JobWorker` where it matters that they run once. No model is called."""

import asyncio
import logging
import os
import pickle
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import psycopg
import pytest
from fakes import Reactive, runner_with, settings
from psycopg.sql import SQL, Identifier
from pydantic import BaseModel, ValidationError

import featherweight
from featherweight import JobAlreadyExists, JobClient, Trigger
from featherweight.db import JobOwner, JobRow, MetadataStore
from featherweight.fingerprint import input_hash
from featherweight.jobs import Job, JobContext
from featherweight.models import Status
from featherweight.postgres import PostgresMetadataStore
from featherweight.queue import Delivery, JobMessage
from featherweight.testing import MemoryQueue, MemoryResultStore, RecordingObserver
from featherweight.worker import JobWorker

URL = os.environ.get("FTW_TEST_POSTGRES_URL")


class In(BaseModel):
    text: str


class Out(BaseModel):
    shouted: str


class Teacher(BaseModel):
    user_id: str


RAN: list[str] = []  # the inputs that jobs ran with


class Shout(Job):
    name = "shout"
    version = "1"
    input_model = In
    output_model = Out

    async def run(self, ctx: JobContext, input: In) -> Out:
        RAN.append(input.text)
        return Out(shouted=input.text.upper())


class LoudIn(BaseModel):
    text: str
    times: int = 2


class ShoutAgain(Job):
    """The next version of `Shout`: the same name, another version and input model."""

    name = "shout"
    version = "2"
    input_model = LoudIn
    output_model = Out

    async def run(self, ctx: JobContext, input: LoudIn) -> Out:
        RAN.append(input.text * input.times)
        return Out(shouted="ok")


class Other(Shout):
    name = "other"


MAIL = Trigger(source="mail:a", id="m-1")


@pytest.fixture(autouse=True)
def fresh():
    RAN.clear()


class Queue(MemoryQueue):
    """A `MemoryQueue` that keeps what was put on it, can refuse a send, and can do something in the middle of one."""

    def __init__(self) -> None:
        # A short lease: a duplicate that arrives while the job runs is left alone, and comes back to be acknowledged
        super().__init__(lease=0.2)
        self.sent: list[JobMessage] = []
        self.acked: list[str] = []
        self.refuse: BaseException | None = None
        self.during: Any = None  # `async def during(message)`, awaited before the message is on the queue

    async def enqueue(self, message: JobMessage) -> None:
        if self.during is not None:
            await self.during(message)
        if self.refuse is not None:
            raise self.refuse
        self.sent.append(message)
        await super().enqueue(message)

    async def ack(self, delivery: Delivery) -> None:
        await super().ack(delivery)
        self.acked.append(delivery.message.input["text"])


@pytest.fixture
def queue() -> Queue:
    return Queue()


@pytest.fixture(params=["sqlite", "postgres"])
async def either(request, db):
    """Each of our databases. The Postgres one needs FTW_TEST_POSTGRES_URL, which the compose service gives."""
    if request.param == "sqlite":
        yield db
        return
    if not URL:
        pytest.skip("needs FTW_TEST_POSTGRES_URL (docker compose up -d postgres)")
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    try:
        async with PostgresMetadataStore(URL, schema=schema) as postgres:
            yield postgres
    finally:
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


async def row_of(db: MetadataStore, job_id: str) -> JobRow:
    row = await db.get_job(job_id)
    assert row is not None
    return row


async def events(db: MetadataStore, job_id: str) -> list[str]:
    return [e.type for e in await db.list_job_events(job_id)]


async def jobs(db) -> int:
    async with db.conn.execute("SELECT count(*) FROM jobs") as cur:
        [count] = await cur.fetchone()
    return count


async def work(db: MetadataStore, queue: Queue, count: int, job: type[Job] = Shout, identity_type: Any = None) -> None:
    """Run a worker until `count` messages are acknowledged."""
    runner = runner_with(
        db, Reactive(respond=lambda *_: RuntimeError("no model"), delay_s=0), identity_type=identity_type
    )
    with settings(worker_receive_timeout=0.02, heartbeat=3600):
        worker = JobWorker(db, queue, runner, [job], MemoryResultStore(), identity_type=identity_type)
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(5):
            while len(queue.acked) < count:
                await asyncio.sleep(0.01)
    finally:
        await worker.stop(grace=1)
        await asyncio.wait_for(task, timeout=5)
    assert len(queue.acked) == count and await queue.receive(0.05) is None


# the trigger


@pytest.mark.parametrize("field", ["source", "id"])
@pytest.mark.parametrize("value", ["", "a" * 513, "é" * 257], ids=["empty", "513 bytes", "257 two-byte letters"])
def test_a_trigger_refuses_an_empty_or_too_long_source_and_id(field, value):
    with pytest.raises(ValidationError, match=field):
        Trigger.model_validate({"source": "s", "id": "i", field: value})


@pytest.mark.parametrize("value", ["a" * 512, "é" * 256, " "], ids=["512 bytes", "512 bytes of é", "a space"])
def test_a_trigger_takes_512_bytes(value):
    assert Trigger(source=value, id=value).id == value


@pytest.mark.parametrize(
    "fields",
    [
        {"id": "i"},
        {"source": "s"},
        {"source": "s", "id": "i", "scheduled_for": datetime(2026, 1, 1)},
        {"source": "s", "id": "i", "scheduled": datetime(2026, 1, 1, tzinfo=UTC)},
    ],
    ids=["no source", "no id", "a time without a zone", "a field it does not have"],
)
def test_what_else_a_trigger_refuses(fields):
    with pytest.raises(ValidationError):
        Trigger.model_validate(fields)


def test_a_trigger_is_frozen_and_the_names_are_on_the_package():
    with pytest.raises(ValidationError, match="frozen"):
        MAIL.id = "m-2"
    assert featherweight.Trigger is Trigger and featherweight.JobAlreadyExists is JobAlreadyExists
    copy = pickle.loads(pickle.dumps(JobAlreadyExists("job-1")))
    assert copy.job_id == "job-1" and str(copy) == "The job of this trigger already exists: job-1"


# the first call


async def test_the_first_call_creates_the_job_queues_it_and_sets_queued_at(db, queue):
    client = JobClient(db, queue)
    seen: list[JobRow] = []

    async def during(message: JobMessage) -> None:
        seen.append(await row_of(db, message.job_id))

    queue.during = during
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL)

    row = await row_of(db, job_id)
    assert (row.name, row.status, row.resumable, row.resumed_from) == ("shout", Status.INIT, False, None)
    assert (row.trigger_source, row.trigger_id, row.scheduled_for) == ("mail:a", "m-1", None)
    assert (row.job_version, row.job_hash, row.input_hash) == ("1", Shout.job_hash(), input_hash(In(text="a")))
    assert seen[0].queued_at is None and row.queued_at is not None, "set after the send"
    assert queue.sent == [JobMessage(job_id=job_id, job_name="shout", input={"text": "a"})]
    assert await events(db, job_id) == ["queued"]

    await work(db, queue, 1)
    assert RAN == ["a"] and (await row_of(db, job_id)).status is Status.SUCCESS


async def test_one_job_for_one_name_source_id_and_time(db, queue):
    client = JobClient(db, queue)
    noon = datetime(2026, 1, 1, 12, tzinfo=UTC)
    base = {"source": "s", "id": "i"}
    triggers = [
        (Shout, Trigger(**base)),
        (Other, Trigger(**base)),
        (Shout, Trigger(source="t", id="i")),
        (Shout, Trigger(source="s", id="j")),
        (Shout, Trigger(**base, scheduled_for=noon)),
        (Shout, Trigger(**base, scheduled_for=noon + timedelta(days=1))),
    ]
    ids = [await client.trigger(job, In(text="a"), trigger=t) for job, t in triggers]
    assert len(set(ids)) == len(ids) == len(queue.sent)

    elsewhere = noon.astimezone(timezone(timedelta(hours=2)))  # the same moment, written in another zone
    with pytest.raises(JobAlreadyExists) as found:
        await client.trigger(Shout, In(text="a"), trigger=Trigger(**base, scheduled_for=elsewhere))
    assert found.value.job_id == ids[4] and (await row_of(db, ids[4])).scheduled_for == noon
    assert await jobs(db) == len(ids) == len(queue.sent)


async def test_an_agent_class_is_triggered_as_a_job(db, queue):
    from fakes import Echo, EchoInput

    client = JobClient(db, queue)
    job_id = await client.trigger(Echo, EchoInput(text="a"), trigger=MAIL)
    assert [(m.job_id, m.job_name) for m in queue.sent] == [(job_id, "echo")]


async def test_a_wrong_input_identity_or_trigger_creates_nothing(db, queue):
    client = JobClient(db, queue, identity_type=Teacher)
    good = {"trigger": MAIL, "identity": Teacher(user_id="u")}
    with pytest.raises(TypeError, match="expects a In"):
        await client.trigger(Shout, LoudIn(text="a"), **good)
    with pytest.raises(TypeError, match="identity"):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    untyped: Any = {"source": "mail:a", "id": "m-1"}
    with pytest.raises(TypeError, match="trigger must be a Trigger"):
        await client.trigger(Shout, In(text="a"), trigger=untyped, identity=Teacher(user_id="u"))
    assert await jobs(db) == 0 and queue.sent == []


# the retry table: a job whose `queued_at` is set, or that is cancelled


@pytest.mark.parametrize("status", [Status.INIT, Status.RUNNING, Status.SUCCESS, Status.FAILED, Status.CANCELLED])
async def test_a_queued_job_already_exists_whatever_its_status(db, queue, status):
    client = JobClient(db, queue)
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL)
    if status is Status.FAILED:
        await db.set_job_status(job_id, status, error_type="Boom", error_hash="a" * 64)
    elif status is not Status.INIT:
        await db.set_job_status(job_id, status)
    before = await row_of(db, job_id)

    with pytest.raises(JobAlreadyExists) as found:
        await client.trigger(ShoutAgain, LoudIn(text="b"), trigger=MAIL, resumable=True)

    assert found.value.job_id == job_id
    assert await row_of(db, job_id) == before and len(queue.sent) == 1 and await jobs(db) == 1


async def test_a_cancelled_job_that_was_never_queued_already_exists(db, queue):
    client = JobClient(db, queue)
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    queue.refuse = None
    created, _ = await db.create_or_find_job("shout", trigger_source="mail:a", trigger_id="m-1", input_hash="a" * 64)
    assert await client.cancel(created.job_id) is True
    before = await row_of(db, created.job_id)
    assert before.queued_at is None

    with pytest.raises(JobAlreadyExists) as found:
        await client.trigger(Shout, In(text="b"), trigger=MAIL)
    assert found.value.job_id == created.job_id
    assert await row_of(db, created.job_id) == before and queue.sent == []


@pytest.mark.parametrize("status", [Status.RUNNING, Status.FAILED])
async def test_a_job_that_is_not_init_gets_no_message_even_without_queued_at(db, queue, status):
    """An older worker neither sets `queued_at` nor checks the hash: the update refuses the job, and nothing is sent."""
    client = JobClient(db, queue)
    created, _ = await db.create_or_find_job("shout", trigger_source="mail:a", trigger_id="m-1", input_hash="a" * 64)
    await db.set_job_status(created.job_id, status)
    with pytest.raises(JobAlreadyExists):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert queue.sent == [] and (await row_of(db, created.job_id)).input_hash == "a" * 64


async def test_a_worker_that_takes_the_job_during_a_retry_stops_the_send(db, queue, monkeypatch):
    """The earlier message arrives after the job was found and before it is updated: nothing is updated, nothing is sent."""
    client = JobClient(db, queue)
    created, _ = await db.create_or_find_job(
        "shout", trigger_source="mail:a", trigger_id="m-1", input_hash=input_hash(In(text="a"))
    )
    find = db.create_or_find_job

    async def found_then_taken(*args: Any, **kwargs: Any):
        found = await find(*args, **kwargs)
        assert await db.start_job(created.job_id, "w1", 30.0, input_hash=input_hash(In(text="a")))
        return found

    monkeypatch.setattr(db, "create_or_find_job", found_then_taken)
    with pytest.raises(JobAlreadyExists) as raised:
        await client.trigger(Shout, In(text="b"), trigger=MAIL)
    assert raised.value.job_id == created.job_id and queue.sent == []
    assert (await row_of(db, created.job_id)).input_hash == input_hash(In(text="a"))


async def test_a_job_that_a_worker_put_back_already_exists(db, queue):
    """A shutdown or an unexpected error puts a job back to `INIT`: its message is still on the queue, and `queued_at` stays."""
    client = JobClient(db, queue)
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert await db.start_job(job_id, "w1", 30.0, input_hash=input_hash(In(text="a")))
    await db.set_job_status(job_id, Status.INIT, owner=JobOwner(worker_id="w1", executions=1))
    with pytest.raises(JobAlreadyExists):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert len(queue.sent) == 1


# a send that is refused, and a process that dies


async def test_a_refused_send_leaves_the_job_init_and_the_next_call_sends_it(db, queue, caplog):
    client = JobClient(db, queue)
    queue.refuse = ConnectionError("broker down")
    for _ in range(2):  # refused again on the retry: still nothing but the same job
        with caplog.at_level(logging.ERROR), pytest.raises(ConnectionError, match="broker down"):
            await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert await jobs(db) == 1
    async with db.conn.execute("SELECT job_id FROM jobs") as cur:
        [job_id] = await cur.fetchone()
    row = await row_of(db, job_id)
    assert (row.status, row.queued_at, row.error_type, row.error_hash) == (Status.INIT, None, None, None)
    assert await events(db, job_id) == ["queued"]
    assert f"job_not_queued job_id={job_id} name=shout error_type=ConnectionError" in caplog.text

    queue.refuse = None
    assert await client.trigger(Shout, In(text="a"), trigger=MAIL) == job_id
    assert (await row_of(db, job_id)).queued_at is not None and [m.job_id for m in queue.sent] == [job_id]
    await work(db, queue, 1)
    assert RAN == ["a"]


async def test_a_process_that_dies_before_the_send(db, queue):
    client = JobClient(db, queue)
    queue.refuse = asyncio.CancelledError()  # not an `Exception`: nothing of ours handles it
    with pytest.raises(asyncio.CancelledError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    queue.refuse = None
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert await jobs(db) == 1 and [m.job_id for m in queue.sent] == [job_id]
    assert (await row_of(db, job_id)).queued_at is not None


@pytest.mark.parametrize("second", ["a", "b"], ids=["the same input", "another input"])
async def test_a_process_that_dies_after_the_send_leaves_two_messages_and_one_run(db, queue, monkeypatch, second):
    client = JobClient(db, queue)

    async def dies(job_id: str, input_hash: str) -> bool:
        raise ConnectionError("database gone")

    with monkeypatch.context() as patched:
        patched.setattr(db, "mark_job_queued", dies)
        with pytest.raises(ConnectionError, match="database gone"):  # `trigger` raises it: it is safe to call again
            await client.trigger(Shout, In(text="a"), trigger=MAIL)
    job_id = queue.sent[0].job_id
    assert (await row_of(db, job_id)).queued_at is None

    assert await client.trigger(Shout, In(text=second), trigger=MAIL) == job_id
    assert (await row_of(db, job_id)).queued_at is not None and len(queue.sent) == 2

    await work(db, queue, 2)  # with the same input both are current and one runs; with another, the first is outdated
    assert RAN == [second] and await events(db, job_id) == ["queued", "running", "succeeded"]


# a changed input, definition, identity and resume options


async def test_a_retry_takes_the_latest_input_definition_and_identity_and_updates_the_row_first(db, queue):
    client = JobClient(db, queue)
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL, identity=Teacher(user_id="old"))
    queue.refuse = None
    seen: list[JobRow] = []

    async def during(message: JobMessage) -> None:
        seen.append(await row_of(db, message.job_id))

    queue.during = during
    job_id = await client.trigger(ShoutAgain, LoudIn(text="b"), trigger=MAIL, identity=Teacher(user_id="new"))

    latest = ("2", ShoutAgain.job_hash(), input_hash(LoudIn(text="b")), None)
    assert (seen[0].job_version, seen[0].job_hash, seen[0].input_hash, seen[0].queued_at) == latest
    row = await row_of(db, job_id)
    assert (row.job_version, row.job_hash, row.input_hash) == latest[:3] and row.queued_at is not None
    [message] = queue.sent
    assert (message.input, message.identity) == ({"text": "b", "times": 2}, {"user_id": "new"})
    await work(db, queue, 1, ShoutAgain, identity_type=Teacher)
    assert RAN == ["bb"] and (await row_of(db, job_id)).status is Status.SUCCESS


async def test_a_retry_takes_the_latest_resume_options(db, queue):
    client = JobClient(db, queue)
    old = await client.submit(Shout, In(text="old"), resumable=True)
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)

    async def options() -> tuple[bool, str | None]:
        row, created = await db.create_or_find_job(
            "shout", trigger_source="mail:a", trigger_id="m-1", input_hash="a" * 64
        )
        assert not created
        return row.resumable, row.resumed_from

    for given, kept in [
        ({}, (False, None)),
        ({"resume_from": old}, (True, old)),
        ({"resumable": True}, (True, None)),
        ({}, (False, None)),
    ]:
        with pytest.raises(ConnectionError):
            await client.trigger(Shout, In(text="a"), trigger=MAIL, **given)
        assert await options() == kept, given


async def test_resume_from_is_checked_before_anything_is_created_or_sent(db, queue):
    client = JobClient(db, queue)
    kept_nothing = await client.submit(Shout, In(text="old"))
    with pytest.raises(LookupError, match="No such job to resume"):
        await client.trigger(Shout, In(text="a"), trigger=MAIL, resume_from="no-such-job")
    with pytest.raises(ValueError, match="did not keep its results"):
        await client.trigger(Shout, In(text="a"), trigger=MAIL, resume_from=kept_nothing)
    assert await jobs(db) == 1 and len(queue.sent) == 1


@pytest.mark.parametrize("resumable", [True, False])
async def test_a_job_cannot_resume_from_itself(db, queue, resumable):
    client = JobClient(db, queue)
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL, resumable=resumable)
    queue.refuse = None
    row, _ = await db.create_or_find_job("shout", trigger_source="mail:a", trigger_id="m-1", input_hash="a" * 64)

    with pytest.raises(ValueError, match="resume from itself" if resumable else "did not keep its results"):
        await client.trigger(Shout, In(text="b"), trigger=MAIL, resume_from=row.job_id)

    assert await row_of(db, row.job_id) == row and queue.sent == []


async def test_a_queued_job_that_names_itself_already_exists(db, queue):
    client = JobClient(db, queue)
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL, resumable=True)
    with pytest.raises(JobAlreadyExists):
        await client.trigger(Shout, In(text="a"), trigger=MAIL, resume_from=job_id)


async def test_a_failed_job_of_a_trigger_is_resumed_with_submit_or_another_trigger(db, queue):
    client = JobClient(db, queue)
    old = await client.trigger(Shout, In(text="a"), trigger=MAIL, resumable=True)
    await db.set_job_status(old, Status.FAILED, error_type="Boom", error_hash="a" * 64)

    submitted = await client.submit(Shout, In(text="a"), resume_from=old)
    triggered = await client.trigger(Shout, In(text="a"), trigger=Trigger(source="mail:a", id="m-2"), resume_from=old)

    first, second = await row_of(db, submitted), await row_of(db, triggered)
    assert (first.resumed_from, first.trigger_source, first.trigger_id) == (old, None, None)
    assert (second.resumed_from, second.trigger_id) == (old, "m-2")


# calls made together, and a call that another one overtook


@pytest.mark.parametrize("texts", [("a", "a"), ("a", "b")], ids=["equal inputs", "different inputs"])
async def test_two_calls_at_the_same_moment_make_one_job_that_runs_once(either, queue, texts):
    client = JobClient(either, queue)
    both = asyncio.Barrier(2)  # each has found no `queued_at` and is sending

    async def during(message: JobMessage) -> None:
        async with asyncio.timeout(5):
            await both.wait()

    queue.during = during
    first, second = await asyncio.gather(*(client.trigger(Shout, In(text=t), trigger=MAIL) for t in texts))

    assert first == second and [m.job_id for m in queue.sent] == [first, first]
    row = await row_of(either, first)
    current = next(t for t in texts if input_hash(In(text=t)) == row.input_hash)
    assert row.queued_at is not None
    await work(either, queue, 2)
    assert RAN == [current] and await events(either, first) == ["queued", "running", "succeeded"]


async def test_a_call_that_another_overtook_does_not_mark_the_job_queued(db, queue):
    """The first call's input is replaced while it sends, and the second call's send fails: only an outdated message is on the
    queue, so the job must not count as queued, and a third call sends it."""
    client = JobClient(db, queue)
    sending, overtaken = asyncio.Event(), asyncio.Event()

    async def during(message: JobMessage) -> None:
        if message.input["text"] == "a":
            sending.set()
            await overtaken.wait()
        else:
            raise ConnectionError("broker down")

    queue.during = during
    first = asyncio.create_task(client.trigger(Shout, In(text="a"), trigger=MAIL))
    await asyncio.wait_for(sending.wait(), 5)
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="b"), trigger=MAIL)
    overtaken.set()
    job_id = await asyncio.wait_for(first, 5)  # it still returns the id

    row = await row_of(db, job_id)
    assert row.queued_at is None and row.input_hash == input_hash(In(text="b"))
    queue.during = None
    assert await client.trigger(Shout, In(text="b"), trigger=MAIL) == job_id
    await work(db, queue, 2)
    assert RAN == ["b"]


async def test_a_worker_that_is_faster_than_the_call_keeps_the_first_queued_at(db, queue, monkeypatch):
    client = JobClient(db, queue)
    mark = db.mark_job_queued
    taken: list[JobRow] = []

    async def worker_first(job_id: str, digest: str) -> bool:
        assert await db.start_job(job_id, "w1", 30.0, input_hash=digest)
        taken.append(await row_of(db, job_id))
        await asyncio.sleep(0.01)
        return await mark(job_id, digest)

    monkeypatch.setattr(db, "mark_job_queued", worker_first)
    job_id = await client.trigger(Shout, In(text="a"), trigger=MAIL)
    assert (await row_of(db, job_id)).queued_at == taken[0].queued_at is not None


# observers


async def test_observers_hear_every_send_and_nothing_for_a_job_that_already_exists(db, queue):
    class Carrying(RecordingObserver):
        async def submitted(self, job):
            await super().submitted(job)
            return {"traceparent": f"call-{len(self.events)}"}

    observer = Carrying()
    client = JobClient(db, queue, observers=[observer])
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await client.trigger(Shout, In(text="a"), trigger=MAIL)
    queue.refuse = None
    job_id = await client.trigger(Shout, In(text="b"), trigger=MAIL)
    with pytest.raises(JobAlreadyExists):
        await client.trigger(Shout, In(text="b"), trigger=MAIL)

    heard = [(hook, r.job_id, r.input_hash, r.input) for hook, r in observer.events]
    assert heard == [
        ("submitted", job_id, input_hash(In(text="a")), None),
        ("submitted", job_id, input_hash(In(text="b")), None),
    ]
    assert [m.trace_context for m in queue.sent] == [{"traceparent": "call-2"}]


# `submit` sets `queued_at` too


async def test_submit_sets_queued_at_after_the_send(db, queue):
    seen: list[JobRow] = []

    async def during(message: JobMessage) -> None:
        seen.append(await row_of(db, message.job_id))

    queue.during = during
    job_id = await JobClient(db, queue).submit(Shout, In(text="a"))
    row = await row_of(db, job_id)
    assert seen[0].queued_at is None and row.queued_at is not None and row.trigger_source is None


async def test_a_refused_submit_has_no_queued_at(db, queue):
    queue.refuse = ConnectionError("broker down")
    with pytest.raises(ConnectionError):
        await JobClient(db, queue).submit(Shout, In(text="a"))
    async with db.conn.execute("SELECT status, queued_at FROM jobs") as cur:
        assert tuple(await cur.fetchone()) == ("FAILED", None)


async def test_a_submit_whose_queued_at_cannot_be_written_still_returns_the_id(db, queue, monkeypatch, caplog):
    async def fails(job_id: str, input_hash: str) -> bool:
        raise ConnectionError("database gone")

    monkeypatch.setattr(db, "mark_job_queued", fails)
    job_id = await JobClient(db, queue).submit(Shout, In(text="a"))

    row = await row_of(db, job_id)
    assert (row.status, row.queued_at) == (Status.INIT, None) and [m.job_id for m in queue.sent] == [job_id]
    assert f"job_queued_at_not_set job_id={job_id}" in caplog.text
    await work(db, queue, 1)
    assert RAN == ["a"]
