"""Finishing a job: the write of its final status is retried, and a job in this process is never left unfinished by an error.
Fake models only; every database error is injected, and no pause between two tries is waited for (conftest.py)."""

import asyncio

import pytest
from fakes import Scripted, runner_with, use_model
from test_background_events import a_turn_that_started, children_done, customs, gates
from test_background_jobs import PARENT_INPUT, Parent, child_done, parent_done, start_child
from test_background_results import results_in
from test_worker_failures import (
    Ask,
    Calls,
    Held,
    In,
    Running,
    breaks,
    events,
    final,
    fresh,
    kind,
    model,
    queue,
    submit,
    until,
    worker,
)

from featherweight import jobs
from featherweight.background import BackgroundChildren, wait_for_child
from featherweight.db import JobLost, JobOwner, is_run_log_error
from featherweight.fingerprint import input_hash
from featherweight.jobs import FINAL_WRITE_TRIES, run_job, write_final_status
from featherweight.models import Status
from featherweight.testing import MemoryResultStore

__all__ = ["fresh", "gates", "kind", "queue"]  # the fixtures

PAUSE = 1234.5  # stands for the pause between two tries, so that a test can see it asked for


def writes_of(status):
    return lambda _, written, **__: written is status


def pauses(monkeypatch, then=None) -> list[float]:
    """The pauses between two tries, recorded and not waited for. `then` is awaited in each."""
    asked: list[float] = []
    real = asyncio.sleep

    async def sleep(delay, *args):
        if delay != PAUSE:
            return await real(delay, *args)
        asked.append(delay)
        if then is not None:
            await then()
        await real(0)

    monkeypatch.setattr(jobs, "FINAL_WRITE_PAUSE", PAUSE)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return asked


def attempts_to_write(monkeypatch, db, status) -> list[Status]:
    """Every call that writes `status`."""
    real, calls = db.set_job_status, []

    async def counted(job_id, written, **kwargs):
        if written is status:
            calls.append(written)
        await real(job_id, written, **kwargs)

    monkeypatch.setattr(db, "set_job_status", counted)
    return calls


class Failing(Ask):
    name = "failing"

    async def run(self, ctx, input):
        raise ValueError("no")


# in this process


@pytest.mark.parametrize(("job", "status"), [(Ask, Status.SUCCESS), (Failing, Status.FAILED)])
async def test_a_final_write_that_fails_once_is_tried_again(db, monkeypatch, job, status):
    asked = pauses(monkeypatch)
    raised = breaks(monkeypatch, db, "set_job_status", when=writes_of(status))
    outcome = await run_job(runner_with(db, model()), job, In(text="a"))
    assert raised and asked == [PAUSE] and outcome.status is status
    assert (await db.get_job(outcome.job_id)).status is status
    assert await events(db, outcome.job_id) == [
        "queued",
        "running",
        "succeeded" if status is Status.SUCCESS else "failed",
    ]


async def test_a_final_write_that_committed_and_raised_is_not_written_twice(db, monkeypatch):
    calls = attempts_to_write(monkeypatch, db, Status.SUCCESS)
    breaks(monkeypatch, db, "set_job_status", after=True, when=writes_of(Status.SUCCESS))
    outcome = await run_job(runner_with(db, model()), Ask, In(text="a"))
    assert outcome.status is Status.SUCCESS and len(calls) == 1, "the read found it written"
    assert await events(db, outcome.job_id) == ["queued", "running", "succeeded"]


async def test_a_read_that_fails_between_two_tries_uses_up_a_try_and_writes_nothing(db, monkeypatch):
    calls = attempts_to_write(monkeypatch, db, Status.SUCCESS)
    committed = breaks(monkeypatch, db, "set_job_status", after=True, when=writes_of(Status.SUCCESS))
    unread = breaks(monkeypatch, db, "get_job", when=lambda *_: bool(committed))
    outcome = await run_job(runner_with(db, model()), Ask, In(text="a"))
    assert unread and outcome.status is Status.SUCCESS and len(calls) == 1


