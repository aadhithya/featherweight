"""The worker's failure rules: a call of its own that fails (the run log, the queue) loses no job and never fails one. Fake models
only; every database and queue error is injected."""

import asyncio
import json
import logging

import pytest
from fakes import Echo, EchoInput, Reactive, runner_with, settings, structured_reply, tool_reply
from pydantic import BaseModel

from featherweight import JobClient
from featherweight.db import FINAL_EVENTS, AttemptRecord, is_run_log_error
from featherweight.fingerprint import input_hash, text_hash
from featherweight.jobs import Job, JobContext, run_job
from featherweight.model_settings import ModelSettings
from featherweight.models import Status
from featherweight.observers import Observer
from featherweight.queue import JobMessage, SqliteQueue
from featherweight.testing import MemoryQueue
from featherweight.worker import JobWorker


class In(BaseModel):
    text: str


class Out(BaseModel):
    done: str


class Ask(Job):
    """One agent step."""

    name = "ask"
    version = "1"
    input_model = In
    output_model = Out

    async def run(self, ctx: JobContext, input: In) -> Out:
        result = await ctx.run(Echo, EchoInput(text=input.text))
        return Out(done=result.output.echoed if result.output else f"failed: {result.error}")


class Held(Job):
    """Waits until the test lets it go."""

    name = "held"
    version = "1"
    input_model = In
    output_model = Out
    reached: asyncio.Event
    release: asyncio.Event
    started = 0

    async def run(self, ctx: JobContext, input: In) -> Out:
        Held.started += 1
        Held.reached.set()
        await Held.release.wait()
        return Out(done=input.text)


@pytest.fixture(autouse=True)
def fresh():
    Held.started = 0
    Held.reached, Held.release = asyncio.Event(), asyncio.Event()


@pytest.fixture(params=["memory", "sqlite"])
def kind(request):
    return request.param


def make_queue(kind: str, db, lease: float = 30.0, max_deliveries: int = 20):
    if kind == "memory":
        return MemoryQueue(lease=lease, nack_delay=0.05)
    with settings(queue_lease=lease, queue_nack_delay=0.05, queue_max_deliveries=max_deliveries):
        return SqliteQueue(db)


@pytest.fixture
def queue(kind, db):
    return make_queue(kind, db)


@pytest.fixture
def short_queue(kind, db):
    """A queue whose messages come back soon when they are left alone."""
    return make_queue(kind, db, lease=0.4)


class Calls:
    """What was asked of the queue."""

    def __init__(self, queue, monkeypatch):
        self.acked = 0
        self.nacked = 0
        ack, nack = queue.ack, queue.nack

        async def counted_ack(delivery):
            self.acked += 1
            await ack(delivery)

        async def counted_nack(delivery):
            self.nacked += 1
            await nack(delivery)

        monkeypatch.setattr(queue, "ack", counted_ack)
        monkeypatch.setattr(queue, "nack", counted_nack)


def breaks(monkeypatch, target, name, *, times=1, when=None, after=False, error=OSError):
    """`target.name` raises, `times` times, for the calls that `when` picks. `after`: the call goes through first, and then raises,
    as a commit whose answer was lost does. Returns the list of the errors raised."""
    real = getattr(target, name)
    raised: list[BaseException] = []

    async def broken(*args, **kwargs):
        if len(raised) >= times or (when is not None and not when(*args, **kwargs)):
            return await real(*args, **kwargs)
        if after:
            await real(*args, **kwargs)
        raised.append(error(f"{name} failed"))
        raise raised[-1]

    monkeypatch.setattr(target, name, broken)
    return raised


def model() -> Reactive:
    def answer(user_text, call_number):
        return structured_reply("EchoOutput", {"echoed": json.loads(user_text)["text"]})

    return Reactive(respond=answer, delay_s=0)


def worker(db, queue, jobs=(Ask, Held), fake=None, lease=None, observers=(), **kwargs) -> JobWorker:
    runner = runner_with(db, fake or model(), max_attempts=3, observers=observers)
    with settings(**({"job_lease": lease} if lease else {}), worker_cancel_poll=0.05, worker_receive_timeout=0.05):
        return JobWorker(db, queue, runner, list(jobs), **kwargs)


