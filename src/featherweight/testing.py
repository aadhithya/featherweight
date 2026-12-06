"""Helpers for testing code that uses featherweight, and for checking an implementation of one of its abstract classes."""

import asyncio
import contextlib
import copy
import hashlib
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from featherweight.db import (
    AttemptFinish,
    AttemptRecord,
    JobLost,
    JobOwner,
    JobRecord,
    JobRow,
    MetadataStore,
    StuckReason,
)
from featherweight.fingerprint import json_input_hash
from featherweight.jobs import as_job
from featherweight.models import Status
from featherweight.observers import (
    AttemptEnd,
    AttemptStart,
    JobEnd,
    JobStart,
    JobSubmitted,
    ModelCallEnd,
    ModelCallStart,
    Observer,
    RunReused,
    Scope,
    ToolCallEnd,
    ToolCallStart,
)
from featherweight.queue import Delivery, JobMessage, JobQueue
from featherweight.results import ResultKey, ResultStore

if TYPE_CHECKING:  # the scheduler is imported only by the kit that checks it
    from featherweight.scheduler import DueSchedule, ScheduleStore


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class MemoryResultStore(ResultStore):
    """A `ResultStore` in a dict: nothing survives the process. For tests, and the smallest example of the class."""

    def __init__(self) -> None:
        self._results: dict[ResultKey, dict[str, Any]] = {}

    async def put(self, key: ResultKey, output: dict[str, Any]) -> None:
        self._results[key] = copy.deepcopy(output)

    async def get(self, key: ResultKey) -> dict[str, Any] | None:
        found = self._results.get(key)
        return None if found is None else copy.deepcopy(found)

    async def delete_job(self, job_id: str) -> None:
        self._results = {key: value for key, value in self._results.items() if key.job_id != job_id}


async def check_result_store(make_store: Callable[[], ResultStore | Awaitable[ResultStore]]) -> None:
    """Run the `ResultStore` contract against a store. `make_store` returns a fresh, empty store (it may be async). Raises
    `AssertionError` that says which rule a store breaks.

        async def test_my_store():
            await check_result_store(lambda: MyStore(...))
    """

    async def fresh() -> ResultStore:
        made = make_store()
        return await made if isinstance(made, Awaitable) else made

    def key(job: str = "job-1", agent: str = "agent-a", input: str = "input-a") -> ResultKey:
        return ResultKey(job_id=job, agent_hash=_hash(agent), input_hash=_hash(input))

    output = {"summary": "Anna met Tom", "n": 3, "ok": True, "none": None, "list": [1, 2.5, "x"], "nested": {"é": "ü"}}

    store = await fresh()
    assert await store.get(key()) is None, "get of a key that was never put must be None"

    await store.put(key(), output)
    assert await store.get(key()) == output, "get must return what put stored, equal as JSON"
    got = await store.get(key())
    assert got is not None
    got["summary"] = "changed by the caller"
    assert await store.get(key()) == output, "changing what get returned must not change the store"

    await store.put(key(), {"summary": "replaced"})
    assert await store.get(key()) == {"summary": "replaced"}, "put on an existing key must replace it"

    for other in (key(job="job-2"), key(agent="agent-b"), key(input="input-b")):
        assert await store.get(other) is None, f"a key that differs in one part must not match: {other}"

    store = await fresh()
    await store.put(key("job-1", "a", "x"), {"v": 1})
    await store.put(key("job-1", "b", "y"), {"v": 2})
    await store.put(key("job-2", "a", "x"), {"v": 3})
    await store.delete_job("job-1")
    assert await store.get(key("job-1", "a", "x")) is None, "delete_job must remove every result of the job"
    assert await store.get(key("job-1", "b", "y")) is None, "delete_job must remove every result of the job"
    assert await store.get(key("job-2", "a", "x")) == {"v": 3}, "delete_job must leave other jobs alone"
    await store.delete_job("job-1")
    await store.delete_job("no-such-job")  # no result: must not fail

    store = await fresh()
    keys = [key(input=f"input-{i}") for i in range(40)]
    await asyncio.gather(*(store.put(k, {"i": i}) for i, k in enumerate(keys)))
    results = await asyncio.gather(*(store.get(k) for k in keys))
    assert results == [{"i": i} for i in range(40)], "concurrent puts and gets must not lose or mix results"


def _attempt_record(job_id: str | None, attempt_id: str, **changes: Any) -> AttemptRecord:
    fields: dict[str, Any] = {
        "attempt_id": attempt_id,
        "run_id": f"run-of-{attempt_id}",
        "attempt": 1,
        "job_id": job_id,
        "agent_name": "echo",
        "agent_version": "1",
        "agent_hash": _hash("agent"),
        "system_prompt_hash": _hash("prompt"),
        "tools_hash": _hash("tools"),
        "provider": "fake",
        "model_name": "fake-model",
        "reasoning": "low",
        "settings": {"model": "fake-model", "nested": {"a": [1, 2]}},
        "input_hash": _hash("input"),
    }
    return AttemptRecord(**{**fields, **changes})


async def _check_identity_hash(metadata_store: MetadataStore) -> None:
    """A step is reused only for the same identity: the hash of the identity is recorded on the run, and it matches by equality, where
    `None` (an attempt with no identity) matches only an attempt that had none."""
    job_id = await metadata_store.create_job("identity", resumable=True)
    mine, other = _hash("identity: a"), _hash("identity: b")
    await metadata_store.create_attempt(_attempt_record(job_id, "id-none", agent_hash=_hash("who")))
    await metadata_store.create_attempt(_attempt_record(job_id, "id-a", agent_hash=_hash("who"), identity_hash=mine))
    for run_id in ("id-none", "id-a"):
        await metadata_store.finish_attempt(run_id, AttemptFinish(status=Status.SUCCESS))
    recorded = await metadata_store.get_attempt("id-a")
    assert recorded is not None and recorded.identity_hash == mine, "an attempt records the hash of its identity"
    plain = await metadata_store.get_attempt("id-none")
    assert plain is not None and plain.identity_hash is None, "and None when it had none"

    found = await metadata_store.find_reusable_attempt(job_id, _hash("who"), _hash("input"), mine)
    assert found is not None and found.attempt_id == "id-a", "the same identity is reused"
    assert await metadata_store.find_reusable_attempt(job_id, _hash("who"), _hash("input"), other) is None, (
        "another identity is not"
    )
    nothing = await metadata_store.find_reusable_attempt(job_id, _hash("who"), _hash("input"), None)
    assert nothing is not None and nothing.attempt_id == "id-none", "no identity matches only an attempt that had none"
    await metadata_store.create_attempt(
        _attempt_record(job_id, "id-only-a", agent_hash=_hash("only a"), identity_hash=mine)
    )
    await metadata_store.finish_attempt("id-only-a", AttemptFinish(status=Status.SUCCESS))
    assert await metadata_store.find_reusable_attempt(job_id, _hash("only a"), _hash("input"), None) is None, (
        "an attempt with an identity is not found for none"
    )


async def _check_one_identity_per_job(metadata_store: MetadataStore) -> None:
    """A job is for one identity: `job_has_other_identity` says whether the job has an attempt with another one, and `None` is another."""
    a, b = _hash("one identity: a"), _hash("one identity: b")
    empty = await metadata_store.create_job("one-identity-empty")
    assert await metadata_store.job_has_other_identity(empty, a) is False, "a job with no runs has no other identity"
    assert await metadata_store.job_has_other_identity(empty, None) is False
    assert await metadata_store.job_has_other_identity("no-such-job", a) is False, (
        "and neither does a job that does not exist"
    )

    for n, (first, same, other) in enumerate([(a, a, b), (a, a, None), (None, None, a)]):
        job_id = await metadata_store.create_job("one-identity")
        await metadata_store.create_attempt(_attempt_record(job_id, f"one-identity-{n}", identity_hash=first))
        assert await metadata_store.job_has_other_identity(job_id, same) is False, (
            "the identity of the job's own runs is not another"
        )
        assert await metadata_store.job_has_other_identity(job_id, other) is True, (
            "any other identity is, and so is none"
        )
    failed = await metadata_store.create_job("one-identity-failed")
    await metadata_store.create_attempt(_attempt_record(failed, "one-failed", identity_hash=a))
    await metadata_store.finish_attempt("one-failed", AttemptFinish(status=Status.FAILED))
    assert await metadata_store.job_has_other_identity(failed, b) is True, (
        "an attempt that did not succeed counts: the job was for its identity"
    )


async def _check_taking_a_job(metadata_store: MetadataStore) -> None:
    """Taking a queued job and cancelling it are compare-and-set steps: exactly one of them wins."""
    taken = await metadata_store.create_job("take")
    assert await metadata_store.start_job(taken) is True, "start_job takes a queued job"
    row = await metadata_store.get_job(taken)
    assert row is not None and row.status is Status.RUNNING and row.started_at is not None
    assert await metadata_store.start_job(taken) is False, "start_job does not take a job twice"
    assert await metadata_store.cancel_queued_job(taken) is False, (
        "a job that was taken cannot be cancelled while queued"
    )
    assert [e.type for e in await metadata_store.list_job_events(taken)] == ["queued", "running"], (
        "a refused step writes no event"
    )

    asked = await metadata_store.create_job("asked")
    assert await metadata_store.request_job_cancel(asked) is True
    assert await metadata_store.start_job(asked) is False, (
        "start_job does not take a job that was asked to be cancelled"
    )
    assert await metadata_store.cancel_queued_job(asked) is True
    cancelled = await metadata_store.get_job(asked)
    assert cancelled is not None and cancelled.status is Status.CANCELLED and cancelled.completed_at is not None
    assert [e.type for e in await metadata_store.list_job_events(asked)] == ["queued", "cancel_requested", "cancelled"]
    assert await metadata_store.cancel_queued_job(asked) is False and await metadata_store.start_job(asked) is False, (
        "a final job stays final"
    )
    assert (
        await metadata_store.start_job("no-such-job") is False
        and await metadata_store.cancel_queued_job("no-such-job") is False
    )

    for _ in range(20):  # a race between a worker and a client: exactly one wins, and the job agrees with the winner
        racing = await metadata_store.create_job("race")
        started, cancelled_ = await asyncio.gather(
            metadata_store.start_job(racing), metadata_store.cancel_queued_job(racing)
        )
        assert started != cancelled_, "start_job and cancel_queued_job must not both win, or both lose"
        row = await metadata_store.get_job(racing)
        assert row is not None and row.status is (Status.RUNNING if started else Status.CANCELLED)
        types = [e.type for e in await metadata_store.list_job_events(racing)]
        assert types == ["queued", "running" if started else "cancelled"], "the winner writes exactly one event"


