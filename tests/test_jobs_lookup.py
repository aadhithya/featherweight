"""`jobs_lookup`: the worker's fallback for jobs that are not declared in code. Fake models only."""

import asyncio
import logging
import time
from typing import Any

import pytest
from fakes import Echo, Reactive, respond, runner_with, settings
from pydantic import BaseModel
from test_worker import In, Out, Running, Shout, final, make, submit

from featherweight.client import JobClient
from featherweight.fingerprint import input_hash
from featherweight.jobs import as_job
from featherweight.models import Status
from featherweight.queue import JobMessage, SqliteQueue
from featherweight.results import ResultKey
from featherweight.testing import MemoryQueue, MemoryResultStore


class Teacher(BaseModel):
    user_id: str


class ShoutV2(Shout):
    """The same job, changed: a user edited the definition while the job waited."""

    version = "2"
    ran = False

    async def run(self, ctx: Any, input: In) -> Out:
        ShoutV2.ran = True
        return Out(shouted="v2")


@pytest.fixture(params=["memory", "sqlite"])
def queue(request, db):
    return MemoryQueue() if request.param == "memory" else SqliteQueue(db)


class Lookup:
    """A `jobs_lookup` that records what it was asked, and answers from a dict of class by name."""

    def __init__(self, known: dict[str, Any] | None = None, raises: Exception | None = None):
        self.known = known or {}
        self.raises = raises
        self.calls: list[tuple[str, str | None, Any]] = []

    async def __call__(self, name: str, job_hash: str | None, identity: Any):
        self.calls.append((name, job_hash, identity))
        if self.raises is not None:
            raise self.raises
        return self.known.get(name)


async def enqueue(db, queue, name: str, hash_of, text: str = "hi", identity: dict | None = None) -> str:
    """What a client does for a job whose recorded hash is `hash_of`, but under any name."""
    job_id = await db.create_job(name, job_hash=hash_of, input_hash=input_hash(In(text=text)))
    await queue.enqueue(
        JobMessage(
            job_id=job_id,
            job_name=name,
            input=In(text=text).model_dump(mode="json"),
            identity=identity,
            identity_kind="Teacher" if identity is not None else None,
        )
    )
    return job_id


# the fallback


async def test_the_lookup_is_not_called_for_a_name_jobs_has(db, queue):
    lookup = Lookup({"shout": ShoutV2})  # it would answer differently, if it were asked
    job_id = await submit(db, queue, Shout, "hello")

    async with Running(make(db, queue, [Shout], results=MemoryResultStore(), jobs_lookup=lookup)):
        row = await final(db, job_id)

    assert row.status is Status.SUCCESS and lookup.calls == []
    assert ShoutV2.ran is False


async def test_a_name_jobs_lacks_is_looked_up_and_the_job_runs_when_jobs_is_empty(db, queue):
    store = MemoryResultStore()
    lookup = Lookup({"shout": Shout})
    job_id = await submit(db, queue, Shout, "hello")

    async with Running(make(db, queue, [], results=store, jobs_lookup=lookup)):
        row = await final(db, job_id)

    assert row.status is Status.SUCCESS
    assert lookup.calls == [("shout", Shout.job_hash(), None)]  # the name, the hash recorded at submit, and no identity
    key = ResultKey(job_id=job_id, agent_hash=Shout.job_hash(), input_hash=input_hash(In(text="hello")))
    assert await store.get(key) == {"shouted": "HELLO"}


async def test_an_agent_class_is_a_job_too(db, queue):
    job_id = await submit(db, queue, as_job(Echo), "ok-1")
    runner = runner_with(db, Reactive(respond=respond, delay_s=0))

    async with Running(make(db, queue, [], runner=runner, jobs_lookup=Lookup({"echo": Echo}))):
        row = await final(db, job_id)

    assert row.status is Status.SUCCESS


def runner_for(db):
    return runner_with(db, Reactive(respond=lambda *_: RuntimeError("no model"), delay_s=0), identity_type=Teacher)


async def test_the_identity_the_worker_rebuilt_reaches_the_lookup(db, queue):
    lookup = Lookup({"shout": Shout})
    job_id = await enqueue(db, queue, "shout", Shout.job_hash(), identity={"user_id": "u-1"})

    async with Running(make(db, queue, [], jobs_lookup=lookup, identity_type=Teacher, runner=runner_for(db))):
        row = await final(db, job_id)

    assert row.status is Status.SUCCESS
    assert lookup.calls == [("shout", Shout.job_hash(), Teacher(user_id="u-1"))]