class Running:
    def __init__(self, w: JobWorker, grace: float = 0.05):
        self.worker, self.grace = w, grace

    async def __aenter__(self):
        self.task = asyncio.create_task(self.worker.run())
        return self.worker

    async def __aexit__(self, *exc):
        await asyncio.wait_for(self.worker.stop(grace=self.grace), timeout=5)
        await asyncio.wait_for(self.task, timeout=5)


async def submit(db, queue, job=Ask, text="hi") -> str:
    job_input = In(text=text)
    job_id = await db.create_job(job.name, job_hash=job.job_hash(), input_hash=input_hash(job_input))
    await queue.enqueue(JobMessage(job_id=job_id, job_name=job.name, input=job_input.model_dump(mode="json")))
    return job_id


async def until(condition, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not await condition():
            await asyncio.sleep(0.02)


async def events(db, job_id):
    return [e.type for e in await db.list_job_events(job_id)]


async def final(db, job_id):
    """The job once it has ended. It waits on the events, so that it does not take a `get_job` that a test breaks."""

    async def ended():
        return any(e in FINAL_EVENTS for e in await events(db, job_id))

    await until(ended)
    return await db.get_job(job_id)


async def statuses(db, job_id):
    return [row.status for row in await db.list_attempts(job_id=job_id)]


async def gone(queue) -> bool:
    return await queue.receive(0.6) is None


# an error while the message is handled


@pytest.mark.parametrize(
    ("method", "after"),
    [("start_job", True), ("get_job", False)],
    ids=["the take committed and raised", "the read after the take"],
)
async def test_an_error_after_the_job_was_taken_puts_it_back_and_it_runs_again(db, queue, monkeypatch, method, after):
    job_id = await submit(db, queue)
    reads = []

    def second_read(*args):  # `get_job`: the first is before the take, the second after it
        reads.append(args)
        return len(reads) == 2

    raised = breaks(monkeypatch, db, method, after=after, when=second_read if method == "get_job" else None)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert raised and row.status is Status.SUCCESS
    assert await events(db, job_id) == ["queued", "running", "queued", "running", "succeeded"]


async def test_an_error_before_the_job_is_taken_gives_the_message_back_and_the_job_runs(db, queue, monkeypatch):
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "get_job")
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and calls.nacked == 1
    assert await events(db, job_id) == ["queued", "running", "succeeded"]


async def test_a_database_that_is_away_after_the_take_leaves_the_message_alone_and_the_job_is_taken_over(
    db, short_queue, monkeypatch, caplog
):
    queue = short_queue
    job_id = await submit(db, queue)
    taken = breaks(monkeypatch, db, "start_job", after=True)
    breaks(monkeypatch, db, "get_job", when=lambda *_: bool(taken))  # and the job cannot be read either
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue, lease=0.2)):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and calls.nacked == 0, "the message was left alone: its lease brought it back"
    assert "lost" in await events(db, job_id)
    assert "job_not_put_back" in caplog.text


@pytest.mark.parametrize(
    ("committed", "second"), [(False, "lost"), (True, "queued")], ids=["the write fails", "committed and raised"]
)
async def test_a_job_that_cannot_be_put_back_keeps_its_message_and_is_never_failed(
    db, short_queue, monkeypatch, committed, second
):
    queue = short_queue
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "start_attempt")
    breaks(monkeypatch, db, "set_job_status", after=committed, when=lambda _, status, **__: status is Status.INIT)
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue, lease=0.2)):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and calls.nacked == 0
    assert await events(db, job_id) == ["queued", "running", second, "running", "succeeded"]
    assert await statuses(db, job_id) == [Status.CANCELLED, Status.SUCCESS], "the first attempt is not left unfinished"


# an error of the run log while the job runs