async def _check_takeover(metadata_store: MetadataStore) -> None:
    """Taking over a job whose worker was lost, the execution that each run records, and ending a job that will not run."""
    short = 0.05  # seconds: a lease that is about to end

    # a lease that is alive cannot be taken, and neither can a job that has none
    job = await metadata_store.create_job("takeover", resumable=True)
    assert await metadata_store.take_over_job(job, "w2", 30) is False, "a job that is not running cannot be taken over"
    assert await metadata_store.start_job(job, worker_id="w1", lease=30) is True
    assert await metadata_store.take_over_job(job, "w2", 30) is False, "a job whose lease is alive cannot be taken over"
    assert await metadata_store.take_over_job("no-such-job", "w2", 30) is False
    unleased = await metadata_store.create_job("takeover")
    assert await metadata_store.start_job(unleased) is True
    await asyncio.sleep(short)
    assert await metadata_store.take_over_job(unleased, "w2", 30) is False, "a job without a lease has none to lose"

    # the attempts of the first execution are tagged with it, and an attempt without a job with nothing
    await metadata_store.create_attempt(_attempt_record(job, "t-1"))
    await metadata_store.finish_attempt("t-1", AttemptFinish(status=Status.SUCCESS))
    stray = await metadata_store.create_attempt(_attempt_record(None, "t-stray"))
    one = await metadata_store.get_attempt("t-1")
    assert one is not None and one.job_execution == 1, "an attempt records the execution of its job"
    loose = await metadata_store.get_attempt(stray)
    assert loose is not None and loose.job_execution is None, "an attempt without a job has no execution"

    # a lease that ended: the next worker takes the job, as the next execution
    lost = await metadata_store.create_job("takeover", resumable=True)
    assert await metadata_store.start_job(lost, worker_id="w1", lease=short) is True
    await metadata_store.create_attempt(_attempt_record(lost, "l-1"))
    await metadata_store.finish_attempt("l-1", AttemptFinish(status=Status.SUCCESS))
    await asyncio.sleep(short * 3)
    assert await metadata_store.take_over_job(lost, "w2", 30) is True, "a job whose lease ended is taken over"
    assert await metadata_store.take_over_job(lost, "w3", 30) is False, "and only once: the new lease is alive"
    row = await metadata_store.get_job(lost)
    assert row is not None and row.status is Status.RUNNING and row.worker_id == "w2" and row.executions == 2
    assert row.lease_expires_at is not None and row.completed_at is None
    events = await metadata_store.list_job_events(lost)
    assert [(e.type, e.status) for e in events] == [
        ("queued", Status.INIT),
        ("running", Status.RUNNING),
        ("lost", Status.INIT),
        ("running", Status.RUNNING),
    ], "a takeover writes `lost` and then `running`, in one transaction"
    assert await metadata_store.owns_job(lost, JobOwner(worker_id="w2", executions=2)) is True
    try:
        await metadata_store.set_job_status(lost, Status.SUCCESS, owner=JobOwner(worker_id="w1", executions=1))
    except JobLost:
        pass
    else:
        raise AssertionError("the worker that lost the job must not be able to write to it")
    await metadata_store.create_attempt(_attempt_record(lost, "l-2"))
    again = await metadata_store.get_attempt("l-2")
    assert again is not None and again.job_execution == 2, "an attempt of the new execution records it"
    await metadata_store.create_attempt(
        _attempt_record(lost, "l-late", job_execution=1)
    )  # a worker that has not noticed that it lost the job
    late = await metadata_store.get_attempt("l-late")
    assert late is not None and late.job_execution == 1, (
        "an attempt records the execution it is given, and not the job's current one"
    )

    # a takeover looks in its own job, at earlier executions only
    reusable = _hash("agent")
    first = await metadata_store.find_reusable_attempt(lost, reusable, _hash("input"), None)
    assert first is not None and first.attempt_id == "l-1"
    assert (await metadata_store.find_reusable_attempt(lost, reusable, _hash("input"), None, 2)) is not None, (
        "execution 1 is before 2"
    )
    assert await metadata_store.find_reusable_attempt(lost, reusable, _hash("input"), None, 1) is None, (
        "and nothing is before execution 1"
    )
    await metadata_store.finish_attempt("l-2", AttemptFinish(status=Status.SUCCESS))
    again = await metadata_store.find_reusable_attempt(lost, reusable, _hash("input"), None, 2)
    assert again is not None and again.attempt_id == "l-1", "the attempt of the current execution is never found"

    # ending a job that will not run
    queued = await metadata_store.create_job("fail")
    assert await metadata_store.fail_queued_job(queued, "DeadLettered", _hash("DeadLettered")) is True
    row = await metadata_store.get_job(queued)
    assert (
        row is not None
        and row.status is Status.FAILED
        and (row.error_type, row.error_hash)
        == (
            "DeadLettered",
            _hash("DeadLettered"),
        )
    )
    events = await metadata_store.list_job_events(queued)
    assert (events[-1].type, events[-1].status, events[-1].error_type) == ("failed", Status.FAILED, "DeadLettered")
    assert await metadata_store.fail_queued_job(queued, "DeadLettered", _hash("DeadLettered")) is False, (
        "a final job stays as it is"
    )
    assert await metadata_store.fail_queued_job("no-such-job", "DeadLettered", _hash("DeadLettered")) is False
    live = await metadata_store.create_job("fail")
    assert await metadata_store.start_job(live, worker_id="w1", lease=30) is True
    assert await metadata_store.fail_queued_job(live, "DeadLettered", _hash("DeadLettered")) is False, (
        "a running job is not failed"
    )
    orphan = await metadata_store.create_job("fail")
    assert await metadata_store.start_job(orphan, worker_id="w1", lease=short) is True
    await asyncio.sleep(short * 3)
    assert await metadata_store.fail_queued_job(orphan, "DeadLettered", _hash("DeadLettered")) is True, (
        "a lost worker's job is failed"
    )
    row = await metadata_store.get_job(orphan)
    assert row is not None and row.status is Status.FAILED and row.lease_expires_at is None


async def _check_job_lease(metadata_store: MetadataStore) -> None:
    """The owner of a running job, its lease, and the writes that are conditional on being the owner."""
    job = await metadata_store.create_job("lease")
    row = await metadata_store.get_job(job)
    assert row is not None and row.worker_id is None and row.lease_expires_at is None and row.executions == 0

    assert await metadata_store.start_job(job, worker_id="w1", lease=30) is True
    row = await metadata_store.get_job(job)
    assert row is not None and row.worker_id == "w1" and row.executions == 1, (
        "start_job records the owner and the execution"
    )
    assert row.lease_expires_at is not None and row.lease_expires_at.tzinfo is not None, "a lease has an expiry"
    first = row.lease_expires_at
    owner = JobOwner(worker_id="w1", executions=1)
    assert await metadata_store.owns_job(job, owner) is True
    assert await metadata_store.owns_job(job, JobOwner(worker_id="w2", executions=1)) is False, (
        "another worker does not own it"
    )
    assert await metadata_store.owns_job(job, JobOwner(worker_id="w1", executions=2)) is False, (
        "another execution is not the owner"
    )

    # renewing: one update for many jobs, in place, only for the jobs that are still the worker's
    other = await metadata_store.create_job("lease")
    assert await metadata_store.start_job(other, worker_id="w1", lease=30) is True
    mine = await metadata_store.create_job("lease")
    assert await metadata_store.start_job(mine, worker_id="w2", lease=30) is True
    held = {job: 1, other: 1, mine: 1, "no-such-job": 1}
    assert await metadata_store.renew_job_leases("w1", held, 60) == {job, other}, (
        "renewal covers what the worker owns, and no more"
    )
    assert await metadata_store.renew_job_leases("w1", {job: 2}, 60) == set(), (
        "a job of another execution is not renewed"
    )
    assert await metadata_store.renew_job_leases("w1", {}, 60) == set()
    row = await metadata_store.get_job(job)
    assert row is not None and row.lease_expires_at is not None and row.lease_expires_at > first, (
        "renewal moves the expiry"
    )
    assert [e.type for e in await metadata_store.list_job_events(job)] == ["queued", "running"], (
        "a renewal writes no event"
    )

    # a write by someone who is not the owner changes nothing, and writes no event
    for stranger in (JobOwner(worker_id="w2", executions=1), JobOwner(worker_id="w1", executions=2)):
        try:
            await metadata_store.set_job_status(job, Status.SUCCESS, owner=stranger)
        except JobLost:
            pass
        else:
            raise AssertionError("a status write by a worker that does not own the job must raise JobLost")
    row = await metadata_store.get_job(job)
    assert row is not None and row.status is Status.RUNNING and row.completed_at is None
    assert [e.type for e in await metadata_store.list_job_events(job)] == ["queued", "running"], (
        "a refused write writes no event"
    )
    try:
        await metadata_store.set_job_status("no-such-job", Status.SUCCESS, owner=owner)
    except LookupError:
        pass
    else:
        raise AssertionError("a status write for a job that does not exist must raise LookupError")

    # the owner's write goes through, and a final status ends the lease
    await metadata_store.set_job_status(job, Status.SUCCESS, owner=owner)
    row = await metadata_store.get_job(job)
    assert row is not None and row.status is Status.SUCCESS and row.lease_expires_at is None and row.worker_id == "w1"
    assert await metadata_store.owns_job(job, owner) is False, "a job that ended is nobody's"
    assert await metadata_store.renew_job_leases("w1", {job: 1}, 60) == set(), "a job that ended is not renewed"
    try:
        await metadata_store.set_job_status(job, Status.FAILED, owner=owner)
    except JobLost:
        pass
    else:
        raise AssertionError("a write for a job that already ended must raise JobLost")

    # back in the queue: nobody owns it, and the next start is the next execution
    await metadata_store.set_job_status(other, Status.INIT, owner=JobOwner(worker_id="w1", executions=1))
    row = await metadata_store.get_job(other)
    assert row is not None and row.status is Status.INIT and row.worker_id is None and row.lease_expires_at is None
    assert row.executions == 1, "going back to the queue keeps the count"
    assert await metadata_store.start_job(other, worker_id="w3") is True
    row = await metadata_store.get_job(other)
    assert row is not None and row.worker_id == "w3" and row.executions == 2 and row.lease_expires_at is None, (
        "a job without a lease has none, and a start is a new execution"
    )


