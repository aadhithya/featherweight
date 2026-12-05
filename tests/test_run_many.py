"""`run_many` leaves no run going: when one of its runs raises, or its caller is cancelled. Fake models only; the database errors
are injected."""

import asyncio
import json
from typing import Any

import pytest
import pytest_asyncio
from fakes import Echo, EchoInput, EchoOutput, Reactive, runner_with, structured_reply, tool_reply, use_model
from langchain_core.messages import HumanMessage
from pydantic import BaseModel
from test_background_jobs import CHILD_ARGS, Parent, ParentInput

from featherweight.fingerprint import input_hash, output_hash
from featherweight.jobs import Job, JobContext, run_job
from featherweight.models import Status
from featherweight.testing import MemoryResultStore

BROKEN_OUTPUT = output_hash(EchoOutput(echoed="broken"))


@pytest_asyncio.fixture(autouse=True)
async def no_task_outlives_the_database(db):
    """A run that a failing test leaves going is cancelled while the database is open: the test fails instead of hanging."""
    before = asyncio.all_tasks()
    yield
    left = asyncio.all_tasks() - before - {asyncio.current_task()}
    for task in left:
        task.cancel()
    if left:
        await asyncio.wait(left, timeout=5)


class Gated(Reactive):
    """`held-*` inputs never get an answer. `broken` gets its answer once `wait_for` calls are held. Every other input is
    answered at once. `held` counts the calls that are waiting now, `asked` is every input the model was called with."""

    respond: Any = None
    wait_for: int = 2
    held: int = 0
    asked: list[str] = []

    def answer(self, text, messages):
        return structured_reply("EchoOutput", {"echoed": text})

    def is_held(self, text, messages) -> bool:
        return text.startswith("held")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        sent = json.loads([m for m in messages if isinstance(m, HumanMessage)][0].content)
        text = sent.get("text") or sent.get("task") or sent.get("topic")
        self.asked.append(text)
        if self.is_held(text, messages):
            self.held += 1
            try:
                await asyncio.Event().wait()
            finally:
                self.held -= 1
        if text == "broken":
            await until(lambda: self.held >= self.wait_for)
        self.respond = lambda *_: self.answer(text, messages)
        return self._reply(messages)


async def until(true) -> None:
    async with asyncio.timeout(10):
        while not true():
            await asyncio.sleep(0.01)


def inputs(*texts):
    return [EchoInput(text=t) for t in texts]


def fail_the_end_of_broken(db, monkeypatch, *, and_of_the_cancelled=False, after=None) -> list[Exception]:
    """The write of `broken`'s SUCCESS raises (once `after` is set, if given), and with `and_of_the_cancelled` every write of a
    CANCELLED too. Returns what was raised."""
    finish = db.finish_attempt
    raised: list[Exception] = []

    async def broken(attempt_id, end):
        if end.output_hash == BROKEN_OUTPUT and after is not None:
            await after.wait()
        if end.output_hash == BROKEN_OUTPUT or (and_of_the_cancelled and end.status == Status.CANCELLED):
            raised.append(OSError(f"database down {len(raised)}"))
            raise raised[-1]
        await finish(attempt_id, end)

    monkeypatch.setattr(db, "finish_attempt", broken)
    return raised


def set_after(target, name, monkeypatch, when=lambda *args: True) -> asyncio.Event:
    """An event that is set once a call of `target.name` that `when` picks has returned."""
    call, returned = getattr(target, name), asyncio.Event()

    async def watched(*args):
        await call(*args)
        if when(*args):
            returned.set()

    monkeypatch.setattr(target, name, watched)
    return returned


async def statuses(db, *texts) -> list[Status]:
    rows = {r.input_hash: r.status for r in await db.list_attempts()}
    return [rows[input_hash(EchoInput(text=t))] for t in texts]


async def test_a_run_that_raises_cancels_the_unfinished_runs_and_its_error_comes_out_as_it_is(db, monkeypatch):
    model = Gated()
    done = set_after(db, "finish_attempt", monkeypatch, lambda _, end: end.status == Status.SUCCESS)
    raised = fail_the_end_of_broken(db, monkeypatch, after=done)
    runner = runner_with(db, model)

    with pytest.raises(OSError) as error:
        await runner.run_many(Echo, inputs("done", "broken", "held-1", "held-2"))

    assert error.value is raised[0]  # the same object: not wrapped, and not in a group
    assert model.held == 0  # stopped by the time `run_many` raised, not later
    assert await statuses(db, "done", "held-1", "held-2") == [Status.SUCCESS, Status.CANCELLED, Status.CANCELLED]


async def test_a_run_that_waits_for_a_slot_never_calls_the_model(db, monkeypatch):
    model = Gated(wait_for=1)
    fail_the_end_of_broken(db, monkeypatch)
    runner = runner_with(db, model, max_concurrent=2)

    with pytest.raises(OSError):
        await runner.run_many(Echo, inputs("held-1", "broken", "held-2", "later"))
    await asyncio.sleep(0.1)

    assert sorted(model.asked) == ["broken", "held-1"]
    assert model.held == 0