@pytest.mark.parametrize(
    ("method", "after", "when"),
    [
        ("job_has_other_identity", False, None),
        ("create_attempt", False, None),
        ("create_attempt", True, None),
        ("start_attempt", False, None),
        ("finish_attempt", False, None),
        ("owns_job", False, None),
        ("set_job_status", False, lambda _, status, **__: status is Status.SUCCESS),
    ],
    ids=[
        "identity check",
        "create attempt",
        "create attempt, committed",
        "start attempt",
        "finish attempt",
        "before the result",
        "the final status",
    ],
)
async def test_a_run_log_error_during_a_run_gives_the_job_back_and_never_fails_it(
    db, queue, monkeypatch, method, after, when
):
    job_id = await submit(db, queue)
    raised = breaks(monkeypatch, db, method, after=after, when=when)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert raised and row.status is Status.SUCCESS
    assert await events(db, job_id) == ["queued", "running", "queued", "running", "succeeded"]
    attempts = await statuses(db, job_id)
    assert attempts[-1] is Status.SUCCESS
    assert set(attempts[:-1]) <= {Status.SUCCESS, Status.CANCELLED}, "none is left unfinished, and none failed"


async def test_a_final_status_that_committed_and_raised_is_left_and_the_message_is_acknowledged_later(
    db, short_queue, monkeypatch
):
    queue = short_queue
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "set_job_status", after=True, when=lambda _, status, **__: status is Status.SUCCESS)
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue)):
        await until(lambda: _is(calls.acked == 1))
    assert calls.nacked == 0 and (await db.get_job(job_id)).status is Status.SUCCESS
    assert await events(db, job_id) == ["queued", "running", "succeeded"]


async def _is(value):
    return value


async def test_a_job_that_another_worker_has_is_not_put_back(db, queue, monkeypatch):
    job_id = await submit(db, queue)
    calls = Calls(queue, monkeypatch)
    tried = asyncio.Event()

    async def stolen(attempt_id):
        row = await db.get_job(job_id)
        assert row is not None
        await db.conn.execute("UPDATE jobs SET worker_id = 'other' WHERE job_id = ?", (job_id,))
        await db.conn.commit()
        tried.set()
        raise OSError("and the run log fails")

    monkeypatch.setattr(db, "start_attempt", stolen)
    w = worker(db, queue)
    async with Running(w):
        await asyncio.wait_for(tried.wait(), timeout=5)
        await until(lambda: _is(not w._tasks))
    row = await db.get_job(job_id)
    assert row is not None and (row.status, row.worker_id) == (Status.RUNNING, "other")
    assert (calls.acked, calls.nacked) == (0, 0)


class Child(Echo):
    name: str = "child"


class Parent(Echo):
    name: str = "parent"
    subagents: list = [Child]
    model: ModelSettings = Echo().model


async def test_a_run_log_error_in_a_launched_agent_is_not_a_failed_attempt_of_its_parent(db, queue, monkeypatch):
    class Launches(Ask):
        name = "launches"

        async def run(self, ctx: JobContext, input: In) -> Out:
            result = await ctx.run(Parent, EchoInput(text=input.text))
            assert result.output is not None
            return Out(done=result.output.echoed or "")

    def answer(user_text, call_number):
        if "child-input" in user_text:
            return structured_reply("EchoOutput", {"echoed": "child"})
        if call_number % 2 == 1:
            return tool_reply("launch_agent", {"agent_name": "child", "input_json": '{"text": "child-input"}'}, "c1")
        return structured_reply("EchoOutput", {"echoed": "done"})

    job_id = await submit(db, queue, Launches)
    breaks(monkeypatch, db, "create_attempt", when=lambda record: record.depth == 2)
    async with Running(worker(db, queue, [Launches], fake=Reactive(respond=answer, delay_s=0))):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and row.executions == 2, "the job was given back, not retried as an attempt"
    assert Status.FAILED not in await statuses(db, job_id)
    assert (await statuses(db, job_id))[0] is Status.CANCELLED, (
        "the parent's attempt was closed when the job was given back"
    )