async def _check_job_events(metadata_store: MetadataStore) -> None:
    """The events of a job and the request to cancel it."""
    job = await metadata_store.create_job("events", job_hash=_hash("job"), input_hash=_hash("in"))
    seen = await metadata_store.list_job_events(job)
    assert [(e.type, e.status) for e in seen] == [("queued", Status.INIT)], "a new job has one `queued` event"
    assert seen[0].job_id == job and seen[0].at.tzinfo is not None and seen[0].error_type is None

    await metadata_store.set_job_status(job, Status.RUNNING)
    assert await metadata_store.list_cancel_requested([job]) == set(), "a job nobody asked to cancel is not listed"
    assert await metadata_store.list_cancel_requested([]) == set()
    assert await metadata_store.request_job_cancel(job) is True
    assert await metadata_store.request_job_cancel(job) is True, "asking again is not an error"
    assert await metadata_store.list_cancel_requested([job, "no-such-job"]) == {job}, (
        "a job that was asked to cancel is listed"
    )
    row = await metadata_store.get_job(job)
    assert row is not None and row.cancel_requested is True and row.status is Status.RUNNING
    await metadata_store.set_job_status(job, Status.FAILED, error_type="ValueError", error_hash=_hash("boom"))
    events = await metadata_store.list_job_events(job)
    assert await metadata_store.list_cancel_requested([job]) == set(), "a final job is not listed, whatever its flag"
    assert [e.type for e in events] == ["queued", "running", "cancel_requested", "failed"], (
        "one event per change, none for a repeat"
    )
    assert [e.seq for e in events] == sorted({e.seq for e in events}), "seq is increasing"
    assert (events[-1].status, events[-1].error_type, events[-1].error_hash) == (
        Status.FAILED,
        "ValueError",
        _hash("boom"),
    )
    assert events[2].status is Status.RUNNING, "a cancel request keeps the status the job had"

    assert await metadata_store.request_job_cancel(job) is False, "a final job cannot be asked to cancel"
    assert await metadata_store.request_job_cancel("no-such-job") is False
    assert len(await metadata_store.list_job_events(job)) == 4, "a refused request writes no event"

    # the other statuses make their events, and a job going back to the queue makes a `queued` one
    other = await metadata_store.create_job("events")
    await metadata_store.set_job_status(other, Status.RUNNING)
    await metadata_store.set_job_status(other, Status.INIT)
    await metadata_store.set_job_status(other, Status.RUNNING)
    await metadata_store.set_job_status(other, Status.SUCCESS)
    third = await metadata_store.create_job("events")
    await metadata_store.set_job_status(third, Status.CANCELLED)
    assert [e.type for e in await metadata_store.list_job_events(other)] == [
        "queued",
        "running",
        "queued",
        "running",
        "succeeded",
    ]
    assert [e.type for e in await metadata_store.list_job_events(third)] == ["queued", "cancelled"]
    try:
        await metadata_store.set_job_status("no-such-job", Status.RUNNING)
    except LookupError:
        pass
    assert await metadata_store.list_job_events("no-such-job") == [], "a refused change writes no event"

    # reading: after, limit, and the events of several jobs in one query
    first, second = events[0], events[1]
    assert [e.seq for e in await metadata_store.list_job_events(job, after=first.seq)] == [e.seq for e in events[1:]]
    assert [e.seq for e in await metadata_store.list_job_events(job, limit=2)] == [first.seq, second.seq]
    assert await metadata_store.list_job_events(job, after=events[-1].seq) == []
    polled = await metadata_store.poll_job_events([job, third], after=0)
    assert [e.seq for e in polled] == sorted(e.seq for e in polled), "one query, in order"
    assert {e.job_id for e in polled} == {job, third} and len(polled) == 6
    assert await metadata_store.poll_job_events([], after=0) == []
    assert {e.job_id for e in await metadata_store.poll_job_events([job], after=second.seq)} == {job}


async def _check_trigger_jobs(metadata_store: MetadataStore) -> None:
    """One job for one trigger: creating or finding it, also when two calls arrive at once, and replacing what a job that was
    never queued was created with."""
    when = datetime(2026, 11, 27, 9, 30, tzinfo=timezone(timedelta(hours=2)))

    async def trigger(name: str = "triggered", source: str = "mail:a", id: str = "m-1", **more: Any):
        more.setdefault("input_hash", _hash("in"))
        return await metadata_store.create_or_find_job(name, trigger_source=source, trigger_id=id, **more)

    row, created = await trigger(job_version="1", job_hash=_hash("job"))
    assert created is True and row.status is Status.INIT, "a trigger that has no job makes one, in INIT"
    assert (row.name, row.trigger_source, row.trigger_id, row.scheduled_for) == ("triggered", "mail:a", "m-1", None)
    assert (row.input_hash, row.job_version, row.job_hash) == (_hash("in"), "1", _hash("job"))
    assert row.queued_at is None and row.resumable is False and row.resumed_from is None
    assert await metadata_store.get_job(row.job_id) == row, "create_or_find_job returns the job's row"
    again, created = await trigger(input_hash=_hash("other"), job_version="2", resumable=True)
    assert created is False and again == row, "the same trigger finds the job, and changes nothing of it"
    assert [e.type for e in await metadata_store.list_job_events(row.job_id)] == ["queued"], (
        "one job, one `queued` event"
    )

    changes: tuple[dict[str, Any], ...] = (
        {"name": "another"},
        {"source": "mail:b"},
        {"id": "m-2"},
        {"scheduled_for": when},
    )
    for change in changes:
        other, created = await trigger(**change)
        assert created is True and other.job_id != row.job_id, f"a trigger that differs is another job: {change}"

    run, created = await trigger(id="run", scheduled_for=when)
    assert created is True and run.scheduled_for == when, "scheduled_for comes back as the same moment"
    assert run.scheduled_for is not None and run.scheduled_for.utcoffset() == timedelta(0), "and in UTC"
    same, created = await trigger(id="run", scheduled_for=when.astimezone(UTC))
    assert created is False and same.job_id == run.job_id, "the same moment in another time zone is the same run"
    later, created = await trigger(id="run", scheduled_for=when + timedelta(microseconds=1))
    assert created is True and later.job_id != run.job_id, "another moment is another run"
    try:
        await trigger(id="naive", scheduled_for=datetime(2026, 11, 27, 9, 30))
    except ValueError:
        pass
    else:
        raise AssertionError("a scheduled_for without a time zone must raise ValueError")

    plain = await metadata_store.get_job(await metadata_store.create_job("triggered"))
    assert plain is not None and (plain.trigger_source, plain.trigger_id, plain.scheduled_for) == (None, None, None)
    assert plain.queued_at is None, "a new job is not queued yet"
    assert await metadata_store.create_job("triggered") != plain.job_id, "jobs without a trigger are not held to one"

    # two calls at the same moment make one job, with and without a scheduled_for
    for n, scheduled in enumerate((None, when) * 10):
        first, second = await asyncio.gather(
            trigger("race", id=f"r-{n}", scheduled_for=scheduled), trigger("race", id=f"r-{n}", scheduled_for=scheduled)
        )
        assert [first[1], second[1]].count(True) == 1, f"exactly one of two calls creates the job ({scheduled=})"
        assert first[0].job_id == second[0].job_id, f"and both get that job ({scheduled=})"
        events = await metadata_store.list_job_events(first[0].job_id)
        assert [e.type for e in events] == ["queued"], "with one `queued` event"

    # resuming has the rules of create_job
    kept = await metadata_store.create_job("old", resumable=True)
    lost = await metadata_store.create_job("old")
    resumed, _ = await trigger(id="resume", resume_from=kept)
    assert resumed.resumed_from == kept and resumed.resumable is True, "a job that resumes another is resumable"
    for bad, error in ((lost, ValueError), ("no-such-job", LookupError)):
        try:
            await trigger(id="bad-resume", resume_from=bad)
        except error:
            pass
        else:
            raise AssertionError(f"resuming {bad!r} must raise {error.__name__}")
    _, created = await trigger(id="bad-resume")
    assert created is True, "a refused call writes no job"

    # a job that is not queued is replaced
    job, _ = await trigger(id="update", resumable=True)
    assert (
        await metadata_store.update_unqueued_job(
            job.job_id, input_hash=_hash("new"), job_version="2", job_hash=_hash("job 2")
        )
        is True
    ), "a job that is INIT and not queued can be updated"
    row = await metadata_store.get_job(job.job_id)
    assert row is not None and (row.input_hash, row.job_version, row.job_hash) == (_hash("new"), "2", _hash("job 2"))
    assert row.resumable is False and row.resumed_from is None, "the latest resumable and resume_from count"
    assert row.queued_at is None and row.status is Status.INIT
    assert await metadata_store.update_unqueued_job(job.job_id, input_hash=_hash("new"), resume_from=kept) is True
    row = await metadata_store.get_job(job.job_id)
    assert row is not None and row.resumed_from == kept and row.resumable is True
    for bad, error in ((lost, ValueError), ("no-such-job", LookupError)):
        try:
            await metadata_store.update_unqueued_job(job.job_id, input_hash=_hash("x"), resume_from=bad)
        except error:
            pass
        else:
            raise AssertionError(f"updating to resume {bad!r} must raise {error.__name__}")
    assert await metadata_store.get_job(job.job_id) == row, "a refused update changes nothing"
    assert [e.type for e in await metadata_store.list_job_events(job.job_id)] == ["queued"], "an update writes no event"

    queued, _ = await trigger(id="update-queued")
    assert await metadata_store.mark_job_queued(queued.job_id, _hash("in")) is True
    running, _ = await trigger(id="update-running")
    assert await metadata_store.start_job(running.job_id) is True
    cancelled, _ = await trigger(id="update-cancelled")
    assert await metadata_store.cancel_queued_job(cancelled.job_id) is True
    for what in (queued, running, cancelled):
        before = await metadata_store.get_job(what.job_id)
        assert await metadata_store.update_unqueued_job(what.job_id, input_hash=_hash("late")) is False, (
            "a job that is queued, or not INIT, is not updated"
        )
        assert await metadata_store.get_job(what.job_id) == before
    assert await metadata_store.update_unqueued_job("no-such-job", input_hash=_hash("late")) is False


