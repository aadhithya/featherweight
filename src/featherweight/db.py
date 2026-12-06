"""The run log: what featherweight keeps of the orchestration, and the abstract class that a database implements.

The log is metadata only: jobs, and one row per attempt of an agent, with status, tokens, timing, the launch tree and hashes.
It never holds an input, an output, a message or the text of an error (see docs/specs/persistence.md). `MetadataStore` is the
abstract class; `SqliteMetadataStore` (local development) and `PostgresMetadataStore` (deployment) implement it. Records go in and rows
come out as Pydantic models, so the same constraints hold whatever the database is.
"""

import logging
import os
import uuid
from abc import ABC, abstractmethod
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from featherweight.models import Status

logger = logging.getLogger(__name__)

HASH = r"^[0-9a-f]{64}$"  # a SHA-256, in hex
TERMINAL = (Status.SUCCESS, Status.FAILED, Status.CANCELLED)


def new_id() -> str:
    return uuid.uuid4().hex


def default_db_path() -> Path:
    return Path(os.environ.get("FTW_DB_PATH", "featherweight.db"))


def now() -> datetime:
    return datetime.now(UTC)


class _Model(BaseModel):
    """What a caller writes: a field that it does not have is a mistake, and is refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class _Row(_Model):
    """What is read from a database. A column that it does not know is ignored, so that a process that is still running can read
    rows after a newer version added a column (docs/specs/persistence.md#upgrading-without-stopping)."""

    model_config = ConfigDict(extra="ignore")


class AttemptRecord(_Model):
    """What is known when an attempt is created. There is no input in it: only its hash."""

    attempt_id: str
    run_id: str
    attempt: int = Field(ge=1)
    job_id: str | None = None
    parent_attempt_id: str | None = None
    depth: int = Field(default=1, ge=1)
    agent_name: str
    agent_version: str
    agent_hash: str = Field(pattern=HASH)
    system_prompt_hash: str = Field(pattern=HASH)
    tools_hash: str = Field(pattern=HASH)
    provider: str
    model_name: str
    reasoning: str  # the effort or thinking level, as a short label
    settings: dict[str, Any]  # all the model settings
    input_hash: str = Field(pattern=HASH)
    identity_hash: str | None = Field(default=None, pattern=HASH)  # the hash of the run's identity; None: it had none
    reused_from_attempt_id: str | None = None
    job_execution: int | None = (
        None  # the execution of the job that makes it; None: the job's `executions` when the run is created
    )
    thread_id: str | None = None  # a streaming run: the conversation the client named
    group_id: str | None = None  # the application's label on a run that is in no job (docs/specs/runner.md#groups)


class JobRecord(_Model):
    """What a new job is written from (`insert_job`, `insert_or_find_job`). A field that does not apply is `None`. A field that is
    added later has a default, so that it changes no signature of a `MetadataStore` (docs/specs/persistence.md#groups)."""

    job_id: str
    name: str
    resumed_from: str | None = None
    resumable: bool = False
    job_version: str | None = None
    job_hash: str | None = None
    input_hash: str | None = None
    parent_attempt_id: str | None = None  # a background job: the attempt that starts it
    trigger_source: str | None = None  # a job made for a trigger, and which one
    trigger_id: str | None = None
    scheduled_for: datetime | None = None  # in UTC


class AttemptFinish(_Model):
    """What is known when an attempt ends. There is no output and no error text in it: only hashes and the error's type."""

    status: Status
    output_hash: str | None = Field(default=None, pattern=HASH)
    error_type: str | None = None
    error_hash: str | None = Field(default=None, pattern=HASH)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    latency_ms: float | None = Field(default=None, ge=0)
    reported_model_name: str | None = None

    @model_validator(mode="after")
    def _terminal(self) -> Self:
        if self.status not in TERMINAL:
            raise ValueError(f"a run ends as SUCCESS, FAILED or CANCELLED, not {self.status.value}")
        if (self.error_type is None) != (self.error_hash is None):
            raise ValueError("error_type and error_hash go together")
        return self


class JobRow(_Row):
    job_id: str
    name: str
    status: Status
    resumable: bool
    resumed_from: str | None
    parent_attempt_id: str | None  # a background job: the attempt that started this job; None for any other job
    job_version: str | None  # the version of the job class that it runs; None for a job made without one
    job_hash: str | None  # the hash of the job's declaration; None for a job made without a job class
    input_hash: str | None  # a submitted job: the hash of its input
    trigger_source: str | None  # a job made for a trigger: where it came from; None for any other job
    trigger_id: str | None  # and which one; None for any other job
    scheduled_for: datetime | None  # the time a scheduled run was meant for, in UTC; None when it is not one
    queued_at: datetime | None  # when it was first confirmed to be queued; None: not confirmed
    cancel_requested: bool
    worker_id: str | None  # the worker that runs it (the last one, once it ended); None while it is queued
    lease_expires_at: (
        datetime | None
    )  # when the worker's lease on it ends; None for a job that has none (queued, final, or run in-process)
    executions: int  # how many times a worker started it: 1 for the first
    error_type: str | None
    error_hash: str | None
    created_at: datetime
    started_at: datetime | None  # when it began to run (cleared when it goes back to the queue)
    completed_at: datetime | None


class StuckReason(StrEnum):
    """Why a job is stuck: no worker is working on it (docs/specs/submitted-jobs.md#stuck-jobs)."""

    WORKER_LOST = (
        "WORKER_LOST"  # `RUNNING`, with a lease that has expired: the age is counted from when the lease ended
    )
    NOT_CONFIRMED_QUEUED = (
        "NOT_CONFIRMED_QUEUED"  # `INIT`, no `queued_at`, never started: counted from when it was created
    )


class JobOwner(_Model):
    """Who owns a running job: the worker, and which execution of the job it is. The writes of a running job are conditional on
    both, in the statement itself, so that a worker that lost the job cannot change it."""

    worker_id: str
    executions: int = Field(ge=1)


class JobLost(Exception):
    """A write for a job that is not this worker's any more: another worker took it over, or it ended, or it was put back in the
    queue. Nothing was written. The worker that gets it stops the job and writes nothing more to it."""


_RUN_LOG_ERROR = "_featherweight_run_log_error"  # the mark on an exception of a call of ours to the run log


@contextmanager
def run_log_call() -> Generator[None]:
    """Around a call of featherweight's own to the run log: an error that comes out of it is marked, so that a worker can tell it
    from an error of the job's code (`is_run_log_error`). The exception itself is not changed or wrapped, and nothing is asked of a
    `MetadataStore`. `LookupError`, `ValueError` and `JobLost` are the answers of the `MetadataStore` contract, not a failing run log."""
    try:
        yield
    except (LookupError, ValueError, JobLost):
        raise
    except Exception as exc:
        setattr(exc, _RUN_LOG_ERROR, True)
        raise


def is_run_log_error(exc: BaseException) -> bool:
    """Whether `exc` is an error of a `run_log_call`: itself, one that it was raised `from`, or one in its exception group (a
    `TaskGroup` of the job raises one)."""
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, _RUN_LOG_ERROR, False):
            return True
        pending.append(current.__cause__)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
    return False