@pytest.mark.parametrize("wrap", ["from", "group"])
async def test_a_job_that_wraps_a_run_log_error_does_not_make_it_its_own(db, queue, monkeypatch, wrap):
    class Wraps(Ask):
        name = "wraps"

        async def run(self, ctx: JobContext, input: In) -> Out:
            if wrap == "group":
                async with asyncio.TaskGroup() as group:
                    task = group.create_task(ctx.run(Echo, EchoInput(text=input.text)))
                task.result()
            else:
                try:
                    await ctx.run(Echo, EchoInput(text=input.text))
                except OSError as exc:
                    raise RuntimeError("the step failed") from exc
            return Out(done="ok")

    job_id = await submit(db, queue, Wraps)
    breaks(monkeypatch, db, "start_attempt")
    async with Running(worker(db, queue, [Wraps])):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and row.executions == 2


@pytest.mark.parametrize("what", ["its own call to the database", "its own error after it caught one", "a refusal"])
async def test_an_error_that_is_not_of_a_run_log_call_of_ours_fails_the_job(db, queue, monkeypatch, what):
    class Fails(Ask):
        name = "fails"

        async def run(self, ctx: JobContext, input: In) -> Out:
            if what == "its own call to the database":
                await ctx.runner.db.get_attempt("x")  # the job's code calls it, so an error is the job's
            elif what == "its own error after it caught one":
                try:
                    await ctx.run(Echo, EchoInput(text=input.text))
                except OSError:
                    pass
                raise OSError("something else")
            else:
                await ctx.run(Echo, EchoInput(text=input.text))
            return Out(done="ok")

    job_id = await submit(db, queue, Fails)
    if what == "its own call to the database":
        breaks(monkeypatch, db, "get_attempt")
    else:  # `LookupError` is an answer of the `Database` contract, and not a run log that fails
        breaks(monkeypatch, db, "start_attempt", error=LookupError if what == "a refusal" else OSError)
    async with Running(worker(db, queue, [Fails])):
        row = await final(db, job_id)
    assert row.status is Status.FAILED and row.executions == 1


async def test_run_raises_the_error_of_the_run_log_as_it_is(db, monkeypatch):
    raised = breaks(monkeypatch, db, "start_attempt")
    with pytest.raises(OSError) as caught:
        await runner_with(db, model()).run(Echo, EchoInput(text="a"))
    assert caught.value is raised[0] and type(caught.value) is OSError and is_run_log_error(caught.value)


async def test_run_job_still_fails_a_job_whose_run_log_failed(db, monkeypatch):
    breaks(monkeypatch, db, "start_attempt")
    outcome = await run_job(runner_with(db, model()), Ask, In(text="a"))
    assert outcome.status is Status.FAILED and outcome.error == "OSError: start_attempt failed"


async def test_the_observers_hear_the_end_of_a_job_that_is_given_back(db, queue, monkeypatch):
    ends = []

    class Hears(Observer):
        def job(self, start):
            class Scope:
                async def __aenter__(inner):
                    return inner

                async def __aexit__(inner, *exc):
                    return None

                async def finish(inner, end):
                    ends.append((end.status, end.error_type))

            return Scope()

    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "start_attempt")
    async with Running(worker(db, queue, observers=[Hears()])):
        await final(db, job_id)
    assert ends == [(Status.FAILED, "OSError"), (Status.SUCCESS, None)]


# the cleanup of a job that stops


async def test_a_shutdown_that_cannot_put_the_job_back_leaves_the_message_alone(db, queue, monkeypatch):
    job_id = await submit(db, queue, Held)
    calls = Calls(queue, monkeypatch)
    breaks(monkeypatch, db, "set_job_status")
    async with Running(worker(db, queue)):
        await asyncio.wait_for(Held.reached.wait(), timeout=5)
    assert (calls.acked, calls.nacked) == (0, 0)
    assert (await db.get_job(job_id)).status is Status.RUNNING


async def test_a_cancel_whose_status_cannot_be_written_gives_the_job_back_and_is_cancelled_later(
    db, queue, monkeypatch
):
    job_id = await submit(db, queue, Held)
    breaks(monkeypatch, db, "set_job_status", when=lambda _, status, **__: status is Status.CANCELLED)
    async with Running(worker(db, queue)):
        await asyncio.wait_for(Held.reached.wait(), timeout=5)
        assert await db.request_job_cancel(job_id)
        row = await final(db, job_id)
    assert row.status is Status.CANCELLED and Held.started == 1, "it did not run again"