async def _check_queued_at(metadata_store: MetadataStore) -> None:
    """`queued_at` is set once, and only for the input that the job has: by a caller that sent it, by a worker that received it
    (in the step that takes or fails the job), and by the failing of a dead-lettered job."""
    mine, old = _hash("input: current"), _hash("input: old")
    boom = _hash("boom")

    async def new() -> str:
        return await metadata_store.create_job("queued", input_hash=mine)

    async def state(job_id: str) -> tuple[Status, datetime | None, list[str]]:
        row = await metadata_store.get_job(job_id)
        assert row is not None
        return row.status, row.queued_at, [e.type for e in await metadata_store.list_job_events(job_id)]

    # a caller that sent the message
    job = await new()
    assert await metadata_store.mark_job_queued(job, old) is False, "another input does not mark the job queued"
    assert await state(job) == (Status.INIT, None, ["queued"])
    assert await metadata_store.mark_job_queued(job, mine) is True
    status, first, events = await state(job)
    assert status is Status.INIT and events == ["queued"], "marking a job queued changes no status and writes no event"
    assert first is not None and first.tzinfo is not None, "queued_at is a timezone-aware time"
    await asyncio.sleep(0.01)
    assert await metadata_store.mark_job_queued(job, mine) is False, "the first confirmation stays"
    assert await metadata_store.start_job(job, input_hash=mine) is True
    assert (await state(job))[1] == first, "and a worker keeps it too"
    assert await metadata_store.mark_job_queued("no-such-job", mine) is False
    taken = await new()
    assert await metadata_store.start_job(taken) is True
    assert (await state(taken))[1] is None, "a start without a message's hash does not set queued_at"
    assert await metadata_store.mark_job_queued(taken, mine) is True, (
        "a job that a worker already has can still be marked"
    )

    # a worker that starts a job for a message
    job = await new()
    assert await metadata_store.start_job(job, "w1", 30, input_hash=old) is False, (
        "an outdated message does not start the job"
    )
    assert await state(job) == (Status.INIT, None, ["queued"]), "and changes nothing"
    row = await metadata_store.get_job(job)
    assert row is not None and row.executions == 0 and row.worker_id is None
    assert await metadata_store.start_job(job, "w1", 30, input_hash=mine) is True
    status, queued_at, events = await state(job)
    assert status is Status.RUNNING and queued_at is not None and events == ["queued", "running"]
    assert await metadata_store.start_job(job, "w2", 30, input_hash=mine) is False, "a job is not started twice"

    # a worker that takes a lost job over for a message
    short = 0.05
    job = await new()
    assert await metadata_store.start_job(job, "w1", short) is True
    await asyncio.sleep(short * 3)
    assert await metadata_store.take_over_job(job, "w2", 30, input_hash=old) is False, (
        "an outdated message takes nothing over"
    )
    assert await state(job) == (Status.RUNNING, None, ["queued", "running"])
    row = await metadata_store.get_job(job)
    assert row is not None and row.worker_id == "w1" and row.executions == 1
    assert await metadata_store.take_over_job(job, "w2", 30, input_hash=mine) is True
    status, queued_at, events = await state(job)
    assert status is Status.RUNNING and queued_at is not None and events == ["queued", "running", "lost", "running"]
    assert await metadata_store.take_over_job(job, "w3", 30, input_hash=mine) is False, "a live lease is not taken over"

    # a worker that fails a job for a message, before it started it
    job = await new()
    assert await metadata_store.fail_job_from_message(job, old, "Boom", boom) is False, (
        "an outdated message fails nothing"
    )
    assert await state(job) == (Status.INIT, None, ["queued"])
    assert await metadata_store.fail_job_from_message(job, mine, "Boom", boom) is True
    status, queued_at, events = await state(job)
    assert status is Status.FAILED and queued_at is not None and events == ["queued", "failed"]
    row = await metadata_store.get_job(job)
    assert row is not None and (row.error_type, row.error_hash) == ("Boom", boom) and row.completed_at is not None
    last = (await metadata_store.list_job_events(job))[-1]
    assert (last.status, last.error_type, last.error_hash) == (Status.FAILED, "Boom", boom)
    assert await metadata_store.fail_job_from_message(job, mine, "Boom", boom) is False, "a final job stays as it is"
    assert await metadata_store.fail_job_from_message("no-such-job", mine, "Boom", boom) is False

    # and after it took it: only the owner
    job = await new()
    assert await metadata_store.start_job(job, "w1", 30) is True
    owner = JobOwner(worker_id="w1", executions=1)
    assert await metadata_store.fail_job_from_message(job, mine, "Boom", boom) is False, "a running job needs its owner"
    for stranger in (JobOwner(worker_id="w2", executions=1), JobOwner(worker_id="w1", executions=2)):
        assert await metadata_store.fail_job_from_message(job, mine, "Boom", boom, owner=stranger) is False
    assert await metadata_store.fail_job_from_message(job, old, "Boom", boom, owner=owner) is False
    assert await state(job) == (Status.RUNNING, None, ["queued", "running"])
    assert await metadata_store.fail_job_from_message(job, mine, "Boom", boom, owner=owner) is True
    status, queued_at, _ = await state(job)
    row = await metadata_store.get_job(job)
    assert status is Status.FAILED and queued_at is not None and row is not None and row.lease_expires_at is None
    assert await metadata_store.fail_job_from_message(await new(), mine, "Boom", boom, owner=owner) is False, (
        "with an owner, the job must be running"
    )

    # a job that was never given an input hash matches no message
    bare = await metadata_store.create_job("queued")
    assert await metadata_store.start_job(bare, input_hash=mine) is False
    assert await metadata_store.mark_job_queued(bare, mine) is False

    # a dead-lettered job was queued
    job = await new()
    assert await metadata_store.fail_queued_job(job, "DeadLettered", _hash("DeadLettered")) is True
    assert (await state(job))[1] is not None, "fail_queued_job sets queued_at"
    job = await new()
    assert await metadata_store.mark_job_queued(job, mine) is True
    first = (await state(job))[1]
    await asyncio.sleep(0.01)
    assert await metadata_store.fail_queued_job(job, "DeadLettered", _hash("DeadLettered")) is True
    assert (await state(job))[1] == first, "and keeps the one it had"
    live = await new()
    assert await metadata_store.start_job(live, "w1", 30) is True
    assert await metadata_store.fail_queued_job(live, "DeadLettered", _hash("DeadLettered")) is False
    assert (await state(live))[1] is None, "a refused step does not set queued_at"

    # an update and a message with the old input at the same moment: the step checks the hash itself, so one of the two wins
    for step in ("start", "mark") * 10:
        job = await metadata_store.create_job("queued", input_hash=mine)
        other = (
            metadata_store.start_job(job, input_hash=mine)
            if step == "start"
            else metadata_store.mark_job_queued(job, mine)
        )
        updated, done = await asyncio.gather(metadata_store.update_unqueued_job(job, input_hash=old), other)
        assert updated != done, f"an update and `{step}` of the replaced input must not both win, or both lose"
        row = await metadata_store.get_job(job)
        assert row is not None and row.input_hash == (old if updated else mine)
        assert (row.queued_at is None) is updated


async def _check_stuck_jobs(metadata_store: MetadataStore) -> None:
    """Finding the jobs that are stuck, and failing one only if it is still stuck (docs/specs/submitted-jobs.md#stuck-jobs)."""
    short = 0.05  # seconds: a lease that is about to end
    age = timedelta(seconds=short)
    error = ("Stuck", _hash("Stuck"))
    lost_, unsent_ = StuckReason.WORKER_LOST, StuckReason.NOT_CONFIRMED_QUEUED

    async def listed(older_than: timedelta = age) -> dict[str, tuple[JobRow, StuckReason, datetime]]:
        found = await metadata_store.list_stuck_jobs(older_than, 100_000)
        return {row.job_id: (row, reason, before) for row, reason, before in found}

    async def new() -> str:
        return await metadata_store.create_job("stuck", input_hash=_hash("in"))

    async def lost(job_id: str | None = None) -> str:
        job_id = job_id or await new()
        assert await metadata_store.start_job(job_id, worker_id="w1", lease=short) is True
        return job_id

    # the two kinds of stuck job, and those that are not stuck
    unsent = await new()
    triggered, _ = await metadata_store.create_or_find_job(
        "stuck",
        trigger_source="mail:stuck",
        trigger_id="m-1",
        scheduled_for=datetime(2026, 11, 27, 9, tzinfo=UTC),
        input_hash=_hash("in"),
    )
    gone = await lost()
    resumable = await lost(await metadata_store.create_job("stuck", resumable=True))
    waiting = await new()
    assert await metadata_store.mark_job_queued(waiting, _hash("in")) is True
    live = await new()
    assert await metadata_store.start_job(live, worker_id="w1", lease=30) is True
    here = await new()  # run in the process that started it: no lease
    assert await metadata_store.start_job(here, worker_id="process-1") is True
    returned = await lost()
    await metadata_store.set_job_status(returned, Status.INIT)  # put back: it has started, so it was queued
    done = await lost()
    await metadata_store.set_job_status(done, Status.SUCCESS)
    cancelled = await new()
    assert await metadata_store.cancel_queued_job(cancelled) is True
    await asyncio.sleep(short * 4)

    found = await listed()
    expected = {unsent: unsent_, triggered.job_id: unsent_, gone: lost_, resumable: lost_}
    for job_id, reason in expected.items():
        assert job_id in found and found[job_id][1] is reason, f"a stuck job is listed, with the reason {reason.value}"
        row, _, before = found[job_id]
        assert row == await metadata_store.get_job(job_id), "with the job's row"
        assert before.tzinfo is not None, "stuck_before is timezone-aware"
        since = row.lease_expires_at if reason is lost_ else row.created_at
        assert since is not None and since < before, "the age is measured against stuck_before"
    for job_id, what in (
        (waiting, "a job that waits on the queue"),
        (live, "a job whose lease is alive"),
        (here, "a running job without a lease"),
        (returned, "a job that was started and put back"),
        (done, "a finished job"),
        (cancelled, "a cancelled job"),
    ):
        assert job_id not in found, f"{what} is not stuck"
    assert not set(expected) & set(await listed(timedelta(hours=1))), (
        "a job that is younger than the limit is not stuck"
    )

    # the oldest first, at most `limit`
    everything = await metadata_store.list_stuck_jobs(age, 100_000)
    since = [row.lease_expires_at if reason is lost_ else row.created_at for row, reason, _ in everything]
    assert all(a is not None and b is not None and a <= b for a, b in zip(since, since[1:], strict=False)), (
        "the oldest first, by when the lease ended or the job was created"
    )
    first = [row.job_id for row, _, _ in await metadata_store.list_stuck_jobs(age, 2)]
    assert first == [row.job_id for row, _, _ in everything[:2]], "at most `limit` jobs, the oldest"
    assert await metadata_store.list_stuck_jobs(age, 0) == []

    # the age of a lost job is counted from when its lease ended, not from when it was created
    old = await new()
    await asyncio.sleep(0.5)
    await lost(old)
    await asyncio.sleep(short * 2)
    assert old not in await listed(timedelta(seconds=0.4)), "counted from when the lease ended"
    assert old in await listed()

    async def left_alone(job_id: str, reason: StuckReason, before: datetime, why: str) -> None:
        row, events = await metadata_store.get_job(job_id), await metadata_store.list_job_events(job_id)
        assert await metadata_store.fail_stuck_job(job_id, reason, before, *error) is False, why
        assert await metadata_store.get_job(job_id) == row, f"{why}, and nothing is written"
        assert await metadata_store.list_job_events(job_id) == events, f"{why}, and no event is written"

    found = await listed()
    before = found[unsent][2]
    later = before + timedelta(hours=1)
    await left_alone(unsent, lost_, before, "a job that is not stuck for that reason is not failed")
    await left_alone(gone, unsent_, before, "a job that is not stuck for that reason is not failed")
    await left_alone(unsent, unsent_, before - timedelta(hours=1), "a job that is younger than stuck_before is not")
    await left_alone(gone, lost_, before - timedelta(hours=1), "a lease that ended after stuck_before is not")
    await left_alone(live, lost_, later, "a job whose lease is alive is never failed, whatever stuck_before says")
    await left_alone(waiting, unsent_, later, "a job that was queued is not failed")
    await left_alone(here, lost_, later, "a job without a lease is not failed")
    await left_alone(returned, unsent_, later, "a job that has started is not NOT_CONFIRMED_QUEUED")
    await left_alone(done, lost_, later, "a finished job is not failed")
    await left_alone(cancelled, unsent_, later, "a cancelled job is not failed")
    assert await metadata_store.fail_stuck_job("no-such-job", unsent_, before, *error) is False
    assert await metadata_store.fail_stuck_job("no-such-job", lost_, before, *error) is False

    # what happened to a job after it was listed
    queued, started = await new(), await new()
    taken, renewed, back, finished = [await lost() for _ in range(4)]
    await asyncio.sleep(short * 4)
    found = await listed()
    assert {queued, started, taken, renewed, back, finished} <= set(found)
    assert await metadata_store.mark_job_queued(queued, _hash("in")) is True
    await left_alone(queued, unsent_, found[queued][2], "a job that was queued after the listing is not failed")
    assert await metadata_store.start_job(started, worker_id="w2", lease=30) is True
    await left_alone(started, unsent_, found[started][2], "a job that was started after the listing is not failed")
    assert await metadata_store.take_over_job(taken, "w2", 30) is True
    await left_alone(taken, lost_, found[taken][2], "a job that was taken over after the listing is not failed")
    assert await metadata_store.renew_job_leases("w1", {renewed: 1}, 30) == {renewed}
    await left_alone(renewed, lost_, found[renewed][2], "a job whose worker renewed its lease is not failed")
    await metadata_store.set_job_status(back, Status.INIT)
    await left_alone(back, lost_, found[back][2], "a job that was put back after the listing is not failed")
    await left_alone(back, unsent_, found[back][2] + timedelta(hours=1), "and it is not NOT_CONFIRMED_QUEUED")
    await metadata_store.set_job_status(finished, Status.SUCCESS, owner=JobOwner(worker_id="w1", executions=1))
    await left_alone(finished, lost_, found[finished][2], "a job that finished after the listing is not failed")

    # failing one
    kept = await new()
    assert await metadata_store.mark_job_queued(kept, _hash("in")) is True
    await lost(kept)
    await asyncio.sleep(short * 4)
    found = await listed()
    first_queued = found[kept][0].queued_at
    for job_id, reason in ((unsent, unsent_), (triggered.job_id, unsent_), (gone, lost_), (kept, lost_)):
        assert await metadata_store.fail_stuck_job(job_id, reason, found[job_id][2], *error) is True, (
            "a stuck job is failed"
        )
        row = await metadata_store.get_job(job_id)
        assert row is not None and row.status is Status.FAILED and row.completed_at is not None
        assert (row.error_type, row.error_hash, row.lease_expires_at) == (*error, None)
        assert row.queued_at is not None, "fail_stuck_job sets queued_at"
        last = (await metadata_store.list_job_events(job_id))[-1]
        assert (last.type, last.status, last.error_type) == ("failed", Status.FAILED, "Stuck"), "with its event"
        assert await metadata_store.fail_stuck_job(job_id, reason, found[job_id][2], *error) is False, "and only once"
        assert job_id not in await listed()
    row = await metadata_store.get_job(kept)
    assert row is not None and row.queued_at == first_queued, "and keeps the queued_at it had"
    assert await metadata_store.update_unqueued_job(triggered.job_id, input_hash=_hash("in")) is False
    assert await metadata_store.take_over_job(gone, "w2", 30) is False, "a failed job is not taken over"
    assert await metadata_store.renew_job_leases("w1", {gone: 1}, 30) == set()
    try:
        await metadata_store.set_job_status(gone, Status.SUCCESS, owner=JobOwner(worker_id="w1", executions=1))
    except JobLost:
        pass
    else:
        raise AssertionError("the worker of a job that was failed as stuck must not be able to write to it")

    # a takeover at the same time as a fail: exactly one of them wins
    racing = [await lost() for _ in range(20)]
    await asyncio.sleep(short * 4)
    found = await listed()
    for n, job_id in enumerate(racing):
        take = metadata_store.take_over_job(job_id, "w2", 30)
        fail = metadata_store.fail_stuck_job(job_id, lost_, found[job_id][2], *error)
        if n % 2:
            failed, took = await asyncio.gather(fail, take)
        else:
            took, failed = await asyncio.gather(take, fail)
        assert took != failed, "take_over_job and fail_stuck_job must not both win, or both lose"
        row = await metadata_store.get_job(job_id)
        assert row is not None and row.status is (Status.RUNNING if took else Status.FAILED)
        types = [e.type for e in await metadata_store.list_job_events(job_id)]
        assert types == ["queued", "running", *(["lost", "running"] if took else ["failed"])], (
            "only the winner writes events"
        )