async def test_in_a_job_the_runs_are_cancelled_and_the_next_job_reuses_the_finished_one(db, monkeypatch):
    class Many(Job):
        name = "many"
        version = "1"
        input_model = EchoInput
        output_model = EchoInput

        async def run(self, ctx: JobContext, input: BaseModel) -> BaseModel:
            await ctx.run_many(Echo, inputs("done", "broken", "held-1", "held-2"))
            return input

    model, results = Gated(), MemoryResultStore()
    done = set_after(results, "put", monkeypatch)
    raised = fail_the_end_of_broken(db, monkeypatch, after=done)
    runner = runner_with(db, model, results=results)

    outcome = await run_job(runner, Many, EchoInput(text="x"), resumable=True)

    assert (outcome.status, outcome.error) == (Status.FAILED, f"OSError: {raised[0]}")
    assert model.held == 0
    assert await statuses(db, "done", "held-1", "held-2") == [Status.SUCCESS, Status.CANCELLED, Status.CANCELLED]
    next_job = await db.create_job("many", resume_from=outcome.job_id)
    (reused,) = await JobContext(runner=runner, job_id=next_job).run_many(Echo, inputs("done"))
    assert reused.reused


async def test_the_first_error_is_raised_when_the_writes_of_the_cancelled_runs_fail_too(db, monkeypatch):
    model = Gated()
    raised = fail_the_end_of_broken(db, monkeypatch, and_of_the_cancelled=True)
    runner = runner_with(db, model)

    with pytest.raises(OSError) as error:
        await runner.run_many(Echo, inputs("broken", "held-1", "held-2"))

    assert len(raised) == 3  # the writes of both cancelled runs were tried, and failed
    assert error.value is raised[0]
    assert model.held == 0


@pytest.mark.parametrize("first", ["an error", "a cancel"])
async def test_a_cancel_while_the_runs_stop_does_not_cut_off_the_writes_of_their_end(db, monkeypatch, first):
    model = Gated()
    fail_the_end_of_broken(db, monkeypatch)
    finish = db.finish_attempt
    writing: list[str] = []
    let_write = asyncio.Event()

    async def slow(attempt_id, end):
        if end.status == Status.CANCELLED:
            writing.append(attempt_id)
            await let_write.wait()
        await finish(attempt_id, end)

    monkeypatch.setattr(db, "finish_attempt", slow)
    texts = ["held-1", "held-2"] + (["broken"] if first == "an error" else [])
    task = asyncio.create_task(runner_with(db, model).run_many(Echo, inputs(*texts)))
    if first == "a cancel":
        await until(lambda: model.held == 2)
        task.cancel()
    await until(lambda: len(writing) == 2)

    for _ in range(2):  # the caller gives up while the runs are writing their end
        task.cancel()
        await asyncio.sleep(0.05)
    assert not task.done()  # it waits for them
    let_write.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert await statuses(db, "held-1", "held-2") == [Status.CANCELLED, Status.CANCELLED]


async def test_cancelling_the_caller_cancels_the_runs(db, monkeypatch):
    model = Gated()
    done = set_after(db, "finish_attempt", monkeypatch, lambda _, end: end.status == Status.SUCCESS)
    task = asyncio.create_task(runner_with(db, model).run_many(Echo, inputs("done", "held-1", "held-2")))
    await until(lambda: model.held == 2 and done.is_set())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert model.held == 0
    assert await statuses(db, "done", "held-1", "held-2") == [Status.SUCCESS, Status.CANCELLED, Status.CANCELLED]


class StartsAChild(Gated):
    """The run of `held` starts a child in the background, and then both wait for an answer that never comes."""

    def answer(self, text, messages):
        if text == "held":
            return tool_reply("start_background", CHILD_ARGS, "t-start")
        return structured_reply("ParentOutput", {"answer": text})

    def is_held(self, text, messages) -> bool:
        return text == "x" or (text == "held" and len(messages) > 2)  # "x" is the child's topic


async def test_the_background_children_of_a_cancelled_run_are_cancelled(db, monkeypatch):
    model = StartsAChild(wait_for=2)  # the parent that is held, and its child
    use_model(model, "child")
    runner = runner_with(db, model, results=MemoryResultStore())
    finish = db.finish_attempt

    async def broken(attempt_id, end):
        if end.status == Status.SUCCESS:
            raise OSError("database down")
        await finish(attempt_id, end)

    monkeypatch.setattr(db, "finish_attempt", broken)

    with pytest.raises(OSError):
        await runner.run_many(Parent, [ParentInput(task="held"), ParentInput(task="broken")])

    assert model.held == 0
    (attempt,) = [row for row in await db.list_attempts() if row.agent_name == "child"]
    assert attempt.status == Status.CANCELLED
    assert (await db.get_job(attempt.job_id)).status == Status.CANCELLED