async def test_attempts_that_cannot_be_closed_are_logged_and_the_job_goes_on(db, queue, monkeypatch, caplog):
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "start_attempt")
    breaks(monkeypatch, db, "finish_attempt", when=lambda _, end: end.status is Status.CANCELLED)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and "attempt_not_closed" in caplog.text


# a queue that fails


async def test_a_receive_that_fails_is_logged_and_the_worker_asks_again(db, queue, monkeypatch, caplog):
    job_id = await submit(db, queue)
    raised = breaks(monkeypatch, queue, "receive", times=3)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert len(raised) == 3 and row.status is Status.SUCCESS and "worker_receive_failed" in caplog.text


async def test_a_worker_whose_queue_does_not_answer_waits_and_can_be_stopped(db, queue, monkeypatch):
    raised = breaks(monkeypatch, queue, "receive", times=1000)
    with settings(worker_receive_timeout=30):
        w = JobWorker(db, queue, runner_with(db, model()), [Ask])
    task = asyncio.create_task(w.run())
    await asyncio.sleep(0.2)
    assert len(raised) == 1, "it waits before it asks again"
    await asyncio.wait_for(w.stop(), timeout=2)
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.parametrize("after", [False, True], ids=["before", "committed"])
async def test_an_ack_that_fails_is_logged_and_the_worker_goes_on(db, short_queue, monkeypatch, caplog, after):
    queue = short_queue
    first = await submit(db, queue)
    raised = breaks(monkeypatch, queue, "ack", after=after)
    w = worker(db, queue, concurrency=1)
    async with Running(w):
        await final(db, first)
        second = await submit(db, queue, text="b")
        assert (await final(db, second)).status is Status.SUCCESS
        await asyncio.sleep(0.8)  # the first message comes back, if it was not removed, and is acknowledged
    assert raised and "worker_ack_failed" in caplog.text and await gone(queue)


async def test_an_ack_that_fails_while_the_message_is_handled_gives_nothing_back(db, short_queue, monkeypatch):
    queue = short_queue
    job_id = await submit(db, queue)
    await db.set_job_status(job_id, Status.CANCELLED)
    breaks(monkeypatch, queue, "ack")
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue)):
        await until(lambda: _is(calls.acked == 2))  # it came back by its lease
    assert calls.nacked == 0 and await gone(queue)


async def test_a_nack_that_fails_is_logged_and_the_worker_goes_on(db, short_queue, monkeypatch, caplog):
    queue = short_queue
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "get_job")
    breaks(monkeypatch, queue, "nack")
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert row.status is Status.SUCCESS and "worker_nack_failed" in caplog.text


async def test_a_nack_that_fails_at_a_shutdown_leaves_the_job_queued(db, queue, monkeypatch, caplog):
    job_id = await submit(db, queue, Held)
    breaks(monkeypatch, queue, "nack")
    async with Running(worker(db, queue)):
        await asyncio.wait_for(Held.reached.wait(), timeout=5)
    assert (await db.get_job(job_id)).status is Status.INIT and "worker_nack_failed" in caplog.text


# a task is cancelled once


async def test_a_job_that_is_being_cancelled_is_not_cancelled_again_while_it_writes_its_end(db, queue, monkeypatch):
    job_id = await submit(db, queue, Held)
    real = db.set_job_status

    async def slow(job_id, status, **kwargs):
        if status is Status.CANCELLED:
            await asyncio.sleep(0.4)  # several polls, which still see `cancel_requested`
        await real(job_id, status, **kwargs)

    monkeypatch.setattr(db, "set_job_status", slow)
    w = worker(db, queue)
    async with Running(w):
        await asyncio.wait_for(Held.reached.wait(), timeout=5)
        assert await db.request_job_cancel(job_id)
        assert (await final(db, job_id)).status is Status.CANCELLED
    assert await gone(queue)