@pytest.mark.parametrize(
    "identity",
    [{"user_id": {"value": "secret-value-123"}}, None],
    ids=["an identity that does not fit the type", "no identity, for a type that requires one"],
)
async def test_a_message_whose_identity_does_not_fit_fails_before_the_lookup_is_asked(db, queue, identity, caplog):
    lookup = Lookup({"shout": Shout})
    job_id = await enqueue(db, queue, "shout", Shout.job_hash(), identity=identity)  # a name that `jobs` does not have

    async with Running(make(db, queue, [], jobs_lookup=lookup, identity_type=Teacher, runner=runner_for(db))):
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "InvalidJobIdentity"
    assert lookup.calls == []  # the application's code was not asked about a message that cannot run
    assert await queue.receive(0.05) is None  # and the message is acknowledged
    assert "secret-value-123" not in caplog.text


# the timeout


class Slow:
    """A `jobs_lookup` that waits `seconds`, or that raises."""

    def __init__(self, seconds: float = 0.0, raises: BaseException | None = None):
        self.seconds, self.raises, self.calls = seconds, raises, 0

    async def __call__(self, name, job_hash, identity):
        self.calls += 1
        await asyncio.sleep(self.seconds)
        if self.raises is not None:
            raise self.raises
        return Shout if name == "shout" else None


async def test_a_lookup_that_takes_too_long_fails_its_job_and_the_worker_goes_on(db, queue):
    lookup = Slow(seconds=30)
    stuck = await enqueue(db, queue, "other", Shout.job_hash())  # a name `jobs` does not have: the lookup is asked
    known = await submit(db, queue, Shout)  # queued behind it, and in `jobs`

    with settings(jobs_lookup_timeout=0.2):
        worker = make(db, queue, [Shout], jobs_lookup=lookup)
    started = time.perf_counter()
    async with Running(worker):
        stuck_row, known_row = await final(db, stuck), await final(db, known)

    assert stuck_row.status is Status.FAILED and stuck_row.error_type == "JobLookupError"
    assert known_row.status is Status.SUCCESS  # it waited for the timeout, not for the lookup
    assert time.perf_counter() - started < 5
    assert lookup.calls == 1  # not asked again
    assert await queue.receive(0.05) is None  # and the message is acknowledged: it is not retried


async def test_a_lookup_that_raises_a_timeout_of_its_own_is_one_that_raised(db, queue, caplog):
    job_id = await enqueue(db, queue, "other", Shout.job_hash())

    async with Running(make(db, queue, [], jobs_lookup=Slow(raises=TimeoutError("the bucket did not answer")))):
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "JobLookupError"
    assert "took longer" not in caplog.text and "raised TimeoutError" in caplog.text


def test_the_lookup_timeout_is_15_seconds_unless_the_variable_says_otherwise(db, monkeypatch):
    assert make(db, MemoryQueue(), []).jobs_lookup_timeout == 15.0
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "2.5")
    assert make(db, MemoryQueue(), []).jobs_lookup_timeout == 2.5
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "0")  # there is no way to switch it off
    with pytest.raises(ValueError, match="FTW_JOBS_LOOKUP_TIMEOUT"):
        make(db, MemoryQueue(), [])


# the name


@pytest.mark.parametrize("name", ["shout\n", "a/b", "9x", "", "x y", "..", "é"])
def test_a_job_class_cannot_have_a_name_that_is_not_a_name_not_even_with_a_newline_at_the_end(name):
    with pytest.raises(TypeError, match="name must be a string"):
        type("Bad", (Shout,), {"name": name})


@pytest.mark.parametrize("name", ["../../other-tenant/agent", "a/b", "..", "", "9lives", "has space", "x" * 50 + "\n"])
async def test_a_message_whose_job_name_is_not_a_name_fails_without_the_lookup_being_asked(db, queue, caplog, name):
    lookup = Lookup({name: Shout})  # it would answer for it
    job_id = await enqueue(db, queue, name, Shout.job_hash())

    async with Running(make(db, queue, [Shout], jobs_lookup=lookup)):
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "UnknownJob"
    assert lookup.calls == []
    assert await queue.receive(0.05) is None
    assert name.strip() == "" or name not in caplog.text  # the text names the rule, not the value