async def _together(rule: str, *calls: Awaitable[Any]) -> list[Any]:
    """Make calls at the same time. A call that raises breaks the rule, and the others are waited for first."""
    results = await asyncio.gather(*calls, return_exceptions=True)
    failed = [result for result in results if isinstance(result, BaseException)]
    if failed:
        raise AssertionError(f"{rule}: a call raised {type(failed[0]).__name__}: {failed[0]}") from failed[0]
    return results


async def _check_groups(metadata_store: MetadataStore) -> None:
    """A group is a label on attempts, and the jobs that the attempts of a group started are listed by it. A new job is written
    from one `JobRecord`, every field of it."""
    for attempt_id, group in (
        ("group-b", "a-group"),
        ("group-a", "a-group"),
        ("other-group", "other"),
        ("no-group", None),
    ):
        await metadata_store.create_attempt(_attempt_record(None, attempt_id, group_id=group))
        row = await metadata_store.get_attempt(attempt_id)
        assert row is not None and row.group_id == group, "an attempt keeps its group_id, and none is None"
    listed = [row.attempt_id for row in await metadata_store.list_attempts(group_id="a-group")]
    assert listed == ["group-b", "group-a"], (
        "list_attempts(group_id=) gives the group's attempts only, in the order made"
    )
    assert await metadata_store.list_attempts(group_id="no-such-group") == []

    assert await metadata_store.list_jobs(group_id="a-group") == [], "a group whose runs started no job has none"
    started = (("group-job-z", "group-b"), ("group-job-m", "other-group"), ("group-job-a", "group-a"))
    for job_id, parent in (*started, ("group-job-none", None), ("group-job-quiet", "no-group")):
        await metadata_store.create_job("grouped", job_id=job_id, parent_attempt_id=parent)
        await asyncio.sleep(0.01)  # so that "oldest" does not depend on a tie
    jobs = await metadata_store.list_jobs(group_id="a-group")
    assert [job.job_id for job in jobs] == ["group-job-z", "group-job-a"], (
        "list_jobs gives the jobs that the group's attempts started, oldest first, and no others"
    )
    assert jobs[0] == await metadata_store.get_job("group-job-z"), "list_jobs returns the jobs' rows"
    assert [job.job_id for job in await metadata_store.list_jobs(group_id="other")] == ["group-job-m"]
    assert await metadata_store.list_jobs(group_id="no-such-group") == []

    record = JobRecord(
        job_id="from-a-record",
        name="recorded",
        resumed_from="group-job-z",
        resumable=True,
        job_version="7",
        job_hash=_hash("job"),
        input_hash=_hash("in"),
        parent_attempt_id="group-a",
    )
    assert await metadata_store.insert_job(record) == "from-a-record", "insert_job returns the record's job_id"
    row = await metadata_store.get_job("from-a-record")
    assert row is not None
    written = {name: getattr(row, name) for name in JobRecord.model_fields}
    assert written == record.model_dump(), "insert_job writes every field of the record"

    when = datetime(2026, 12, 5, 7, 0, tzinfo=UTC)
    record = JobRecord(
        job_id="from-a-trigger",
        name="recorded",
        job_version="7",
        job_hash=_hash("job"),
        input_hash=_hash("in"),
        trigger_source="clock",
        trigger_id="nightly",
        scheduled_for=when,
    )
    row, created = await metadata_store.insert_or_find_job(record)
    assert created is True, "insert_or_find_job inserts the job of a new trigger"
    written = {name: getattr(row, name) for name in JobRecord.model_fields}
    assert written == record.model_dump(), "insert_or_find_job writes every field of the record"
    again = await metadata_store.insert_or_find_job(record.model_copy(update={"job_id": "from-a-second-call"}))
    assert again == (row, False), "insert_or_find_job finds the job of a trigger that has one"


async def _check_creates_together(metadata_store: MetadataStore) -> None:
    """Many jobs created at once: each is written, with its one event."""
    rule = "calls made together must each work: create_job"
    ids = await _together(rule, *(metadata_store.create_job("together") for _ in range(20)))
    assert len(set(ids)) == 20, f"{rule}: the ids differ"
    for job_id in ids:
        assert await metadata_store.get_job(job_id) is not None, f"{rule}: a job that create_job returned must be there"
        assert [e.type for e in await metadata_store.list_job_events(job_id)] == ["queued"], (
            f"{rule}: with its `queued` event"
        )


async def _check_steps_together(metadata_store: MetadataStore) -> None:
    """Workers start jobs while a client asks for the same ones to be cancelled: steps of two kinds, each of several
    statements, at once."""
    rule = "calls made together must each work: start_job and request_job_cancel"
    ids = [await metadata_store.create_job("together") for _ in range(10)]
    results = await _together(
        rule,
        *(metadata_store.start_job(job_id) for job_id in ids),
        *(metadata_store.request_job_cancel(job_id) for job_id in ids),
    )
    for job_id, started, asked in zip(ids, results[:10], results[10:], strict=True):
        row = await metadata_store.get_job(job_id)
        assert row is not None and asked is True and row.cancel_requested, f"{rule}: the cancel must be recorded"
        assert row.status is (Status.RUNNING if started else Status.INIT), f"{rule}: the start must be what it said"
        events = [e.type for e in await metadata_store.list_job_events(job_id)]
        expected = ["queued", "running", "cancel_requested"] if started else ["queued", "cancel_requested"]
        assert events == expected, f"{rule}: one event for each step that happened"


async def _check_failure_beside_writes(metadata_store: MetadataStore) -> None:
    """A call that fails beside two that write: what the two report as written stays."""
    rule = "a call that fails must not undo or break the calls made with it"
    for n in range(5):
        job_id, other = await metadata_store.create_job("together"), f"beside-a-failure-{n}"
        failed, changed, created = await asyncio.gather(
            metadata_store.set_job_status("no-such-job", Status.RUNNING),
            metadata_store.set_job_status(job_id, Status.RUNNING),
            metadata_store.create_job("together", job_id=other),
            return_exceptions=True,
        )
        assert isinstance(failed, LookupError), f"{rule}: the call for no job raises LookupError, got {failed!r}"
        assert changed is None and created == other, f"{rule}: the others raised {changed!r}, {created!r}"
        row = await metadata_store.get_job(job_id)
        assert row is not None and row.status is Status.RUNNING, f"{rule}: a status that was set is kept"
        assert [e.type for e in await metadata_store.list_job_events(job_id)] == ["queued", "running"], (
            f"{rule}: with its event"
        )
        assert await metadata_store.get_job(other) is not None, f"{rule}: a job that was created is kept"