async def test_a_shutdown_does_not_cancel_a_job_that_is_writing_its_cancel(db, queue, monkeypatch):
    job_id = await submit(db, queue, Held)
    real, writing = db.set_job_status, asyncio.Event()

    async def slow(job_id, status, **kwargs):
        writing.set()
        await asyncio.sleep(0.3)
        await real(job_id, status, **kwargs)

    monkeypatch.setattr(db, "set_job_status", slow)
    w = worker(db, queue)
    async with Running(w, grace=0):
        await asyncio.wait_for(Held.reached.wait(), timeout=5)
        assert w.cancel(job_id) and w.cancel(job_id)
        await asyncio.wait_for(writing.wait(), timeout=5)
    assert (await db.get_job(job_id)).status is Status.CANCELLED


# a takeover, and a job that the queue gave up on


async def lost_job(db, job=Held, text="hi") -> str:
    """A job that a worker took and then died: `RUNNING`, its lease over, with an attempt that was never finished."""
    job_id = await db.create_job(job.name, job_hash=job.job_hash(), input_hash=input_hash(In(text=text)))
    assert await db.start_job(job_id, worker_id="dead", lease=0.01)
    digest = text_hash("x")
    await db.create_attempt(
        AttemptRecord(
            attempt_id=f"left-{job_id}",
            run_id="r",
            attempt=1,
            job_id=job_id,
            agent_name="echo",
            agent_version="1",
            agent_hash=digest,
            system_prompt_hash=digest,
            tools_hash=digest,
            provider="fake",
            model_name="m",
            reasoning="-",
            settings={},
            input_hash=digest,
        )
    )
    await db.start_attempt(f"left-{job_id}")
    await asyncio.sleep(0.05)
    return job_id


async def enqueue(queue, job_id, job=Held, text="hi"):
    await queue.enqueue(JobMessage(job_id=job_id, job_name=job.name, input={"text": text}))


async def test_a_takeover_closes_the_attempts_of_the_lost_execution(db, queue):
    job_id = await lost_job(db)
    await enqueue(queue, job_id)
    Held.release.set()
    async with Running(worker(db, queue)):
        assert (await final(db, job_id)).status is Status.SUCCESS
    assert await statuses(db, job_id) == [Status.CANCELLED]


async def test_a_takeover_of_a_job_asked_to_cancel_does_not_run_it(db, queue):
    job_id = await lost_job(db)
    assert await db.request_job_cancel(job_id)
    await enqueue(queue, job_id)
    with_slow_poll = worker(db, queue)
    with_slow_poll.cancel_poll = 60  # only the takeover can stop it
    async with Running(with_slow_poll):
        row = await final(db, job_id)
    assert row.status is Status.CANCELLED and Held.started == 0
    assert await statuses(db, job_id) == [Status.CANCELLED] and await gone(queue)


async def test_a_takeover_whose_cancel_cannot_be_written_gives_the_job_back(db, queue, monkeypatch):
    job_id = await lost_job(db)
    assert await db.request_job_cancel(job_id)
    await enqueue(queue, job_id)
    breaks(monkeypatch, db, "set_job_status", when=lambda _, status, **__: status is Status.CANCELLED)
    async with Running(worker(db, queue)):
        row = await final(db, job_id)
    assert row.status is Status.CANCELLED and Held.started == 0 and await gone(queue)


async def test_client_fail_closes_the_attempts_that_were_left(db, monkeypatch, caplog):
    client = JobClient(db, MemoryQueue())
    job_id = await lost_job(db)
    assert await client.fail(job_id)
    assert await statuses(db, job_id) == [Status.CANCELLED]
    other = await lost_job(db, text="b")
    breaks(monkeypatch, db, "list_attempts")
    assert await client.fail(other), "the job is failed even when its attempts cannot be closed"
    assert "attempts_not_closed" in caplog.text


async def test_a_job_that_the_sqlite_queue_gives_up_on_has_its_attempts_closed(db, caplog):
    queue = make_queue("sqlite", db, max_deliveries=1)
    job_id = await lost_job(db)
    await enqueue(queue, job_id)
    delivery = await queue.receive(1.0)
    assert delivery is not None
    with caplog.at_level(logging.WARNING, logger="featherweight"):
        await queue.nack(delivery)
    assert (await db.get_job(job_id)).status is Status.FAILED
    assert await statuses(db, job_id) == [Status.CANCELLED]
