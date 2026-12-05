"""What a job's context gives, and from where it starts runs (docs/specs/submitted-jobs.md#what-a-jobs-context-gives). Fake
models only."""

import asyncio
import threading

import pytest
from fakes import Echo, EchoInput, Reactive, Scripted, Streams, respond, runner_with, structured_reply, use_model
from pydantic import BaseModel
from test_streaming import Chat, collect, say

from featherweight.jobs import JobContext, job, run_job
from featherweight.models import Status
from featherweight.testing import MemoryResultStore

ECHO = EchoInput(text="a")


def echoed():
    return structured_reply("EchoOutput", {"echoed": "a"})


class Done(BaseModel):
    pass


def a_job(body, name: str = "pipe"):
    """A job class whose work is `await body(ctx)`."""

    @job(name=name)
    async def work(ctx: JobContext, input: Done) -> Done:
        await body(ctx)
        return Done()

    return work


async def run_body(runner, body, name: str = "pipe"):
    outcome = await run_job(runner, a_job(body, name), Done())
    assert outcome.status == Status.SUCCESS, outcome.error
    return outcome


async def refused(ctx: JobContext, match: str) -> None:
    """`run`, `run_many` and `stream` of this context raise `RuntimeError`."""
    with pytest.raises(RuntimeError, match=match):
        await ctx.run(Echo, ECHO)
    with pytest.raises(RuntimeError, match=match):
        await ctx.run_many(Echo, [ECHO])
    with pytest.raises(RuntimeError, match=match):
        ctx.stream(Chat, say("hi"))


# what it gives


async def test_a_context_gives_the_database_and_the_results_and_not_the_runner(db):
    results = MemoryResultStore()
    runner = runner_with(db, Scripted(script=[]), results=results)
    ctx = JobContext(runner=runner, job_id="j")

    assert ctx.metadata_store is db and ctx.results is results
    assert not hasattr(ctx, "runner") and not hasattr(ctx, "aclose")
    for name in ("metadata_store", "results"):  # properties: they cannot be replaced
        with pytest.raises((AttributeError, ValueError)):
            setattr(ctx, name, None)
    assert JobContext(runner=runner_with(db, Scripted(script=[]), results=None), job_id="j").results is None
    with pytest.raises(TypeError, match="AgentRunner"):
        JobContext(runner=db, job_id="j")


class Reader(BaseModel):
    user_id: str


async def test_a_stream_of_the_context_is_a_run_in_the_job_with_its_identity_and_is_not_reused(db):
    runner = runner_with(db, Streams(turns=[["one"], ["two"]]), identity_type=Reader, results=MemoryResultStore())

    async def body(ctx):
        await collect(ctx.stream(Chat, say("hi")))

    first = await run_job(runner, a_job(body), Done(), identity=Reader(user_id="a"), resumable=True)
    again = await run_job(runner, a_job(body), Done(), identity=Reader(user_id="a"), resume_from=first.job_id)

    assert (first.status, again.status) == (Status.SUCCESS, Status.SUCCESS)
    for job_id in (first.job_id, again.job_id):
        (row,) = await db.list_attempts(job_id=job_id)
        assert (row.agent_name, row.group_id, row.reused_from_attempt_id) == ("chat", None, None)
        assert row.identity_hash is not None


async def test_cancel_stops_a_streaming_run_of_the_runner_and_background_message_is_the_runners(db, monkeypatch):
    runner = runner_with(db, Scripted(script=[]))
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(runner, "cancel", lambda run_id: asked.append(("cancel", run_id)) or True)

    async def message(job_id):
        asked.append(("message", job_id))
        return "the message"

    monkeypatch.setattr(runner, "background_message", message)
    ctx = JobContext(runner=runner, job_id="j")

    assert ctx.cancel("some-run") is True
    assert await ctx.background_message("some-job") == "the message"
    assert asked == [("cancel", "some-run"), ("message", "some-job")]


# a context that is kept and used later


@pytest.mark.parametrize("ending", ["success", "failure", "cancelled"])
async def test_a_context_starts_nothing_once_its_execution_is_over(db, ending):
    runner = runner_with(db, Scripted(script=[]))
    kept: list[JobContext] = []
    started = asyncio.Event()

    async def body(ctx):
        kept.append(ctx)
        started.set()
        if ending == "failure":
            raise ValueError("boom")
        if ending == "cancelled":
            await asyncio.sleep(60)

    running = asyncio.create_task(run_job(runner, a_job(body), Done()))
    await started.wait()
    if ending == "cancelled":
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        await running

    await refused(kept[0], "is over")
    assert await db.list_attempts() == []
    assert kept[0].metadata_store is db  # what starts no run is not guarded
    assert kept[0].cancel("no-such-run") is False