async def test_a_cancelled_status_is_tried_again_too(db, monkeypatch):
    raised = breaks(monkeypatch, db, "set_job_status", times=2, when=writes_of(Status.CANCELLED))
    task = asyncio.create_task(run_job(runner_with(db, model()), Held, In(text="a")))
    await asyncio.wait_for(Held.reached.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (job_id,) = [row[0] for row in await (await db.conn.execute("SELECT job_id FROM jobs")).fetchall()]
    assert len(raised) == 2 and (await db.get_job(job_id)).status is Status.CANCELLED


async def started(db) -> tuple[str, JobOwner]:
    job_id = await db.create_job("ask", input_hash=input_hash(In(text="a")))
    assert await db.start_job(job_id, worker_id="w")
    return job_id, JobOwner(worker_id="w", executions=1)


async def test_a_job_that_another_has_is_lost_and_is_not_tried_again(db, monkeypatch):
    job_id, owner = await started(db)

    async def stolen():
        await db.conn.execute("UPDATE jobs SET worker_id = 'other' WHERE job_id = ?", (job_id,))
        await db.conn.commit()

    breaks(monkeypatch, db, "set_job_status")
    asked = pauses(monkeypatch, then=stolen)
    with pytest.raises(JobLost):
        await write_final_status(db, job_id, Status.SUCCESS, owner=owner)
    assert (await db.get_job(job_id)).status is Status.RUNNING and asked == [PAUSE]


async def test_a_job_that_another_finished_the_same_way_is_still_lost(db, monkeypatch):
    job_id, owner = await started(db)
    breaks(monkeypatch, db, "set_job_status")

    async def finished_by_another():
        await db.conn.execute("UPDATE jobs SET worker_id = 'other', status = 'SUCCESS' WHERE job_id = ?", (job_id,))
        await db.conn.commit()

    pauses(monkeypatch, then=finished_by_another)
    with pytest.raises(JobLost):
        await write_final_status(db, job_id, Status.SUCCESS, owner=owner)


@pytest.mark.parametrize("error", [LookupError, ValueError])
async def test_an_answer_of_the_database_is_not_tried_again(db, monkeypatch, error):
    job_id, owner = await started(db)
    raised = breaks(monkeypatch, db, "set_job_status", times=10, error=error)
    with pytest.raises(error):
        await write_final_status(db, job_id, Status.SUCCESS, owner=owner)
    assert len(raised) == 1


async def test_the_last_error_is_raised_and_marked_as_the_run_logs(db, monkeypatch):
    job_id, owner = await started(db)
    raised = breaks(monkeypatch, db, "set_job_status", times=10)
    with pytest.raises(OSError) as caught:
        await write_final_status(db, job_id, Status.SUCCESS, owner=owner)
    assert len(raised) == FINAL_WRITE_TRIES and caught.value is raised[-1] and is_run_log_error(caught.value)


async def test_cancels_during_the_pauses_do_not_cut_the_write_off(db, monkeypatch):
    job_id, owner = await started(db)
    breaks(monkeypatch, db, "set_job_status", times=2)
    paused, go = asyncio.Event(), asyncio.Event()

    async def hold():
        paused.set()
        await go.wait()

    pauses(monkeypatch, then=hold)
    task = asyncio.create_task(write_final_status(db, job_id, Status.SUCCESS, owner=owner))
    await asyncio.wait_for(paused.wait(), timeout=5)
    for _ in range(2):
        task.cancel()
        await asyncio.wait([task], timeout=0.01)
        assert not task.done()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await db.get_job(job_id)).status is Status.SUCCESS


# in this process: every try fails


@pytest.mark.parametrize(("job", "status"), [(Ask, Status.SUCCESS), (Failing, Status.FAILED)])
async def test_a_job_in_this_process_whose_end_cannot_be_written_is_failed_once_and_the_error_raised(
    db, monkeypatch, job, status
):
    raised = breaks(monkeypatch, db, "set_job_status", times=FINAL_WRITE_TRIES, when=writes_of(status))
    job_id = await db.create_job(job.name, input_hash=input_hash(In(text="a")))
    with pytest.raises(OSError) as caught:
        await run_job(runner_with(db, model()), job, In(text="a"), job_id=job_id)
    assert len(raised) == FINAL_WRITE_TRIES and caught.value is raised[-1]
    row = await db.get_job(job_id)
    assert (row.status, row.error_type) == (Status.FAILED, "OSError")


async def test_a_job_that_cannot_even_be_failed_is_logged_and_stays_running(db, monkeypatch, caplog):
    raised = breaks(monkeypatch, db, "set_job_status", times=100)
    job_id = await db.create_job("ask", input_hash=input_hash(In(text="a")))
    with pytest.raises(OSError) as caught:
        await run_job(runner_with(db, model()), Ask, In(text="a"), job_id=job_id)
    assert len(raised) == FINAL_WRITE_TRIES + 1, "`FAILED` is tried once"
    assert caught.value is raised[FINAL_WRITE_TRIES - 1]
    assert (await db.get_job(job_id)).status is Status.RUNNING and "job_left_unfinished" in caplog.text