async def cancel_unfinished_attempts(
    metadata_store: "MetadataStore", job_id: str, last_execution: int | None = None
) -> None:
    """Finish as `CANCELLED` the attempts of a lost execution of a job: those that were never finished, of `last_execution` and
    earlier ones (every one, without it). It never raises: what fails is logged, and the caller goes on."""
    try:
        attempts = await metadata_store.list_attempts(job_id=job_id)
    except Exception:
        logger.exception("attempts_not_closed job_id=%s", job_id)
        return
    for row in attempts:
        if row.status in TERMINAL:
            continue
        if last_execution is not None and row.job_execution is not None and row.job_execution > last_execution:
            continue  # of a later execution: another worker's
        try:
            await metadata_store.finish_attempt(row.attempt_id, AttemptFinish(status=Status.CANCELLED))
        except Exception:
            logger.exception("attempt_not_closed job_id=%s attempt_id=%s", job_id, row.attempt_id)


EventType = Literal["queued", "running", "succeeded", "failed", "cancelled", "cancel_requested", "lost"]
# The event that a new status makes.
STATUS_EVENT: dict[Status, EventType] = {
    Status.INIT: "queued",
    Status.RUNNING: "running",
    Status.SUCCESS: "succeeded",
    Status.FAILED: "failed",
    Status.CANCELLED: "cancelled",
}
FINAL_EVENTS: tuple[EventType, ...] = ("succeeded", "failed", "cancelled")
FINAL = (Status.SUCCESS, Status.FAILED, Status.CANCELLED)