async def check_metadata_store(make_metadata_store: Callable[[], MetadataStore]) -> None:
    """Run the `MetadataStore` contract against an implementation. `make_metadata_store` returns a fresh, empty, **unopened** database; the kit
    opens and closes it. Raises `AssertionError` that says which rule an implementation breaks. Calls can be concurrent, so
    the kit makes some together.

        async def test_my_metadata_store():
            await check_metadata_store(lambda: MyMetadataStore(...))
    """
    async with make_metadata_store() as metadata_store:
        # jobs
        assert await metadata_store.get_job("no-such-job") is None, "get_job of a job that does not exist must be None"
        job_id = await metadata_store.create_job("p")
        job = await metadata_store.get_job(job_id)
        assert job is not None and job.name == "p" and job.status is Status.INIT, "a new job is INIT"
        assert job.resumable is False and job.resumed_from is None and job.completed_at is None
        assert job.created_at.tzinfo is not None, "timestamps must be timezone-aware"
        assert await metadata_store.create_job("p", job_id="chosen") == "chosen", (
            "create_job must use the id it is given"
        )

        await metadata_store.set_job_status(job_id, Status.RUNNING)
        running = await metadata_store.get_job(job_id)
        assert running is not None and running.status is Status.RUNNING and running.completed_at is None
        await metadata_store.set_job_status(job_id, Status.FAILED, error_type="ValueError", error_hash=_hash("boom"))
        failed = await metadata_store.get_job(job_id)
        assert failed is not None and failed.status is Status.FAILED and failed.completed_at is not None
        assert (failed.error_type, failed.error_hash) == ("ValueError", _hash("boom"))
        await metadata_store.set_job_status(job_id, Status.SUCCESS, error_type="Ignored", error_hash=_hash("x"))
        done = await metadata_store.get_job(job_id)
        assert done is not None and done.error_type is None, "the error is kept only for FAILED"
        try:
            await metadata_store.set_job_status("no-such-job", Status.RUNNING)
        except LookupError:
            pass
        else:
            raise AssertionError("set_job_status of a job that does not exist must raise LookupError")

        # the columns of a submitted job: its hashes, when it started, and the flag
        hashed = await metadata_store.create_job("p", job_version="2", job_hash=_hash("job"), input_hash=_hash("in"))
        row = await metadata_store.get_job(hashed)
        assert row is not None and (row.job_version, row.job_hash, row.input_hash) == ("2", _hash("job"), _hash("in"))
        assert row.started_at is None and row.cancel_requested is False
        plain = await metadata_store.get_job(job_id)
        child = await metadata_store.create_job("bg", parent_attempt_id="attempt-parent")
        row = await metadata_store.get_job(child)
        assert (
            row is not None
            and row.parent_attempt_id == "attempt-parent"
            and plain is not None
            and plain.parent_attempt_id is None
        )
        assert plain is not None and plain.job_version is None and plain.job_hash is None and plain.input_hash is None
        await metadata_store.set_job_status(hashed, Status.RUNNING)
        row = await metadata_store.get_job(hashed)
        assert row is not None and row.started_at is not None, "RUNNING sets started_at"
        await metadata_store.set_job_status(hashed, Status.INIT)
        row = await metadata_store.get_job(hashed)
        assert row is not None and row.started_at is None and row.status is Status.INIT, (
            "back to INIT clears started_at"
        )
        await metadata_store.set_job_status(hashed, Status.RUNNING)
        await metadata_store.set_job_status(hashed, Status.CANCELLED, error_type="Ignored", error_hash=_hash("x"))
        row = await metadata_store.get_job(hashed)
        assert row is not None and row.status is Status.CANCELLED and row.completed_at is not None
        assert row.started_at is not None and row.error_type is None, (
            "CANCELLED is final, keeps started_at, has no error"
        )

        # resuming: the rules are in `MetadataStore.create_job`, so this checks that the implementation stores what it is given
        keeps = await metadata_store.create_job("p", resumable=True)
        retry = await metadata_store.create_job("p", resume_from=keeps)
        retried = await metadata_store.get_job(retry)
        assert retried is not None and retried.resumed_from == keeps and retried.resumable is True
        for bad, error in ((job_id, ValueError), ("no-such-job", LookupError)):
            try:
                await metadata_store.create_job("p", resume_from=bad)
            except error:
                pass
            else:
                raise AssertionError(f"resuming {bad!r} must raise {error.__name__}")

        # runs
        assert await metadata_store.get_attempt("no-such-attempt") is None, (
            "get_attempt of an attempt that does not exist must be None"
        )
        first = _attempt_record(keeps, "attempt-1")
        assert await metadata_store.create_attempt(first) == "attempt-1"
        row = await metadata_store.get_attempt("attempt-1")
        assert row is not None and row.status is Status.INIT and row.started_at is None and row.completed_at is None
        assert row.settings == first.settings, "settings must come back as the dict that went in"
        assert row.created_at.tzinfo is not None and row.attempt == 1 and row.depth == 1 and row.job_id == keeps
        assert (row.agent_hash, row.system_prompt_hash, row.tools_hash) == (
            first.agent_hash,
            first.system_prompt_hash,
            first.tools_hash,
        )
        await metadata_store.start_attempt("attempt-1")
        row = await metadata_store.get_attempt("attempt-1")
        assert row is not None and row.status is Status.RUNNING and row.started_at is not None
        assert row.started_at >= row.created_at - timedelta(seconds=1)
        await metadata_store.finish_attempt(
            "attempt-1",
            AttemptFinish(
                status=Status.SUCCESS,
                output_hash=_hash("out"),
                input_tokens=5,
                output_tokens=7,
                latency_ms=12.5,
                reported_model_name="reported",
            ),
        )
        row = await metadata_store.get_attempt("attempt-1")
        assert row is not None and row.status is Status.SUCCESS and row.completed_at is not None
        assert (row.input_tokens, row.output_tokens, row.latency_ms) == (5, 7, 12.5)
        assert (row.output_hash, row.reported_model_name) == (_hash("out"), "reported")
        try:
            await metadata_store.finish_attempt("no-such-attempt", AttemptFinish(status=Status.FAILED))
        except LookupError:
            pass
        else:
            raise AssertionError("finish_attempt of an attempt that does not exist must raise LookupError")
        try:
            await metadata_store.create_attempt(_attempt_record("no-such-job", "attempt-x"))
        except Exception:
            assert await metadata_store.get_attempt("attempt-x") is None, (
                "an attempt of a job that does not exist must not be written"
            )
        else:
            raise AssertionError("create_attempt with a job that does not exist must raise")

        # the launch tree, and the order
        await metadata_store.create_attempt(
            _attempt_record(keeps, "attempt-2", run_id="run-A", parent_attempt_id="attempt-1", depth=2)
        )
        await metadata_store.create_attempt(
            _attempt_record(keeps, "attempt-3", run_id="run-A", attempt=2, thread_id="t-1")
        )
        await metadata_store.create_attempt(_attempt_record(None, "attempt-4"))
        await metadata_store.finish_attempt(
            "attempt-3",
            AttemptFinish(status=Status.FAILED, error_type="RuntimeError", error_hash=_hash("no"), latency_ms=1.0),
        )
        everything = await metadata_store.list_attempts()
        assert [r.attempt_id for r in everything] == ["attempt-1", "attempt-2", "attempt-3", "attempt-4"], (
            "rows come in the order made"
        )
        assert [r.seq for r in everything] == sorted(r.seq for r in everything)
        assert [r.attempt_id for r in await metadata_store.list_attempts(job_id=keeps)] == [
            "attempt-1",
            "attempt-2",
            "attempt-3",
        ]
        assert [r.attempt_id for r in await metadata_store.list_attempts(run_id="run-A")] == ["attempt-2", "attempt-3"]
        assert [r.attempt_id for r in await metadata_store.list_attempts(job_id=keeps, run_id="run-A")] == [
            "attempt-2",
            "attempt-3",
        ]
        third = await metadata_store.get_attempt("attempt-3")
        assert third is not None and (third.error_type, third.error_hash) == ("RuntimeError", _hash("no"))
        assert third.thread_id == "t-1" and third.attempt == 2
        second = await metadata_store.get_attempt("attempt-2")
        assert second is not None and (second.parent_attempt_id, second.depth) == ("attempt-1", 2)

        # finding a step to reuse: the first successful top-level run of the job with this agent and this input
        found = await metadata_store.find_reusable_attempt(keeps, _hash("agent"), _hash("input"), None)
        assert found is not None and found.attempt_id == "attempt-1"
        assert await metadata_store.find_reusable_attempt(keeps, _hash("other agent"), _hash("input"), None) is None
        assert await metadata_store.find_reusable_attempt(keeps, _hash("agent"), _hash("other input"), None) is None
        assert await metadata_store.find_reusable_attempt(job_id, _hash("agent"), _hash("input"), None) is None, (
            "another job's runs do not match"
        )
        await metadata_store.finish_attempt("attempt-2", AttemptFinish(status=Status.SUCCESS))
        found = await metadata_store.find_reusable_attempt(keeps, _hash("agent"), _hash("input"), None)
        assert found is not None and found.attempt_id == "attempt-1", (
            "an attempt launched by an agent (depth 2) is never reused"
        )
        await metadata_store.create_attempt(_attempt_record(keeps, "attempt-5", agent_hash=_hash("agent 2")))
        assert await metadata_store.find_reusable_attempt(keeps, _hash("agent 2"), _hash("input"), None) is None, (
            "only a SUCCESS run matches"
        )

        await _check_identity_hash(metadata_store)
        await _check_one_identity_per_job(metadata_store)

        await _check_job_events(metadata_store)

        await _check_taking_a_job(metadata_store)

        await _check_job_lease(metadata_store)

        await _check_takeover(metadata_store)

        await _check_trigger_jobs(metadata_store)

        await _check_queued_at(metadata_store)

        await _check_stuck_jobs(metadata_store)

        await _check_groups(metadata_store)

        await _check_creates_together(metadata_store)

        await _check_steps_together(metadata_store)

        await _check_failure_beside_writes(metadata_store)


