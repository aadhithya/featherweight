"""The worker and the messages of a job made for a trigger (docs/specs/submitted-jobs.md#a-second-message): only a message whose input is
the job's is run, any other changes nothing, and one that arrived sets `queued_at`. The jobs are made with the operations of the
`MetadataStore`, to set up each message by hand (`client.trigger` is tested in test_trigger.py). No model is called."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fakes import Reactive, runner_with, settings
from pydantic import BaseModel

from featherweight import JobClient
from featherweight.db import JobRow
from featherweight.fingerprint import input_hash, json_input_hash
from featherweight.jobs import Job, JobContext
from featherweight.models import Status
from featherweight.queue import DEAD_LETTERED, Delivery, JobMessage, SqliteQueue
from featherweight.results import SqliteResultStore
from featherweight.testing import MemoryQueue
from featherweight.worker import JobWorker


class In(BaseModel):
    text: str


class Out(BaseModel):
    shouted: str


class Teacher(BaseModel):
    user_id: str


RAN: list[str] = []  # the inputs that jobs ran with
HOLD: asyncio.Event
REACHED: asyncio.Event


class Shout(Job):
    name = "shout"
    version = "1"
    input_model = In
    output_model = Out

    async def run(self, ctx: JobContext, input: In) -> Out:
        RAN.append(input.text)
        REACHED.set()
        await HOLD.wait()
        return Out(shouted=input.text.upper())


class TagsIn(BaseModel):
    tags: set[int]
    note: str = "default"


class Tags(Job):
    name = "tags"
    version = "1"
    input_model = TagsIn
    output_model = Out

    async def run(self, ctx: JobContext, input: TagsIn) -> Out:
        RAN.append(f"{sorted(input.tags)} {input.note}")
        return Out(shouted="ok")


@pytest.fixture(autouse=True)
def fresh():
    global HOLD, REACHED
    RAN.clear()
    HOLD, REACHED = asyncio.Event(), asyncio.Event()
    HOLD.set()  # a test that holds the job clears it


class Counted(MemoryQueue):
    """A `MemoryQueue` that says which deliveries were acknowledged."""

    def __init__(self, lease: float = 60.0):
        super().__init__(lease)
        self.acked: list[str] = []

    async def ack(self, delivery: Delivery) -> None:
        await super().ack(delivery)
        self.acked.append(delivery.message.input.get("text", ""))


def message(job_id: str, text: str = "new", name: str = "shout", **more: Any) -> JobMessage:
    return JobMessage(job_id=job_id, job_name=name, input={"text": text}, **more)


async def triggered(db, input: dict[str, Any] | None = None, job: type[Job] = Shout, id: str = "m-1") -> str:
    """The job of a trigger, as `client.trigger` makes it: its row has the hash of the input of its current message."""
    row, created = await db.create_or_find_job(
        job.name,
        trigger_source="mail:a",
        trigger_id=id,
        input_hash=json_input_hash(input or {"text": "new"}),
        job_version=job.version,
        job_hash=job.job_hash(),
    )
    assert created
    return row.job_id


def worker(db, queue, jobs=(Shout,), identity_type=None, lease: float = 30.0, **kwargs) -> JobWorker:
    runner = runner_with(
        db, Reactive(respond=lambda *_: RuntimeError("no model"), delay_s=0), identity_type=identity_type
    )
    with settings(job_lease=lease, heartbeat=3600, worker_receive_timeout=0.02):
        return JobWorker(db, queue, runner, list(jobs), identity_type=identity_type, **kwargs)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def handle(queue: Counted, count: int, *workers: JobWorker) -> None:
    """Run the workers until `count` messages are acknowledged, then stop them."""
    tasks = [asyncio.create_task(w.run()) for w in workers]
    try:
        await until(lambda: len(queue.acked) >= count)
    finally:
        for w in workers:
            await w.stop(grace=1)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    assert len(queue.acked) == count, queue.acked


async def row_of(db, job_id: str) -> JobRow:
    row = await db.get_job(job_id)
    assert row is not None
    return row


async def events(db, job_id: str) -> list[str]:
    return [e.type for e in await db.list_job_events(job_id)]


def lookup(then: Callable[[], Awaitable[Any]]):
    """A `jobs_lookup` that does something while the worker is between its check of the message and its step."""

    async def find(name: str, job_hash: str | None, identity: Any) -> Any:
        return await then()

    return find


# two messages for one job


@pytest.mark.parametrize("other", ["new", "old"], ids=["equal inputs", "different inputs"])
@pytest.mark.parametrize("other_first", [False, True], ids=["current first", "other first"])
async def test_two_messages_for_one_job_make_one_run(db, other, other_first):
    queue = Counted(lease=0.2)  # a message left alone while the job runs comes back, and is acknowledged once it ended
    job_id = await triggered(db)
    texts = ["new", other]
    for text in reversed(texts) if other_first else texts:
        await queue.enqueue(message(job_id, text))

    await handle(queue, 2, worker(db, queue))

    assert RAN == ["new"]
    row = await row_of(db, job_id)
    assert row.status is Status.SUCCESS and row.executions == 1 and row.queued_at is not None
    assert await events(db, job_id) == ["queued", "running", "succeeded"]
    assert await JobClient(db, queue, SqliteResultStore(db)).result(Shout, job_id) == Out(shouted="NEW")


async def test_two_equal_messages_at_the_same_time_make_one_run(db):
    """Both workers pass the check and are about to start the job: the step lets one of them."""
    queue = Counted()
    job_id = await triggered(db)
    await queue.enqueue(message(job_id))
    await queue.enqueue(message(job_id))
    both = asyncio.Barrier(2)

    async def find() -> type[Job]:
        await both.wait()
        return Shout

    HOLD.clear()  # so that the job is still running when the loser asks about it
    workers = [worker(db, queue, jobs=(), jobs_lookup=lookup(find), worker_id=f"w{n}") for n in (1, 2)]
    tasks = [asyncio.create_task(w.run()) for w in workers]
    await asyncio.wait_for(REACHED.wait(), timeout=5)
    await asyncio.sleep(0.2)  # the loser has asked to start it too
    assert queue.acked == [], "the loser's message is of a running job: it is left alone"
    HOLD.set()
    await until(lambda: len(queue.acked) == 1)  # the winner's
    for w in workers:
        await w.stop(grace=1)
    await asyncio.gather(*tasks)

    assert queue.acked == ["new"] and RAN == ["new"]
    assert await events(db, job_id) == ["queued", "running", "succeeded"]


async def test_two_different_messages_at_the_same_time_make_one_run_of_the_current_one(db):
    queue = Counted()
    job_id = await triggered(db)
    await queue.enqueue(message(job_id, "old"))
    await queue.enqueue(message(job_id, "new"))

    await handle(queue, 2, worker(db, queue, worker_id="w1"), worker(db, queue, worker_id="w2"))

    assert RAN == ["new"]
    assert await events(db, job_id) == ["queued", "running", "succeeded"]


async def test_two_equal_messages_that_both_fail_the_job_at_the_same_time_fail_it_once(db):
    queue = Counted()
    job_id = await triggered(db)
    await queue.enqueue(message(job_id))
    await queue.enqueue(message(job_id))
    both = asyncio.Barrier(2)

    async def find() -> None:
        await both.wait()

    await handle(queue, 2, *(worker(db, queue, jobs=(), jobs_lookup=lookup(find)) for _ in range(2)))

    assert await events(db, job_id) == ["queued", "failed"]


# an outdated message changes nothing


FAILURES: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    # what is wrong with the message -> what it holds, how the worker is built, the error type of the job
    "input": ({"input": {"nope": 1}}, {}, "InvalidJobInput"),
    "unknown job": ({"job_name": "ghost"}, {}, "UnknownJob"),
    "bad name": ({"job_name": "../x"}, {}, "UnknownJob"),
    "no identity": ({}, {"identity_type": Teacher}, "InvalidJobIdentity"),
    "wrong identity": (
        {"identity": {"nope": 1}, "identity_kind": "Teacher"},
        {"identity_type": Teacher},
        "InvalidJobIdentity",
    ),
}


@pytest.mark.parametrize("case", FAILURES)
async def test_an_outdated_message_cannot_fail_the_job(db, case):
    holds, built, _ = FAILURES[case]
    queue = Counted()
    job_id = await triggered(db, {"text": "the job's"})
    before = await row_of(db, job_id)
    await queue.enqueue(JobMessage(**{"job_id": job_id, "job_name": "shout", "input": {"text": "new"}} | holds))

    await handle(queue, 1, worker(db, queue, **built))

    assert await row_of(db, job_id) == before, "not the status, and not queued_at"
    assert await events(db, job_id) == ["queued"] and RAN == []


async def test_an_outdated_message_does_not_ask_the_lookup_and_is_logged(db, caplog):
    queue = Counted()
    job_id = await triggered(db)
    asked: list[bool] = []

    async def find() -> None:
        asked.append(True)

    await queue.enqueue(message(job_id, "secret-old"))
    await handle(queue, 1, worker(db, queue, jobs=(), jobs_lookup=lookup(find)))

    assert asked == []
    assert f"worker_outdated job_id={job_id}" in caplog.text and "secret-old" not in caplog.text


@pytest.mark.parametrize("case", FAILURES)
async def test_a_current_message_that_fails_the_job_sets_queued_at(db, case):
    holds, built, error_type = FAILURES[case]
    queue = Counted()
    sent = JobMessage(**{"job_id": "-", "job_name": "shout", "input": {"text": "new"}} | holds)
    job_id = await triggered(db, sent.input)
    await queue.enqueue(sent.model_copy(update={"job_id": job_id}))

    await handle(queue, 1, worker(db, queue, **built))

    row = await row_of(db, job_id)
    assert (row.status, row.error_type) == (Status.FAILED, error_type) and row.queued_at is not None
    assert row.executions == 0 and await events(db, job_id) == ["queued", "failed"]


@pytest.mark.parametrize("then", ["starts it", "finds nothing", "raises"])
async def test_the_step_checks_the_input_again(db, then):
    """The job's input is replaced between the worker's check and its step: the message is now outdated."""
    queue = Counted()
    job_id = await triggered(db, {"text": "old"})
    await queue.enqueue(message(job_id, "old"))

    async def find() -> type[Job] | None:
        assert await db.update_unqueued_job(
            job_id, input_hash=json_input_hash({"text": "new"}), job_hash=Shout.job_hash()
        )
        if then == "raises":
            raise RuntimeError("no")
        return Shout if then == "starts it" else None

    await handle(queue, 1, worker(db, queue, jobs=(), jobs_lookup=lookup(find)))

    row = await row_of(db, job_id)
    assert (row.status, row.queued_at, row.executions) == (Status.INIT, None, 0)
    assert await events(db, job_id) == ["queued"] and RAN == []
    await queue.enqueue(message(job_id, "new"))
    await handle(queue, 2, worker(db, queue))
    assert RAN == ["new"] and (await row_of(db, job_id)).status is Status.SUCCESS


# the hash is of the input as the message carries it


@pytest.mark.parametrize(
    "carried",
    [{"tags": [30, 2, 11], "note": "n"}, {"tags": [1]}],
    ids=["a set in another order", "a default left out"],
)
async def test_the_input_is_hashed_as_the_message_carries_it(db, carried):
    assert input_hash(TagsIn.model_validate(carried)) != json_input_hash(carried), (
        "parsing it first would change the hash"
    )
    queue = Counted()
    job_id = await triggered(db, carried, Tags)
    await queue.enqueue(JobMessage(job_id=job_id, job_name="tags", input=carried))

    await handle(queue, 1, worker(db, queue, jobs=(Tags,)))

    assert (await row_of(db, job_id)).status is Status.SUCCESS and len(RAN) == 1


def test_the_hash_of_a_message_is_the_hash_that_a_client_makes_of_the_input():
    job_input = TagsIn(tags={30, 2, 11}, note="é")
    assert json_input_hash(job_input.model_dump(mode="json")) == input_hash(job_input)


# a job without a trigger is as before


@pytest.mark.parametrize("name, status", [("shout", Status.SUCCESS), ("ghost", Status.FAILED)])
async def test_a_job_without_a_trigger_is_not_checked_and_only_a_failure_sets_queued_at(db, name, status):
    queue = Counted()
    job_id = await db.create_job("shout", job_hash=Shout.job_hash(), input_hash=json_input_hash({"text": "another"}))
    await queue.enqueue(message(job_id, "new", name))

    await handle(queue, 1, worker(db, queue))

    row = await row_of(db, job_id)
    assert row.status is status
    # a message that arrived proves that the job was queued: the step that fails it sets `queued_at`, and starting it does not
    assert (row.queued_at is not None) is (status is Status.FAILED)


# cancelled while it waited


async def test_a_message_of_a_job_cancelled_while_queued_is_skipped(db):
    queue = Counted()
    job_id = await triggered(db)
    assert await JobClient(db, queue).cancel(job_id)
    await queue.enqueue(message(job_id))

    await handle(queue, 1, worker(db, queue))

    row = await row_of(db, job_id)
    assert (row.status, row.queued_at) == (Status.CANCELLED, None) and RAN == []


async def test_a_job_cancelled_while_the_worker_was_about_to_fail_it_stays_cancelled(db):
    queue = Counted()
    job_id = await triggered(db)
    await queue.enqueue(message(job_id))

    async def find() -> None:
        assert await db.cancel_queued_job(job_id)

    await handle(queue, 1, worker(db, queue, jobs=(), jobs_lookup=lookup(find)))

    assert (await row_of(db, job_id)).status is Status.CANCELLED
    assert await events(db, job_id) == ["queued", "cancelled"]


@pytest.mark.parametrize("replaced", [False, True], ids=["current", "outdated by the step"])
async def test_a_job_asked_to_cancel_is_cancelled_only_for_its_current_message(db, replaced):
    queue = Counted()
    job_id = await triggered(db)
    assert await db.request_job_cancel(job_id)
    await queue.enqueue(message(job_id))

    async def find() -> type[Job]:
        if replaced:
            assert await db.update_unqueued_job(job_id, input_hash=json_input_hash({"text": "newer"}))
        return Shout

    await handle(queue, 1, worker(db, queue, jobs=(), jobs_lookup=lookup(find)))

    assert (await row_of(db, job_id)).status is (Status.INIT if replaced else Status.CANCELLED)
    assert RAN == []


# a lost worker: takeover


async def lost(db, text: str = "new") -> str:
    """A job whose worker was lost, started without a message's hash, so that `queued_at` is still empty."""
    job_id = await triggered(db, {"text": text})
    assert await db.start_job(job_id, worker_id="w0", lease=0.01)
    await asyncio.sleep(0.05)
    return job_id