class JobEvent(_Row):
    """A change in the life of a job. Metadata only: no content."""

    seq: int  # monotonic across all jobs
    job_id: str
    type: EventType
    status: Status
    error_type: str | None = None
    error_hash: str | None = None
    at: datetime


class AttemptRow(_Row):
    seq: int
    attempt_id: str
    run_id: str
    attempt: int
    job_id: str | None
    parent_attempt_id: str | None
    depth: int
    agent_name: str
    agent_version: str
    agent_hash: str
    system_prompt_hash: str
    tools_hash: str
    provider: str
    model_name: str
    reported_model_name: str | None
    reasoning: str
    settings: dict[str, Any]
    input_hash: str
    identity_hash: str | None = None  # the hash of the run's identity; None: it had none
    output_hash: str | None
    reused_from_attempt_id: str | None
    job_execution: int | None  # the execution of the job that made the run (its `executions` then); None without a job
    thread_id: str | None
    group_id: str | None = None  # the group of a run that is in no job
    status: Status
    error_type: str | None
    error_hash: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class MetadataStore(ABC):
    """The run log. Subclass it to keep the log in a database of your own: write every abstract method, and run
    `featherweight.testing.check_metadata_store` against it. The schema is documented in docs/specs/persistence.md.

    Rows come back in the order they were made. Timestamps are timezone-aware `datetime`s: convert what your database stores.

    **Calls can be concurrent:** a worker that runs several jobs calls its database at the same time, and a call that fails must
    not undo what another one wrote. How an implementation keeps its calls apart is its own business.
    """

    def _publish(self, event: JobEvent) -> None:
        """Say that an event was written, once its transaction has committed, so that the streams of this process read the
        table at once. An implementation calls it after every event it writes; it needs nothing else for them. (Streams in other
        processes find it when they next poll.)"""
        from featherweight.events import hub_for

        hub_for(self).publish(event)

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @abstractmethod
    async def connect(self) -> None:
        """Open the database and bring its schema up to date (the migrations)."""

    @abstractmethod
    async def close(self) -> None: ...

    # jobs

    async def create_job(
        self,
        name: str,
        job_id: str | None = None,
        *,
        resume_from: str | None = None,
        resumable: bool = False,
        job_version: str | None = None,
        job_hash: str | None = None,
        input_hash: str | None = None,
        parent_attempt_id: str | None = None,
    ) -> str:
        """Create a job. `resumable=True` keeps the outputs of its steps (in the runner's result store), so that a later job
        can resume it; it is decided here, before the pipeline runs.

        With `resume_from`, the job resumes that one: its runs may reuse the successful steps of it. The old job must have
        been resumable, or nothing was kept and `ValueError` says so. A job that resumes another is resumable itself, so that
        a third attempt is possible.
        """
        resumable = await self._resumable(resume_from, resumable)
        return await self.insert_job(
            JobRecord(
                job_id=job_id or new_id(),
                name=name,
                resumed_from=resume_from,
                resumable=resumable,
                job_version=job_version,
                job_hash=job_hash,
                input_hash=input_hash,
                parent_attempt_id=parent_attempt_id,
            )
        )

    async def _resumable(self, resume_from: str | None, resumable: bool) -> bool:
        """The rules of resuming, wherever a job is given `resume_from`: the job must exist and have kept its results, and the one
        that resumes it is resumable. Returns whether that one keeps its results."""
        if resume_from is None:
            return resumable
        old = await self.get_job(resume_from)
        if old is None:
            raise LookupError(f"No such job to resume: {resume_from}")
        if not old.resumable:
            raise ValueError(
                f"Job {resume_from} did not keep its results (it was not created with resumable=True), so there is "
                "nothing to resume from. To run everything again, run the pipeline without resume_from."
            )
        return True

    @abstractmethod
    async def insert_job(self, job: JobRecord) -> str:
        """Write a new job in status `INIT`, and return its id. The rules are checked in `create_job`."""

    # jobs made for a trigger (docs/specs/submitted-jobs.md#triggers)

    async def create_or_find_job(
        self,
        name: str,
        *,
        trigger_source: str,
        trigger_id: str,
        input_hash: str,
        scheduled_for: datetime | None = None,
        resume_from: str | None = None,
        resumable: bool = False,
        job_version: str | None = None,
        job_hash: str | None = None,
    ) -> tuple[JobRow, bool]:
        """Create the job of a trigger, or find the one that it already has: there is one job for a job name, `trigger_source`,
        `trigger_id` and `scheduled_for`, where no `scheduled_for` is a value too. Returns the job's row, and whether this call
        created it. A job that is found is not changed.

        `scheduled_for` must have a time zone (`ValueError` otherwise), and is stored in UTC. `resume_from` has the rules of
        `create_job`, and is checked before anything is looked up."""
        if scheduled_for is not None:
            if scheduled_for.utcoffset() is None:
                raise ValueError("scheduled_for must have a time zone")
            scheduled_for = scheduled_for.astimezone(UTC)
        resumable = await self._resumable(resume_from, resumable)
        return await self.insert_or_find_job(
            JobRecord(
                job_id=new_id(),
                name=name,
                resumed_from=resume_from,
                resumable=resumable,
                job_version=job_version,
                job_hash=job_hash,
                input_hash=input_hash,
                trigger_source=trigger_source,
                trigger_id=trigger_id,
                scheduled_for=scheduled_for,
            )
        )

    @abstractmethod
    async def insert_or_find_job(self, job: JobRecord) -> tuple[JobRow, bool]:
        """Write a new job in status `INIT`, with no `queued_at`, and its `queued` event, in one atomic step, **unless a job with
        this `name`, `trigger_source`, `trigger_id` and `scheduled_for` exists** (two that have no `scheduled_for` are equal in
        it). Return that job, new or old, and whether it was written. A unique constraint of the database must decide, so that
        of two calls at the same moment one writes and the other finds. The rules are checked in `create_or_find_job`."""

    async def update_unqueued_job(
        self,
        job_id: str,
        *,
        input_hash: str,
        job_version: str | None = None,
        job_hash: str | None = None,
        resume_from: str | None = None,
        resumable: bool = False,
    ) -> bool:
        """Replace what a job was created with, **only if it is still `INIT` and has no `queued_at`**, and say whether it did.
        `resume_from` has the rules of `create_job`."""
        resumable = await self._resumable(resume_from, resumable)
        return await self.rewrite_unqueued_job(job_id, input_hash, job_version, job_hash, resume_from, resumable)

    @abstractmethod
    async def rewrite_unqueued_job(
        self,
        job_id: str,
        input_hash: str,
        job_version: str | None,
        job_hash: str | None,
        resumed_from: str | None,
        resumable: bool,
    ) -> bool:
        """Set `input_hash`, `job_version`, `job_hash`, `resumed_from` and `resumable` of a job **only if it is `INIT` and has no
        `queued_at`**, in one atomic step, and say whether it did. No event is written: the status does not change. The rules are
        checked in `update_unqueued_job`."""

    @abstractmethod
    async def mark_job_queued(self, job_id: str, input_hash: str) -> bool:
        """Set `queued_at` to now **only if it is empty and the job's `input_hash` is this one** (the hash of the input that was
        sent), in one atomic step, whatever the status, and say whether it did. No event is written."""

    @abstractmethod
    async def fail_job_from_message(
        self,
        job_id: str,
        input_hash: str,
        error_type: str,
        error_hash: str,
        *,
        owner: JobOwner | None = None,
    ) -> bool:
        """A worker's failing of a job for the message that it received: mark it `FAILED` (a `failed` event with the error)
        **only if the job's `input_hash` is the message's**, in one atomic step that also sets `queued_at` if it is empty, and say
        whether it did. Without `owner` the job must be `INIT` (it was not started); with `owner`, `RUNNING` with that
        `worker_id` and `executions` (the worker took it first). Otherwise nothing is written."""

    @abstractmethod
    async def set_job_status(
        self,
        job_id: str,
        status: Status,
        *,
        error_type: str | None = None,
        error_hash: str | None = None,
        owner: JobOwner | None = None,
    ) -> None:
        """Set the status of a job. The error is kept only for FAILED. `RUNNING` sets `started_at`; going back to `INIT` (a job
        that returns to the queue) clears it and its owner; a final status ends its lease. `LookupError` for a job that does not
        exist.

        With `owner`, the write is conditional, in the same statement, on the job being `RUNNING` and having that `worker_id`
        and `executions`: if it does not, nothing is written (no status, no event) and `JobLost` is raised."""

    @abstractmethod
    async def get_job(self, job_id: str) -> JobRow | None: ...

    @abstractmethod
    async def request_job_cancel(self, job_id: str) -> bool:
        """Ask for a job that is not final to be cancelled: set `cancel_requested` and write a `cancel_requested` event, in one
        transaction. Returns False, and changes nothing, for a job that does not exist or is already final. Asking twice writes
        one event. The job's worker does the cancelling."""

    @abstractmethod
    async def start_job(
        self, job_id: str, worker_id: str | None = None, lease: float | None = None, *, input_hash: str | None = None
    ) -> bool:
        """Mark a queued job `RUNNING` (`started_at`, a `running` event) **only if it is still `INIT` and has no
        `cancel_requested`**, in one atomic step, and say whether it did. It is what a worker calls to take a job: it and
        `cancel_queued_job` cannot both succeed, so a job is never cancelled and run at once.

        The same step records the owner: `worker_id`, `executions` one higher, and, if `lease` (seconds) is given, a
        `lease_expires_at` that far ahead (the database's own clock, where it has one). A job without a lease (one that
        runs in the process that started it) has no lease to lose.

        With `input_hash` (the hash of the input of the message that the worker received), it also requires that the job's
        `input_hash` is this one, and sets `queued_at` if it is empty, in the same step."""

    @abstractmethod
    async def take_over_job(self, job_id: str, worker_id: str, lease: float, *, input_hash: str | None = None) -> bool:
        """Take a job whose worker was lost: **only if it is `RUNNING` and its lease has expired**, in one atomic step, and say
        whether it did. The step writes a `lost` event (the job went back to `INIT`) and then starts the job for `worker_id`
        (a `running` event, `executions` one higher, a new lease), in one transaction. False means the lease is live (a duplicate
        delivery, or a slow worker that is still the owner), or the job is final, or another worker won. Where the database has
        a clock, it is the database's that decides when the lease expired.

        With `input_hash` (the hash of the input of the message that the worker received), it also requires that the job's
        `input_hash` is this one, and sets `queued_at` if it is empty, in the same step."""

    @abstractmethod
    async def fail_queued_job(self, job_id: str, error_type: str, error_hash: str) -> bool:
        """Mark a job `FAILED` (a `failed` event with the error) **only if it is not running**: it is still `INIT`, or it is
        `RUNNING` with an expired lease (its worker was lost), in one atomic step, and say whether it did. It is for a job whose
        message will never be delivered again (dead-lettered): `JobClient.fail` calls it. False means the job is running, or is
        final, or does not exist. The same step sets `queued_at` if it is empty: a message that was dead-lettered was queued."""

    @abstractmethod
    async def list_stuck_jobs(self, older_than: timedelta, limit: int) -> list[tuple[JobRow, StuckReason, datetime]]:
        """At most `limit` jobs that are stuck, each with its reason and `stuck_before`: the time that its age was measured
        against, `older_than` before now (the database's own clock, where it has one). A job is stuck for one of these:

        - `WORKER_LOST`: it is `RUNNING` and its lease ended before `stuck_before`. A job without a lease is never stuck.
        - `NOT_CONFIRMED_QUEUED`: it is `INIT`, has no `queued_at`, was never started (`executions` is 0), and was created
          before `stuck_before`.

        The oldest first, by the time that the age is counted from (when the lease ended, or when the job was created).
        Nothing is written. `JobClient.list_stuck` calls it, and checks the arguments."""

    @abstractmethod
    async def fail_stuck_job(
        self, job_id: str, reason: StuckReason, stuck_before: datetime, error_type: str, error_hash: str
    ) -> bool:
        """Mark a job `FAILED` (a `failed` event with the error) **only if it is still stuck for `reason` as of
        `stuck_before`** (the rules of `list_stuck_jobs`; for `WORKER_LOST` the lease must also have expired by now, whatever
        `stuck_before` says), **in one atomic step**, and say whether it did. The same step sets `queued_at` if it is empty and
        ends the lease. False, and nothing written, for a job that was queued, taken over, renewed, put back, that ended, or
        that does not exist. `stuck_before` has a time zone."""

    @abstractmethod
    async def renew_job_leases(self, worker_id: str, jobs: Mapping[str, int], lease: float) -> set[str]:
        """A worker's heartbeat: in **one in-place update**, move `lease_expires_at` of each job in `jobs` (job id to the
        `executions` the worker holds) `lease` seconds ahead, for those that are still `RUNNING` with this `worker_id` and
        that `executions`. Returns the ids that were renewed: the others are lost. No rows are added, and nothing else changes."""

    @abstractmethod
    async def owns_job(self, job_id: str, owner: JobOwner) -> bool:
        """Whether the job is `RUNNING` and still has this owner. A cheap read, for a check before a step that cannot be made
        conditional (writing a result to the user's store); it is not atomic with what follows."""

    @abstractmethod
    async def cancel_queued_job(self, job_id: str) -> bool:
        """Mark a job `CANCELLED` (a `cancelled` event) **only if it is still `INIT`**, in one atomic step, and say whether it
        did. False means it was taken by a worker (or is final, or does not exist): the caller then asks for a running job to
        be cancelled with `request_job_cancel`."""

    @abstractmethod
    async def list_cancel_requested(self, job_ids: Sequence[str]) -> set[str]:
        """Which of these jobs have `cancel_requested` set and are not final yet, in one query. It is what a worker asks, about
        the jobs it is running, to learn that a client wants one of them cancelled."""

    # job events

    @abstractmethod
    async def list_job_events(self, job_id: str, after: int = 0, limit: int | None = None) -> list[JobEvent]:
        """The events of a job after the sequence number `after`, in order."""

    @abstractmethod
    async def poll_job_events(self, job_ids: Sequence[str], after: int = 0) -> list[JobEvent]:
        """The events of any of these jobs after `after`, in order, in one query. It is what the one reader of a process asks
        for, whatever the number of streams that are open."""

    # attempts

    @abstractmethod
    async def create_attempt(self, run: AttemptRecord) -> str:
        """Write an attempt in status `INIT` (waiting for a slot), and return its id. A `job_id` that does not exist is an
        error."""

    @abstractmethod
    async def start_attempt(self, attempt_id: str) -> None:
        """The attempt holds a slot: status `RUNNING`, and `started_at` is now."""

    @abstractmethod
    async def finish_attempt(self, attempt_id: str, end: AttemptFinish) -> None:
        """End the attempt. `LookupError` for a run that does not exist."""

    @abstractmethod
    async def get_attempt(self, attempt_id: str) -> AttemptRow | None: ...

    @abstractmethod
    async def find_reusable_attempt(
        self,
        job_id: str,
        agent_hash: str,
        input_hash: str,
        identity_hash: str | None,
        before_execution: int | None = None,
    ) -> AttemptRow | None:
        """The first top-level run (depth 1) of `job_id` that succeeded with this agent, this input and this identity, or None. The
        identity matches by its hash, and `None` (no identity) matches only a run that had none. With
        `before_execution`, only a run of an earlier execution of the job (`job_execution` below it): that is how a takeover
        looks in its own job without finding the runs of the execution that asks."""

    @abstractmethod
    async def job_has_other_identity(self, job_id: str, identity_hash: str | None) -> bool:
        """Whether `job_id` already has a run whose identity differs from `identity_hash`, of any status and depth. `None` (no identity)
        differs from any hash and the reverse, so a job that ran with none is not for an identity, and the other way round. It is
        how a job stays for one identity (docs/specs/identity.md)."""

    @abstractmethod
    async def list_attempts(
        self, *, job_id: str | None = None, run_id: str | None = None, group_id: str | None = None
    ) -> list[AttemptRow]:
        """Attempts in the order they were made, optionally of one job, one run and/or one group."""

    @abstractmethod
    async def list_jobs(self, *, group_id: str) -> list[JobRow]:
        """The jobs that belong to a group, oldest first: those that one of the group's runs started, as a background job
        (`parent_attempt_id` is an attempt that has the `group_id`). All of them (docs/specs/background-jobs.md#the-jobs-of-a-group)."""