@pytest.mark.parametrize(
    ("method", "after", "nth"),
    [("get_job", False, 1), ("get_job", False, 2), ("start_job", False, 1), ("start_job", True, 1)],
    ids=["the read after the start", "the read before the run", "the start", "the start committed and raised"],
)
async def test_an_error_before_a_job_in_this_process_runs_fails_it(db, monkeypatch, method, after, nth):
    job_id = await db.create_job("held", input_hash=input_hash(In(text="a")))
    seen = []

    def pick(*args, **kwargs):
        seen.append(args)
        return len(seen) == nth

    raised = breaks(monkeypatch, db, method, after=after, when=pick)
    with pytest.raises(OSError):
        await run_job(runner_with(db, model()), Held, In(text="a"), job_id=job_id)
    row = await db.get_job(job_id)
    assert raised and Held.started == 0
    assert (row.status, row.error_type) == (Status.FAILED, "OSError")


async def test_a_start_that_fails_leaves_the_job_of_another_alone(db, monkeypatch):
    job_id, _ = await started(db)
    breaks(monkeypatch, db, "start_job")
    with pytest.raises(OSError):
        await run_job(runner_with(db, model()), Ask, In(text="a"), job_id=job_id)
    row = await db.get_job(job_id)
    assert (row.status, row.worker_id) == (Status.RUNNING, "w")


# on a worker (MemoryQueue and SqliteQueue)


async def test_a_worker_tries_a_final_write_again_and_does_not_give_the_job_back(db, queue, monkeypatch):
    job_id = await submit(db, queue)
    raised = breaks(monkeypatch, db, "set_job_status", when=writes_of(Status.SUCCESS))
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue)):
        await until(lambda: _value(calls.acked == 1))
    assert raised and calls.nacked == 0
    assert await events(db, job_id) == ["queued", "running", "succeeded"]


async def _value(value):
    return value


@pytest.mark.parametrize(("job", "status"), [(Ask, Status.SUCCESS), (Failing, Status.FAILED)])
async def test_a_worker_gives_back_a_job_whose_end_cannot_be_written_and_never_fails_it_for_that(
    db, queue, monkeypatch, job, status
):
    job_id = await submit(db, queue, job)
    raised = breaks(monkeypatch, db, "set_job_status", times=FINAL_WRITE_TRIES, when=writes_of(status))
    calls = Calls(queue, monkeypatch)
    async with Running(worker(db, queue, [job])):
        row = await final(db, job_id)
    assert len(raised) == FINAL_WRITE_TRIES and calls.nacked == 1
    assert row.status is status and row.executions == 2
    assert await events(db, job_id) == ["queued", "running", "queued", "running", row_event(status)]


def row_event(status):
    return "succeeded" if status is Status.SUCCESS else "failed"


@pytest.mark.parametrize("how", ["cancel", "shutdown", "the run loop is cancelled"])
async def test_a_job_that_is_writing_its_end_is_not_cancelled_and_keeps_its_lease(db, queue, monkeypatch, how):
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "set_job_status", when=writes_of(Status.SUCCESS))
    calls = Calls(queue, monkeypatch)
    paused, go = asyncio.Event(), asyncio.Event()

    async def hold():
        paused.set()
        await go.wait()

    pauses(monkeypatch, then=hold)
    w = worker(db, queue, lease=0.2)
    task = asyncio.create_task(w.run())
    await asyncio.wait_for(paused.wait(), timeout=5)
    stop = None
    if how == "cancel":
        w.cancel(job_id)
    elif how == "shutdown":
        stop = asyncio.create_task(w.stop(grace=0))
    else:
        task.cancel()
    before = (await db.get_job(job_id)).lease_expires_at
    await asyncio.sleep(0.3)  # several heartbeats
    row = await db.get_job(job_id)
    assert row.status is Status.RUNNING and row.lease_expires_at > before, "the heartbeat renews it meanwhile"
    go.set()
    await until(lambda: _value(calls.acked == 1))
    if how == "cancel":
        stop = asyncio.create_task(w.stop())
    if stop is not None:
        await asyncio.wait_for(stop, timeout=5)
    await asyncio.wait_for(asyncio.wait([task]), timeout=5)
    assert calls.nacked == 0 and await events(db, job_id) == ["queued", "running", "succeeded"]