async def test_a_context_used_in_another_job_that_runs_at_the_same_time_is_refused(db):
    runner = runner_with(db, Scripted(script=[]))
    kept: list[JobContext] = []
    here, done = asyncio.Event(), asyncio.Event()

    async def owner(ctx):
        kept.append(ctx)
        here.set()
        await done.wait()

    async def other(ctx):
        await here.wait()
        await refused(kept[0], "runs inside that job")
        done.set()

    await asyncio.gather(run_body(runner, owner, "owner"), run_body(runner, other, "other"))

    assert await db.list_attempts() == []


async def test_a_context_used_from_code_in_no_job_is_refused_while_its_job_runs(db):
    runner = runner_with(db, Scripted(script=[]))
    kept: list[JobContext] = []
    here, done = asyncio.Event(), asyncio.Event()

    async def owner(ctx):
        kept.append(ctx)
        here.set()
        await done.wait()

    running = asyncio.create_task(run_body(runner, owner))
    await here.wait()
    try:
        await refused(kept[0], "runs inside that job")
    finally:
        done.set()
        await running


@pytest.mark.parametrize("when", ["after the job", "in another job"])
async def test_a_stream_made_in_a_job_whose_loop_starts_later_is_refused_before_anything_is_written(db, when):
    runner = runner_with(db, Scripted(script=[]))
    use_model(Streams(turns=[["never"]]))
    made = []

    async def body(ctx):
        made.append(ctx.stream(Chat, say("hi")))

    await run_body(runner, body)

    async def read(_ctx=None):
        with pytest.raises(RuntimeError, match="is over"):
            async for _ in made[0]:
                pass

    if when == "after the job":
        await read()
    else:
        await run_body(runner, read, "later")
    assert await db.list_attempts() == []


async def test_a_stream_whose_loop_starts_outside_the_job_while_it_runs_is_refused(db):
    runner = runner_with(db, Scripted(script=[]))
    use_model(Streams(turns=[["never"]]))
    made = []
    here, done = asyncio.Event(), asyncio.Event()

    async def body(ctx):
        made.append(ctx.stream(Chat, say("hi")))
        here.set()
        await done.wait()

    running = asyncio.create_task(run_body(runner, body))
    await here.wait()
    try:
        with pytest.raises(RuntimeError, match="runs inside that job"):
            async for _ in made[0]:
                pass
    finally:
        done.set()
        await running
    assert await db.list_attempts() == []


async def test_the_tasks_and_threads_that_a_job_starts_are_inside_it(db):
    runner = runner_with(db, Scripted(script=[echoed(), echoed()]))

    async def body(ctx):
        await asyncio.create_task(ctx.run(Echo, ECHO))
        async with asyncio.TaskGroup() as group:
            group.create_task(ctx.run(Echo, ECHO))
        await asyncio.to_thread(ctx.stream, Chat, say("hi"))  # the check is made at the call, here in a thread

    outcome = await run_body(runner, body)

    assert [r.job_id for r in await db.list_attempts()] == [outcome.job_id] * 2


async def test_a_thread_that_the_application_starts_itself_is_not_inside_the_job(db):
    runner = runner_with(db, Scripted(script=[]))
    raised: list[BaseException] = []

    async def body(ctx):
        def in_a_thread():
            try:
                ctx.stream(Chat, say("hi"))
            except RuntimeError as exc:
                raised.append(exc)

        thread = threading.Thread(target=in_a_thread)  # it does not carry the job's context variable
        thread.start()
        thread.join()

    await run_body(runner, body)

    assert [str(exc).endswith("from code that runs inside that job") for exc in raised] == [True]


async def test_a_run_that_is_going_on_when_the_job_ends_carries_on(db):
    runner = runner_with(db, Reactive(respond=respond, delay_s=0.2))
    left: list[asyncio.Task] = []

    async def body(ctx):
        left.append(asyncio.create_task(ctx.run(Echo, EchoInput(text="ok-1"))))
        await asyncio.sleep(0.05)  # the run has started

    outcome = await run_body(runner, body)
    assert not left[0].done()
    result = await left[0]

    assert result.status == Status.SUCCESS
    assert [(r.job_id, r.status) for r in await db.list_attempts()] == [(outcome.job_id, Status.SUCCESS)]


async def test_a_context_built_by_hand_works_and_is_refused_only_in_a_job_that_is_not_its_own(db):
    runner = runner_with(db, Scripted(script=[echoed(), echoed()]))
    job_id = await db.create_job("by-hand")
    by_hand = JobContext(runner=runner, job_id=job_id)

    assert (await by_hand.run(Echo, ECHO)).status == Status.SUCCESS  # in no job: a test, say

    async def other(ctx):
        await refused(by_hand, "runs inside that job")
        own = JobContext(runner=runner, job_id=ctx.job_id)  # made by hand for the job it is used in
        assert (await own.run(Echo, ECHO)).status == Status.SUCCESS

    await run_body(runner, other)