async def test_a_current_message_takes_a_lost_job_over_and_sets_queued_at(db):
    queue = Counted()
    job_id = await lost(db)
    await queue.enqueue(message(job_id))

    await handle(queue, 1, worker(db, queue))

    row = await row_of(db, job_id)
    assert (row.status, row.executions) == (Status.SUCCESS, 2) and row.queued_at is not None
    assert await events(db, job_id) == ["queued", "running", "lost", "running", "succeeded"]


async def test_an_outdated_message_does_not_take_a_lost_job_over(db):
    queue = Counted()
    job_id = await lost(db)
    before = await row_of(db, job_id)
    await queue.enqueue(message(job_id, "old"))

    await handle(queue, 1, worker(db, queue))

    assert await row_of(db, job_id) == before and RAN == []


@pytest.mark.parametrize("case", FAILURES)
async def test_a_job_that_is_taken_over_and_cannot_run_is_failed_by_its_new_owner(db, case):
    holds, built, error_type = FAILURES[case]
    queue = Counted()
    sent = JobMessage(**{"job_id": "-", "job_name": "shout", "input": {"text": "new"}} | holds)
    job_id = await triggered(db, sent.input)
    assert await db.start_job(job_id, worker_id="w0", lease=0.01)
    await asyncio.sleep(0.05)
    await queue.enqueue(sent.model_copy(update={"job_id": job_id}))

    await handle(queue, 1, worker(db, queue, worker_id="w1", **built))

    row = await row_of(db, job_id)
    assert (row.status, row.error_type, row.worker_id, row.executions) == (Status.FAILED, error_type, "w1", 2)
    assert row.queued_at is not None
    assert await events(db, job_id) == ["queued", "running", "lost", "running", "failed"]