async def test_the_worker_caches_nothing(db, queue):
    lookup = Lookup({"shout": Shout})
    first = await submit(db, queue, Shout, "a")
    second = await submit(db, queue, Shout, "b")

    async with Running(make(db, queue, [], jobs_lookup=lookup)):
        await final(db, first)
        await final(db, second)

    assert len(lookup.calls) == 2


# what the worker checks


async def test_a_lookup_that_finds_nothing_is_an_unknown_job_and_the_text_says_a_lookup_was_asked(db, queue, caplog):
    lookup = Lookup()
    job_id = await submit(db, queue, Shout, "hello")

    with caplog.at_level(logging.ERROR, logger="featherweight"):
        async with Running(make(db, queue, [], jobs_lookup=lookup)):
            row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "UnknownJob"
    assert "`jobs_lookup` found nothing" in caplog.text


async def test_without_a_lookup_an_unknown_job_is_as_it_was(db, queue, caplog):
    job_id = await submit(db, queue, Shout, "hello")

    with caplog.at_level(logging.ERROR, logger="featherweight"):
        async with Running(make(db, queue, [])):
            row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "UnknownJob"
    assert "jobs_lookup" not in caplog.text


async def test_a_job_with_another_name_than_the_one_asked_for_is_refused_and_not_run(db, queue):
    job_id = await enqueue(db, queue, "other", Shout.job_hash())

    async with Running(make(db, queue, [], jobs_lookup=Lookup({"other": Shout}))):  # asked for "other", got "shout"
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "JobLookupError"
    assert await queue.receive(0.05) is None  # acknowledged: not retried


async def test_a_job_that_changed_since_it_was_submitted_is_refused_and_not_run(db, queue):
    ShoutV2.ran = False
    job_id = await submit(db, queue, Shout, "hello")  # the hash recorded at submit is that of version 1

    async with Running(make(db, queue, [], jobs_lookup=Lookup({"shout": ShoutV2}))):
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "JobLookupError"
    assert ShoutV2.ran is False


async def test_a_lookup_that_raises_fails_the_job_and_the_worker_goes_on(db, queue, caplog):
    broken = await enqueue(db, queue, "unlisted", Shout.job_hash(), text="x")
    healthy = await submit(db, queue, Shout, "still here")  # a name `jobs` has: the lookup is not asked

    with caplog.at_level(logging.ERROR, logger="featherweight"):
        async with Running(make(db, queue, [Shout], jobs_lookup=Lookup(raises=ConnectionError("db is away")))):
            broken_row = await final(db, broken)
            healthy_row = await final(db, healthy)

    assert broken_row.status is Status.FAILED and broken_row.error_type == "JobLookupError"
    assert healthy_row.status is Status.SUCCESS
    assert "ConnectionError" in caplog.text and "db is away" in caplog.text  # the application's own error is in the log


async def test_something_that_is_not_a_job_is_refused(db, queue):
    job_id = await enqueue(db, queue, "shout", Shout.job_hash())

    async with Running(make(db, queue, [], jobs_lookup=Lookup({"shout": int}))):
        row = await final(db, job_id)

    assert row.status is Status.FAILED and row.error_type == "JobLookupError"


async def test_a_job_that_was_made_without_a_hash_is_not_checked_against_one(db, queue):
    job_id = await db.create_job("shout")  # not made by a client: there is no hash recorded
    await queue.enqueue(JobMessage(job_id=job_id, job_name="shout", input={"text": "x"}))
    lookup = Lookup({"shout": Shout})

    async with Running(make(db, queue, [], jobs_lookup=lookup)):
        row = await final(db, job_id)

    assert row.status is Status.SUCCESS and lookup.calls == [("shout", None, None)]


# a worker that cannot run a job writes nothing over what happened to it meanwhile


class Dull(Slow):
    """A `jobs_lookup` that knows no job: it waits, and answers `None`."""

    async def __call__(self, name, job_hash, identity):
        self.calls += 1
        await asyncio.sleep(self.seconds)
        return None