class MemoryQueue(JobQueue):
    """A `JobQueue` in memory: nothing survives the process. For tests, and the smallest example of the class. A received message
    is leased for `lease` seconds (pass a very short one in a test): if it is not acked, nacked or extended in time, it is
    delivered again with a higher `delivery_count`. A nacked one is delivered again after `nack_delay` seconds. There is no limit
    on redeliveries."""

    def __init__(self, lease: float = 60.0, *, nack_delay: float = 30.0) -> None:
        if lease <= 0:
            raise ValueError("lease must be positive")
        if nack_delay <= 0:
            raise ValueError("nack_delay must be positive")
        self.lease = lease
        self.nack_delay = nack_delay
        self._seq = 0
        self._ready: list[tuple[int, int, JobMessage]] = []  # seq, deliveries so far, message
        self._claimed: dict[str, tuple[int, int, JobMessage, float]] = {}  # token -> seq, count, message, lease ends
        self._nacked: list[tuple[int, int, JobMessage, float]] = []  # seq, count, message, pause ends

    async def enqueue(self, message: JobMessage) -> None:
        self._seq += 1
        self._ready.append((self._seq, 0, message.model_copy(deep=True)))

    def _expire(self, moment: float) -> None:
        for token, (seq, count, message, ends) in list(self._claimed.items()):
            if ends <= moment:  # its receiver went quiet: available again, in its place
                del self._claimed[token]
                self._ready.append((seq, count, message))
        for item in list(self._nacked):
            seq, count, message, ends = item
            if ends <= moment:  # its pause is over
                self._nacked.remove(item)
                self._ready.append((seq, count, message))
        self._ready.sort(key=lambda item: item[0])

    async def receive(self, timeout: float) -> Delivery | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            self._expire(loop.time())
            if self._ready:
                seq, count, message = self._ready.pop(0)  # a claim is one step: no other receiver can take it too
                count += 1
                token = f"{seq}:{count}"
                self._claimed[token] = (seq, count, message, loop.time() + self.lease)
                return Delivery(message=message.model_copy(deep=True), token=token, delivery_count=count)
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.005, remaining))

    async def ack(self, delivery: Delivery) -> None:
        self._claimed.pop(delivery.token, None)  # a stale token is not a claim any more: nothing happens

    async def nack(self, delivery: Delivery) -> None:
        claimed = self._claimed.pop(delivery.token, None)
        if claimed is not None:
            seq, count, message, _ = claimed
            self._nacked.append((seq, count, message, asyncio.get_running_loop().time() + self.nack_delay))

    async def extend(self, delivery: Delivery) -> None:
        claimed = self._claimed.get(delivery.token)
        if claimed is not None:
            seq, count, message, _ = claimed
            self._claimed[delivery.token] = (seq, count, message, asyncio.get_running_loop().time() + self.lease)


async def check_queue(make_queue: Callable[[float], JobQueue | Awaitable[JobQueue]]) -> None:
    """Run the `JobQueue` contract against a queue. `make_queue(lease)` returns a fresh, empty queue whose lease is `lease`
    seconds (it may be async): the kit uses a short one to see a message come back, and needs a queue that delivers a message at
    least three times. It waits for a `nack`ed message up to the lease it asked for (30 seconds), so the queue under test pauses
    no longer than that: set a short pause in `make_queue` to make the kit quick. It does not check the pause itself: a
    queue that delivers a `nack`ed message at once passes. Raises `AssertionError` that says which rule a
    queue breaks.

        async def test_my_queue():
            await check_queue(lambda lease: MyQueue(visibility_timeout=lease))
    """

    async def fresh(lease: float = 30.0) -> JobQueue:
        made = make_queue(lease)
        return await made if isinstance(made, Awaitable) else made

    def message(n: int, **input: Any) -> JobMessage:
        return JobMessage(job_id=f"job-{n}", job_name="shout", input=input or {"n": n})

    queue = await fresh()
    assert await queue.receive(0.05) is None, "receive on an empty queue must return None after the timeout"

    payload = {"text": "héllo", "n": 3, "ok": True, "none": None, "list": [1, 2.5, "x"], "nested": {"é": ["ü"]}}
    await queue.enqueue(JobMessage(job_id="job-a", job_name="shout", input=payload))
    got = await queue.receive(1.0)
    assert got is not None, "a message that was enqueued must be received"
    assert got.message == JobMessage(job_id="job-a", job_name="shout", input=payload), (
        "the message must come back equal as JSON"
    )
    assert await queue.receive(0.05) is None, (
        "a received message must be invisible to other receivers until it is acked or nacked"
    )
    await queue.ack(got)
    assert await queue.receive(0.05) is None, "an acked message must be gone"

    # `==` takes 2 for 2.0, and a worker compares the hash of the input (docs/specs/submitted-jobs.md#a-second-message)
    exact: dict[str, Any] = {
        "floats": [2.0, -2.0, 0.1, 1e16],
        "integers": [2, 0, 2**53 + 1, -(2**63), 2**64 + 1],
        "flags": [True, False, None, 1, 0],
        "nested": {"b": {"a": [{"z": 2.0, "a": []}, [[3.0], {}]]}},
        "list": [3, 1, 2, 1],
        "text": ["héllo 中文 𝄞", "e\u0301", "\u00e9", '"\\\n\t', ""],
        "clé ü": "2.0",
    }
    await queue.enqueue(JobMessage(job_id="job-h", job_name="shout", input=exact))
    got = await queue.receive(1.0)
    assert got is not None and json_input_hash(got.message.input) == json_input_hash(exact), (
        "the input hash of a received message must be the hash of what was sent: the input must come back exactly "
        "(2.0 not as 2, large integers in full, lists in their order, text unchanged)"
    )
    await queue.ack(got)

    carrier = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01", "tracestate": "ftw=é"}
    await queue.enqueue(JobMessage(job_id="job-t", job_name="shout", input={"n": 1}, trace_context=carrier))
    got = await queue.receive(1.0)
    assert got is not None and got.message.trace_context == carrier, "the trace context must come back unchanged"
    await queue.ack(got)
    await queue.enqueue(message(0))
    got = await queue.receive(1.0)
    assert got is not None and got.message.trace_context == {}, "a message without a trace context has an empty one"
    await queue.ack(got)

    identity = {"user_id": "u-1", "tenant": "é", "roles": ["a", "b"], "nested": {"n": [1, 2]}}
    await queue.enqueue(
        JobMessage(job_id="job-i", job_name="shout", input={"n": 1}, identity=identity, identity_kind="Teacher")
    )
    got = await queue.receive(1.0)
    assert got is not None and got.message.identity == identity, "the identity must come back unchanged"
    assert got.message.identity_kind == "Teacher", "the kind of the identity must come back unchanged"
    await queue.ack(got)
    await queue.enqueue(message(0))
    got = await queue.receive(1.0)
    assert got is not None and got.message.identity is None, "a message without an identity has none"
    assert got.message.identity_kind is None, "a message without an identity has no kind"
    await queue.ack(got)

    queue = await fresh()
    for n in range(5):
        await queue.enqueue(message(n))
    order = []
    for _ in range(5):
        delivery = await queue.receive(1.0)
        assert delivery is not None
        order.append(delivery.message.job_id)
        await queue.ack(delivery)
    assert order == [f"job-{n}" for n in range(5)], "messages must come out in the order they went in"

    # nack gives the message back: it is delivered again, after the queue's pause. Only ack removes a message
    held_for = 30.0
    queue = await fresh(held_for)
    await queue.enqueue(message(1))
    first = await queue.receive(1.0)
    assert first is not None
    await queue.nack(first)
    again = await queue.receive(held_for)
    assert again is not None and again.message == first.message, (
        f"a nacked message must be delivered again, and it did not come back within the {held_for:g} seconds of the lease "
        "that the kit asked for: nack must not remove it, and a queue under test pauses no longer than that"
    )
    assert again.delivery_count == 2, "a message that is delivered again after a nack must have a higher delivery_count"
    await queue.ack(again)

    # the lease: a message whose receiver goes quiet comes back, with a higher delivery count
    lease = 0.4
    queue = await fresh(lease)
    await queue.enqueue(message(1))
    first = await queue.receive(1.0)
    assert first is not None and first.delivery_count == 1, "the first delivery of a message has a delivery_count of 1"
    assert await queue.receive(0.05) is None, "a message must be invisible to other receivers while its lease lasts"
    again = await queue.receive(lease * 6)
    assert again is not None and again.message.job_id == "job-1", (
        "a message that is not acked, nacked or extended must be delivered again when its lease ends"
    )
    assert again.delivery_count == 2, "a message that is delivered again must have a higher delivery_count"
    await queue.ack(again)
    await asyncio.sleep(lease * 1.5)
    assert await queue.receive(0.05) is None, "an acked message must never come back, not after its lease either"

    # extend keeps the message with its receiver
    queue = await fresh(lease)
    await queue.enqueue(message(1))
    held = await queue.receive(1.0)
    assert held is not None
    for _ in range(6):  # three leases' worth of time, renewed every half lease
        await asyncio.sleep(lease / 2)
        await queue.extend(held)
        assert await queue.receive(0.01) is None, "a message whose lease is extended must not be delivered again"
    await queue.ack(held)

    # a stale delivery has no effect on the delivery that replaced it
    queue = await fresh(lease)
    await queue.enqueue(message(1))
    stale = await queue.receive(1.0)
    assert stale is not None
    current = await queue.receive(lease * 6)
    assert current is not None and current.delivery_count == 2
    for stale_call in (queue.ack(stale), queue.extend(stale), queue.nack(stale)):
        try:  # a queue may refuse a stale delivery with an error, or ignore it; either is fine
            await stale_call
        except Exception:  # noqa: S110
            pass
    third = await queue.receive(lease * 6)
    assert third is not None and third.message.job_id == "job-1" and third.delivery_count == 3, (
        "a stale ack, nack or extend must not remove the message, or extend the lease of the delivery that replaced it"
    )
    await queue.ack(third)

    queue = await fresh()
    await queue.enqueue(message(1))
    await queue.enqueue(message(2))
    a, b = await asyncio.gather(queue.receive(1.0), queue.receive(1.0))
    assert a is not None and b is not None, "two receivers of two messages must both get one"
    assert {a.message.job_id, b.message.job_id} == {"job-1", "job-2"}, (
        "two concurrent receivers must get different messages"
    )
    assert a.token != b.token, "two deliveries must have different tokens"
    await queue.ack(a)
    await queue.ack(b)

    queue = await fresh()
    await asyncio.gather(*(queue.enqueue(message(n)) for n in range(40)))
    seen: list[str] = []

    async def worker() -> None:
        while (delivery := await queue.receive(0.1)) is not None:
            seen.append(delivery.message.job_id)
            await queue.ack(delivery)

    await asyncio.gather(*(worker() for _ in range(4)))
    assert sorted(seen) == sorted(f"job-{n}" for n in range(40)), (
        "many concurrent enqueues must each be delivered exactly once"
    )