async def test_a_worker_that_lost_the_job_it_took_over_does_not_fail_it(db):
    queue = Counted()
    job_id = await lost(db)
    await queue.enqueue(message(job_id))

    async def find() -> None:
        await asyncio.sleep(0.1)  # w1's lease ends before it is done, and w2 takes the job
        assert await db.take_over_job(job_id, "w2", 30)

    first = worker(db, queue, jobs=(), jobs_lookup=lookup(find), worker_id="w1", lease=0.05)
    task = asyncio.create_task(first.run())
    await asyncio.sleep(0.3)  # long enough for it to try to fail the job
    await first.stop(grace=1)
    await asyncio.wait_for(task, timeout=5)

    assert queue.acked == [], "the job is running elsewhere: its message is left alone"
    row = await row_of(db, job_id)
    assert (row.status, row.worker_id, row.executions) == (Status.RUNNING, "w2", 3)
    assert "failed" not in await events(db, job_id)


# shutdown, and a message that comes back


def sqlite_with_a_short_pause(db):
    with settings(queue_nack_delay=0.05):
        return SqliteQueue(db)


@pytest.mark.parametrize(
    "make_queue", [lambda db: MemoryQueue(nack_delay=0.05), sqlite_with_a_short_pause], ids=["memory", "sqlite"]
)
async def test_a_shutdown_returns_the_job_and_its_message_runs_it_again(db, make_queue):
    queue = make_queue(db)
    job_id = await triggered(db)
    await queue.enqueue(message(job_id))
    HOLD.clear()
    first = worker(db, queue)
    task = asyncio.create_task(first.run())
    await asyncio.wait_for(REACHED.wait(), timeout=5)
    queued_at = (await row_of(db, job_id)).queued_at
    await first.stop(grace=0.05)
    await task

    row = await row_of(db, job_id)
    assert (row.status, row.queued_at) == (Status.INIT, queued_at) and queued_at is not None
    assert await db.update_unqueued_job(job_id, input_hash=row.input_hash or "") is False, "a retry leaves it"

    HOLD.set()
    second = worker(db, queue)
    task = asyncio.create_task(second.run())
    async with asyncio.timeout(5):
        while (await row_of(db, job_id)).status is not Status.SUCCESS:
            await asyncio.sleep(0.02)
    await second.stop()
    await task
    row = await row_of(db, job_id)
    assert row.executions == 2 and row.queued_at == queued_at


async def test_a_job_whose_message_the_sqlite_queue_gave_up_on_is_failed_and_queued(db):
    with settings(queue_lease=0.05, queue_max_deliveries=1):
        queue = SqliteQueue(db)
    job_id = await triggered(db)
    await queue.enqueue(message(job_id))
    assert await queue.receive(1) is not None  # its worker dies before it does anything
    await asyncio.sleep(0.15)
    assert await queue.receive(0.05) is None

    row = await row_of(db, job_id)
    assert (row.status, row.error_type) == (Status.FAILED, DEAD_LETTERED) and row.queued_at is not None