class Sleepy(Shout):
    """A job that runs for a while, so that another worker can look at it while it is `RUNNING`."""

    name = "sleepy"

    async def run(self, ctx: Any, input: In) -> Out:
        await asyncio.sleep(1.6)
        return Out(shouted="done")


async def test_a_cancel_that_lands_while_a_worker_looks_the_job_up_is_not_overwritten(db, queue):
    job_id = await enqueue(db, queue, "other", Shout.job_hash())  # the lookup knows no "other": it will fail the job
    with settings(jobs_lookup_timeout=5):
        worker = make(db, queue, [], jobs_lookup=Slow(seconds=0.6))
    async with Running(worker):
        await asyncio.sleep(0.2)  # the worker is inside the lookup
        assert await JobClient(db, queue).cancel(job_id)
        await asyncio.sleep(1.0)  # the lookup ends, and the worker wants to fail the job

    row = await db.get_job(job_id)
    assert row is not None and (row.status, row.error_type) == (Status.CANCELLED, None)
    assert await queue.receive(0.05) is None, "the message is acknowledged: the job is over"


async def test_a_job_that_another_worker_finished_is_not_failed_by_a_worker_that_cannot_run_it(db, queue):
    job_id = await submit(db, queue, Shout)
    await queue.enqueue(
        JobMessage(job_id=job_id, job_name="shout", input=In(text="hi").model_dump(mode="json"))
    )  # twice
    with settings(jobs_lookup_timeout=5):
        cannot = make(db, queue, [], jobs_lookup=Dull(seconds=0.6))  # a worker that has not been given "shout"
    async with Running(cannot):
        await asyncio.sleep(0.2)  # it holds one delivery, inside its lookup
        async with Running(make(db, queue, [Shout])):
            first = await final(db, job_id)
        await asyncio.sleep(1.0)

    row = await db.get_job(job_id)
    assert first.status is Status.SUCCESS
    assert row is not None and (row.status, row.error_type) == (Status.SUCCESS, None)


async def test_a_job_that_another_worker_is_running_is_not_failed_by_a_worker_that_cannot_run_it(db, queue):
    job_id = await submit(db, queue, Sleepy)
    await queue.enqueue(
        JobMessage(job_id=job_id, job_name="sleepy", input=In(text="hi").model_dump(mode="json"))
    )  # twice
    with settings(jobs_lookup_timeout=5):
        cannot = make(db, queue, [], jobs_lookup=Dull(seconds=0.6))
    async with Running(cannot):  # it takes one message, and is inside its lookup for 0.6 seconds
        await asyncio.sleep(0.2)
        async with Running(make(db, queue, [Sleepy])):  # this one takes the other, and runs the job for 1.6 seconds
            await asyncio.sleep(0.9)  # the first one's lookup is over, and it wanted to fail the job
            during = await db.get_job(job_id)
            row = await final(db, job_id)

    assert during is not None and during.status is Status.RUNNING, "the job was failed under its worker"
    assert (row.status, row.error_type) == (Status.SUCCESS, None)


async def test_a_job_without_an_input_hash_is_failed_when_it_is_still_init_and_not_when_it_is_cancelled(db, queue):
    plain = await db.create_job("other", job_hash=Shout.job_hash())  # made by hand: no input hash
    cancelled = await db.create_job("other", job_hash=Shout.job_hash())
    for job_id in (plain, cancelled):
        await queue.enqueue(JobMessage(job_id=job_id, job_name="other", input={"text": "hi"}))
    assert await JobClient(db, queue).cancel(cancelled)

    async with Running(make(db, queue, [])):
        failed = await final(db, plain)

    assert failed.status is Status.FAILED and failed.error_type == "UnknownJob"
    row = await db.get_job(cancelled)
    assert row is not None and row.status is Status.CANCELLED


async def test_a_takeover_of_a_lost_job_that_cannot_be_run_fails_it_while_this_worker_owns_it(db, queue):
    job_id = await enqueue(db, queue, "other", Shout.job_hash())
    assert await db.start_job(job_id, worker_id="lost-worker", lease=0.01)
    await asyncio.sleep(0.1)  # its lease has ended: its worker is lost

    async with Running(make(db, queue, [])):
        row = await final(db, job_id)

    assert (row.status, row.error_type) == (Status.FAILED, "UnknownJob")