async def check_schedule_store(
    make_store: "Callable[[list[DueSchedule]], ScheduleStore | Awaitable[ScheduleStore]]",
    samples: "Sequence[DueSchedule]",
    *,
    pause: Callable[[Any, str], Any] | None,
    break_schedule: Callable[[Any, str], Any] | None,
) -> None:
    """Run the `ScheduleStore` contract against a store. **What a sample holds must come back**, so the kit puts no limit on how your
    table looks: it makes no job, input or identity of its own, it sets only `next_due` and `last_job_id`.

    `samples` are at least four `DueSchedule`s with different ids, as your application would have them (its jobs, inputs, identity
    type, timing and limits). Give samples that differ in everything that your application lets differ (two users, an interval in
    hours and one in days, a limit and none): the kit checks only what they show. Times are set in whole seconds.

    `make_store(schedules)` (it may be async) returns a fresh store that is **open** and holds exactly these `DueSchedule`s, none of
    them paused; the kit closes it. `pause(store, schedule_id)` pauses one stored schedule, and `break_schedule(store, schedule_id)`
    spoils one stored row (a job name that nothing knows, say); either may be async, and either may be `None` for a store that cannot,
    so that skipping a check is deliberate. Raises `AssertionError` that says which rule a store breaks, and `ValueError` for
    samples that cannot be used. Needs the `scheduler` extra.

        async def test_my_store():
            await check_schedule_store(make_store, samples, pause=pause, break_schedule=break_one)
    """
    if len(samples) < 4 or len({item.id for item in samples}) != len(samples):
        raise ValueError("give at least four samples, with different ids")
    base = datetime(2020, 1, 1, 8, 0, tzinfo=UTC)
    now = base + timedelta(days=10)
    later = base + timedelta(days=20)
    # made in an order that is neither that of the ids nor that of the times: the first one is due on day 2, the second is not due yet
    days = [2.0, 15.0, 1.0, 3.0, *(3 + (n + 1) / 100 for n in range(len(samples) - 4))]
    given = [
        item.model_copy(
            update={
                "next_due": base + timedelta(seconds=round(day * 86400)),
                "last_job_id": "job-before" if n == 0 else None,
            }
        )
        for n, (item, day) in enumerate(zip(samples, days, strict=True))
    ]
    by_id = {item.id: item for item in given}
    first, future, front = given[0].id, given[1].id, given[2].id
    order = [item.id for item in sorted(given, key=lambda item: item.next_due) if item.next_due <= now]
    assert future not in order and front == order[0] and first in order

    @contextlib.asynccontextmanager
    async def fresh(items: "Sequence[DueSchedule] | None" = None) -> AsyncGenerator[Any]:
        made = make_store(list(given if items is None else items))
        store = await made if isinstance(made, Awaitable) else made
        try:
            yield store
        finally:
            await store.close()

    async def ids(store: Any, at: datetime = now, limit: int = 100) -> list[str]:
        return [item.id for item in await store.due(at, limit)]

    def fields(item: "DueSchedule") -> dict[str, Any]:
        values = {name: getattr(item, name) for name in type(item).model_fields}
        values["job"] = as_job(item.job).name
        values["input"] = item.input.model_dump(mode="json")
        return values

    async def called(function: Callable[[Any, str], Any], store: Any, schedule_id: str) -> None:
        done = function(store, schedule_id)
        if isinstance(done, Awaitable):
            await done

    async with fresh() as store:
        assert await ids(store) == order, (
            f"due returns the schedules with next_due <= now, the longest due first, and no other: got {await ids(store)}, wanted {order}"
        )
        assert await ids(store, limit=2) == order[:2], "due returns at most `limit`, the longest due"
        assert await ids(store, base) == [], "a schedule whose next_due is after now is not due"
        assert await ids(store, by_id[front].next_due) == [front], "next_due equal to now is due"
        found = await store.due(later, 100)
        assert {item.id for item in found} == set(by_id), (
            f"every schedule is due at the end of time: got {[i.id for i in found]}"
        )
        for item in found:
            came = fields(item)
            wrong = [name for name, value in fields(by_id[item.id]).items() if came[name] != value]
            assert not wrong, (
                f"due returns a schedule as it was stored: {item.id} came back with a different {', '.join(wrong)} "
                f"(got {', '.join(f'{n}={came[n]!r}' for n in wrong)})"
            )

        was = by_id[front].next_due
        assert await store.advance(front, was - timedelta(seconds=1), later, "job-1") is False, (
            "advance returns False when next_due is not the expected one"
        )
        assert await ids(store) == order, "a refused advance changes nothing"
        assert await store.advance(front, was, later, "job-1") is True, "advance returns True when it moved it"
        assert await ids(store) == order[1:], "a schedule that was advanced is no longer due"
        assert await store.advance(front, was, later + timedelta(days=1), "job-2") is False, (
            "advance works once for one expected time"
        )
        after = {item.id: item for item in await store.due(later, 100)}
        assert after[front].next_due == later and after[front].last_job_id == "job-1", (
            "advance sets next_due, and job_id becomes last_job_id"
        )
        assert await store.advance(front, later, later + timedelta(days=1), None) is True
        after = {item.id: item for item in await store.due(later + timedelta(days=1), 100)}
        assert after[front].last_job_id == "job-1", "advance with job_id=None leaves last_job_id as it is"

    async with fresh(given[1:]) as store:  # the first one is not in this store
        assert await store.advance(first, by_id[first].next_due, later, None) is False, (
            "advance returns False for a schedule that does not exist"
        )

    for target, other in ((0, 1), (1, 0)):  # two schedules with one next_due: advance moves the one that it is asked to
        same = [item.model_copy(update={"next_due": base}) for item in given[:2]]
        async with fresh(same) as store:
            assert await store.advance(same[target].id, base, later, "job-1") is True, "advance moves a schedule"
            left = await store.due(now, 10)
            assert [item.id for item in left] == [same[other].id] and left[0].last_job_id == same[other].last_job_id, (
                "advance moves only the schedule with the id that it is given, and not another with the same next_due"
            )

    async with fresh() as store:
        results = await _together(
            "advance is atomic", *(store.advance(front, by_id[front].next_due, later, f"job-{n}") for n in range(8))
        )
        assert sorted(results) == [False] * 7 + [True], (
            f"of calls made together with one expected time, exactly one advances: got {results}"
        )
        kept = {item.id: item for item in await store.due(later, 100)}[front].last_job_id
        assert kept == f"job-{results.index(True)}", "last_job_id is that of the call that advanced"

    if pause is not None:
        async with fresh() as store:
            await called(pause, store, front)
            assert await ids(store) == order[1:], "a paused schedule is not due"
            assert await ids(store, limit=1) == order[1:2], "a paused schedule takes no place in `limit`"

    if break_schedule is not None:
        async with fresh() as store:
            for broken in order[:2]:  # the two at the front
                await called(break_schedule, store, broken)
            for _ in range(2):
                try:
                    found = await ids(store, limit=1)
                except Exception as exc:
                    raise AssertionError(
                        f"a broken schedule must not make due fail: {type(exc).__name__}: {exc}"
                    ) from exc
                assert found == order[2:3], f"broken schedules must not hide the others: due(limit=1) gave {found}"


class _RecordingScope(Scope):
    def __init__(self, observer: "RecordingObserver", kind: str):
        self._observer = observer
        self._kind = kind

    async def finish(self, end: JobEnd | AttemptEnd) -> None:
        self._observer.events.append((f"{self._kind}.finish", end))


class RecordingObserver(Observer):
    """An `Observer` that keeps what it hears, as `(hook, record)` pairs in `events`, for tests. It asks for no content:
    use `RecordingContentObserver` for one that does."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.carrier: dict[str, str] | None = None  # what `submitted` returns

    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    def records(self, name: str) -> list[Any]:
        return [record for hook, record in self.events if hook == name]

    @contextlib.asynccontextmanager
    async def _scope(self, kind: str, start: Any) -> AsyncGenerator[Scope]:
        self.events.append((f"{kind}.enter", start))
        yield _RecordingScope(self, kind)
        self.events.append((f"{kind}.exit", None))

    def job(self, start: JobStart) -> AbstractAsyncContextManager[Scope]:
        return self._scope("job", start)

    def attempt(self, start: AttemptStart) -> AbstractAsyncContextManager[Scope]:
        return self._scope("attempt", start)

    async def reused(self, run: RunReused) -> None:
        self.events.append(("reused", run))

    async def model_call_started(self, call: ModelCallStart) -> None:
        self.events.append(("model_call_started", call))

    async def model_call_finished(self, call: ModelCallEnd) -> None:
        self.events.append(("model_call_finished", call))

    async def tool_call_started(self, call: ToolCallStart) -> None:
        self.events.append(("tool_call_started", call))

    async def tool_call_finished(self, call: ToolCallEnd) -> None:
        self.events.append(("tool_call_finished", call))

    async def submitted(self, job: JobSubmitted) -> Mapping[str, str] | None:
        self.events.append(("submitted", job))
        return self.carrier


class RecordingContentObserver(RecordingObserver):
    capture_content = True


async def check_observer(make_observer: Callable[[], Observer | Awaitable[Observer]]) -> None:
    """Run the `Observer` contract against an observer: every hook accepts its record and fails nothing, a scope can be entered,
    finished and left, `submitted` returns nothing or a mapping of strings, and no hook changes the record it was given. Raises
    `AssertionError` that says which rule an observer breaks.

        async def test_my_observer():
            await check_observer(lambda: MyObserver(...))
    """
    made = make_observer()
    observer = await made if inspect.isawaitable(made) else made
    assert isinstance(observer, Observer), "an observer is a subclass of Observer"
    assert isinstance(observer.capture_content, bool), "capture_content is True or False"

    job = JobStart(job_id="job-1", name="job", version="1", job_hash=_hash("job"), input_hash=_hash("in"))
    attempt = AttemptStart(
        attempt_id="attempt-1",
        run_id="run-1",
        attempt=1,
        max_attempts=3,
        job_id="job-1",
        agent_name="agent",
        agent_version="1",
        agent_hash=_hash("agent"),
        provider="fake",
        model="fake-model",
    )
    job_end = JobEnd(status=Status.SUCCESS)
    attempt_end = AttemptEnd(status=Status.SUCCESS, final=True, input_tokens=3, output_tokens=2)
    events: list[tuple[str, Any]] = [
        (
            "reused",
            RunReused(
                attempt_id="attempt-2",
                run_id="run-1",
                reused_from_attempt_id="attempt-0",
                agent_name="agent",
                agent_version="1",
                agent_hash=_hash("agent"),
            ),
        ),
        (
            "model_call_started",
            ModelCallStart(call_id="m-1", attempt_id="attempt-1", provider="fake", model="fake-model"),
        ),
        ("model_call_finished", ModelCallEnd(call_id="m-1", attempt_id="attempt-1", input_tokens=3, output_tokens=2)),
        ("tool_call_started", ToolCallStart(call_id="t-1", attempt_id="attempt-1", tool_name="tool")),
        ("tool_call_finished", ToolCallEnd(call_id="t-1", attempt_id="attempt-1", tool_name="tool")),
    ]
    before = [record.model_dump() for record in (job, attempt, job_end, attempt_end, *(r for _, r in events))]

    async with observer.job(job) as scope:
        assert isinstance(scope, Scope), "job() yields a Scope"
        async with observer.attempt(attempt) as attempt_scope:
            assert isinstance(attempt_scope, Scope), "attempt() yields a Scope"
            for hook, record in events:
                assert await getattr(observer, hook)(record) is None, f"{hook} returns nothing"
            await attempt_scope.finish(attempt_end)
        await scope.finish(job_end)
    carrier = await observer.submitted(JobSubmitted(job_id="job-1", name="job"))
    assert carrier is None or all(isinstance(k, str) and isinstance(v, str) for k, v in carrier.items()), (
        "submitted returns nothing, or a mapping of strings"
    )

    after = [record.model_dump() for record in (job, attempt, job_end, attempt_end, *(r for _, r in events))]
    assert before == after, "no hook changes the record it was given"