async def test_a_heartbeat_that_sees_a_job_written_but_not_yet_found_does_not_cancel_it(db, queue, monkeypatch):
    job_id = await submit(db, queue)
    breaks(monkeypatch, db, "set_job_status", after=True, when=writes_of(Status.SUCCESS))
    calls = Calls(queue, monkeypatch)

    async def hold():
        await asyncio.sleep(0.2)  # the heartbeat finds the job not `RUNNING`, and takes it for lost

    pauses(monkeypatch, then=hold)
    async with Running(worker(db, queue, lease=0.15)):
        await until(lambda: _value(calls.acked == 1))
    assert calls.nacked == 0 and (await db.get_job(job_id)).status is Status.SUCCESS


# a child that runs here is waited for by its record and by its task


@pytest.fixture
def results():
    return MemoryResultStore()


async def child_of(db, runner) -> str:
    (row,) = await (await db.conn.execute("SELECT job_id FROM jobs WHERE parent_attempt_id IS NOT NULL")).fetchall()
    return row[0]


async def test_a_run_that_waits_is_told_that_a_child_whose_record_cannot_be_finished_failed(db, results, monkeypatch):
    breaks(monkeypatch, db, "set_job_status", times=100)  # the parent has no job: every one is the child's
    use_model(Scripted(script=[child_done("found it")]), "child")
    model = Scripted(script=[start_child(), parent_done("early"), parent_done("told")])
    runner = runner_with(db, model, results=results)

    result = await asyncio.wait_for(runner.run(Parent, PARENT_INPUT), timeout=10)

    assert result.status == Status.SUCCESS and result.output.answer == "told"
    job_id = await child_of(db, runner)
    assert results_in(model.seen[-1]) == [f'<background_result job_id="{job_id}" agent="child" status="FAILED" />']
    assert (await db.get_job(job_id)).status is Status.RUNNING, "neither write went through"


async def test_a_child_that_cannot_be_read_before_it_runs_is_failed_and_its_parent_told(db, results, monkeypatch):
    model = Scripted(script=[start_child(), parent_done("early"), parent_done("told")])
    runner = runner_with(db, model, results=results)
    raised = breaks(monkeypatch, db, "get_job", when=lambda _: asyncio.current_task() in runner._background_tasks)

    result = await asyncio.wait_for(runner.run(Parent, PARENT_INPUT), timeout=10)

    assert raised and result.status == Status.SUCCESS
    (told,) = results_in(model.seen[-1])
    assert 'status="FAILED"' in told and 'error_type="OSError"' in told
    assert (await db.get_job(await child_of(db, runner))).status is Status.FAILED


async def test_a_stream_gets_background_finished_when_the_childs_record_cannot_be_finished(db, results, monkeypatch):
    breaks(monkeypatch, db, "set_job_status", times=100)
    runner, run, hold, reader, seen = await a_turn_that_started(db, results, "quick")
    await asyncio.wait_for(children_done(runner), timeout=10)

    async def announced():
        return len(customs(seen)) == 2

    await until(announced)
    hold.release.set()
    await asyncio.wait_for(reader, timeout=10)
    started, finished = customs(seen)
    assert finished.name == "background_finished"
    assert finished.value == {
        "job_id": started.value["job_id"],
        "agent": "quick",
        "status": "FAILED",
        "error_type": None,
    }


async def test_ending_the_wait_for_a_child_does_not_cancel_its_task(db):
    job_id, owner = await started(db)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())

    waiting = asyncio.create_task(wait_for_child(db, job_id, task))
    await asyncio.sleep(0.05)
    waiting.cancel()
    await asyncio.wait([waiting])
    assert not task.done()

    waiting = asyncio.create_task(wait_for_child(db, job_id, task))
    await asyncio.sleep(0.05)
    assert not waiting.done(), "neither its record nor its task has ended"
    await db.set_job_status(job_id, Status.SUCCESS, owner=owner)
    assert (await asyncio.wait_for(waiting, timeout=5)).status is Status.SUCCESS
    assert not task.done(), "the record ended the wait"
    release.set()
    await task


async def test_a_task_that_is_done_with_a_record_that_is_not_final_is_not_a_live_child(db, results):
    job_id, _ = await started(db)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    children = BackgroundChildren(db, results)
    children.add(job_id, task)
    assert await children.live() == 1 and await children.collect() == []
    release.set()
    await task
    assert await children.live() == 0
    (message,) = await children.collect()
    assert 'status="FAILED"' in message.content


async def test_a_record_that_cannot_be_followed_leaves_the_wait_to_the_task(db, monkeypatch):
    job_id, _ = await started(db)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    breaks(monkeypatch, db, "list_job_events")
    waiting = asyncio.create_task(wait_for_child(db, job_id, task))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    release.set()
    assert (await asyncio.wait_for(waiting, timeout=5)).status is Status.RUNNING
