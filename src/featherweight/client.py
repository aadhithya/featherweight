"""`JobClient`: submit a job (or `trigger` it, once for one event), follow it, cancel it, and read its result, from any process.

The client and the worker are independent: the queue and the database are all that connects them. The client writes the job
row and puts a message on the queue; it never runs a job. The result is read from the user's result store, because featherweight
keeps no results of its own. See docs/specs/submitted-jobs.md.
"""

import logging
from collections.abc import AsyncGenerator, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator

from featherweight import config
from featherweight.db import JobEvent, JobRow, MetadataStore, StuckReason, cancel_unfinished_attempts
from featherweight.errors import JobAlreadyExists
from featherweight.events import job_events, wait_for_job
from featherweight.fingerprint import error_fields, json_input_hash, text_hash
from featherweight.identity import IdentitySpec
from featherweight.jobs import Job, as_job
from featherweight.models import AgentBase, Status
from featherweight.observers import JobSubmitted, Observer, Observers
from featherweight.queue import DEAD_LETTERED, JobMessage, JobQueue
from featherweight.results import ResultKey, ResultStore, SqliteResultStore
from featherweight.sqlite import SqliteMetadataStore

logger = logging.getLogger(__name__)

TRIGGER_TEXT_BYTES = 512  # the longest `source` or `id` of a trigger: an index entry of a database has a limit
STUCK = "Stuck"  # the error type of a job that `fail_stuck` ended


class Trigger(BaseModel):
    """What caused a job, for `JobClient.trigger`: one job is made for a job name, `source`, `id` and `scheduled_for`.

    The values are compared and not understood: choosing them is the application's. `source` says where it came from, and is as
    specific as it must be to tell apart whatever must not share a job (`"gmail:<connection id>"`, not `"gmail"`, or two users
    whose messages have the same id share one job). `id` says which one, usually the id the source already gives. Neither may
    be empty or longer than 512 bytes (UTF-8): shorten or hash a longer one. `scheduled_for` is for schedules only, the time
    the run was meant for: it must have a time zone, and must be the same each time the same run is tried. Without it, two
    triggers with the same `source` and `id` are the same."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    id: str
    scheduled_for: AwareDatetime | None = None

    @field_validator("source", "id")
    @classmethod
    def _bounded(cls, value: str) -> str:
        size = len(value.encode())
        if not size:
            raise ValueError("must not be empty")
        if size > TRIGGER_TEXT_BYTES:
            raise ValueError(f"is {size} bytes, and the limit is {TRIGGER_TEXT_BYTES}: shorten it, or hash it")
        return value


class StuckJob(BaseModel):
    """A job that is stuck, as `JobClient.list_stuck` found it, for `JobClient.fail_stuck`. The flags are as of the listing: a
    call, a queue or a worker can change the job at any moment. They say nothing about the input, which `trigger` and `submit`
    need from you, as a resume needs the kept results in your result store."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    name: str
    reason: StuckReason
    trigger: Trigger | None  # None for a job without one
    can_trigger_again: bool  # made by `trigger` and `NOT_CONFIRMED_QUEUED`: calling `trigger` again queues this job
    can_resume: (
        bool  # `WORKER_LOST` and resumable: once failed, `submit(..., resume_from=job_id)` reuses its finished steps
    )
    stuck_before: (
        AwareDatetime  # the time that the job's age was measured against; `fail_stuck` measures against it again
    )


def _stuck_job(row: JobRow, reason: StuckReason, stuck_before: datetime) -> StuckJob:
    trigger = (
        None
        if row.trigger_source is None or row.trigger_id is None
        else Trigger(source=row.trigger_source, id=row.trigger_id, scheduled_for=row.scheduled_for)
    )
    return StuckJob(
        job_id=row.job_id,
        name=row.name,
        reason=reason,
        trigger=trigger,
        can_trigger_again=trigger is not None and reason is StuckReason.NOT_CONFIRMED_QUEUED,
        can_resume=row.resumable and reason is StuckReason.WORKER_LOST,
        stuck_before=stuck_before,
    )


class JobClient:
    """Submits jobs to a queue and follows them. `results` is the user's `ResultStore`, where the worker wrote the outputs; the
    default is the sqlite store of a `SqliteMetadataStore`, and with another database there is none, so pass one (or `None`, and
    `result` has nothing to read)."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        queue: JobQueue,
        results: ResultStore | None | Literal["default"] = "default",
        observers: Sequence[Observer] = (),
        identity_type: Any = None,
    ) -> None:
        self.metadata_store = metadata_store
        self._identity = IdentitySpec(identity_type)  # optional here: the worker's declared type is the authority
        self.queue = queue
        self._observers = Observers(
            observers, float(config.OBSERVER_TIMEOUT.read() or 0)
        )  # heard before a message is sent: the carrier they return travels in the message
        self.results: ResultStore | None = (
            results
            if not isinstance(results, str)
            else (SqliteResultStore(metadata_store) if isinstance(metadata_store, SqliteMetadataStore) else None)
        )

    async def submit(
        self,
        job: type[Job] | type[AgentBase],
        input: BaseModel,
        *,
        resumable: bool = False,
        resume_from: str | None = None,
        parent_attempt_id: str | None = None,
        parent_tool_call_id: str | None = None,
        identity: Any = None,
    ) -> str:
        """Create the job and put it on the queue; returns its id, which is always generated. `job` is a `Job`
        class, or a plain (non-streaming) agent class. The input must be an instance of the job's input model (`TypeError` otherwise).

        `resume_from` is a failed job to resume: a new job that points to it, whose finished steps are reused when it runs
        (the old job must have been `resumable`, or `ValueError` says nothing was kept). If the queue refuses the message, the
        job is marked `FAILED` and the error is raised. After a send that worked the job gets `queued_at`; if that write fails,
        it is logged and the id is returned all the same, because the job is on the queue. Calling again makes another job: for
        one job for one event or scheduled run, use `trigger`.

        `parent_attempt_id` is set by a runner that starts the job as a background job: the attempt that started it. It is stored.
        `parent_tool_call_id` is the tool call that started it: it goes to the observers (so that a trace nests the job under
        the call) and is stored nowhere.

        `identity` is who the job is for. It goes in the message as JSON, and the worker rebuilds it with its own `identity_type`; it is
        stored nowhere. With an `identity_type` the client checks it first (`TypeError`); without one it accepts any Pydantic model."""
        declared, data = self._checked(job, input, identity)
        digest = json_input_hash(data)
        job_id = await self.metadata_store.create_job(
            declared.name,
            resume_from=resume_from,
            resumable=resumable,
            job_version=declared.version,
            job_hash=declared.job_hash(),
            input_hash=digest,
            parent_attempt_id=parent_attempt_id,
        )
        message = await self._message(
            job_id,
            declared,
            input,
            data,
            identity,
            parent_attempt_id=parent_attempt_id,
            parent_tool_call_id=parent_tool_call_id,
        )
        try:
            await self.queue.enqueue(message)
        except Exception as exc:  # nothing can send this job again, so it is over
            error_type, error_hash = error_fields(exc)
            await self.metadata_store.set_job_status(
                job_id, Status.FAILED, error_type=error_type, error_hash=error_hash
            )
            logger.error("job_not_queued job_id=%s name=%s error_type=%s", job_id, declared.name, error_type)
            raise
        try:
            await self.metadata_store.mark_job_queued(job_id, digest)
        except Exception:  # the job is on the queue: an error here would make the caller submit a second one
            logger.exception("job_queued_at_not_set job_id=%s", job_id)
        logger.info("job_submitted job_id=%s name=%s resume_from=%s", job_id, declared.name, resume_from)
        return job_id

    async def trigger(
        self,
        job: type[Job] | type[AgentBase],
        input: BaseModel,
        *,
        trigger: Trigger,
        identity: Any = None,
        resumable: bool = False,
        resume_from: str | None = None,
    ) -> str:
        """The one job of a `trigger` (an event, a scheduled run): create it and put it on the queue, or finish what an earlier call
        left. Returns its id. Call it again whenever a call did not return. The other arguments are those of `submit`.

        | The job of this trigger | `trigger` |
        |---|---|
        | none | creates it, queues it, sets `queued_at` |
        | `queued_at` empty, not `CANCELLED` | queues **this** job (same id) and sets `queued_at` |
        | `CANCELLED`, or `queued_at` set | raises `JobAlreadyExists`, which has the `job_id`; nothing is sent |

        A job that is queued again takes the latest input, identity, job definition, `resumable` and `resume_from`. A send that
        fails raises, and leaves the job `INIT` with no `queued_at`, for the next call. A job cannot resume from itself
        (`ValueError`). There is no lock: two calls at the same moment can both send, and both return the same id; the job runs
        once. See docs/specs/submitted-jobs.md#triggers."""
        declared, data = self._checked(job, input, identity)
        if not isinstance(trigger, Trigger):
            raise TypeError(f"trigger must be a Trigger, got {type(trigger).__name__}")
        digest, job_hash = json_input_hash(data), declared.job_hash()
        row, created = await self.metadata_store.create_or_find_job(
            declared.name,
            trigger_source=trigger.source,
            trigger_id=trigger.id,
            scheduled_for=trigger.scheduled_for,
            input_hash=digest,
            resume_from=resume_from,
            resumable=resumable,
            job_version=declared.version,
            job_hash=job_hash,
        )
        if not created:
            if resume_from == row.job_id and row.status is Status.INIT and row.queued_at is None:
                raise ValueError(f"Job {row.job_id} is the job of this trigger: it cannot resume from itself")
            # Before the send, so that a fast worker does not compare the new message with the old hash. It changes only a job
            # that is `INIT` with no `queued_at`: for any other there is nothing to send.
            if not await self.metadata_store.update_unqueued_job(
                row.job_id,
                input_hash=digest,
                job_version=declared.version,
                job_hash=job_hash,
                resume_from=resume_from,
                resumable=resumable,
            ):
                raise JobAlreadyExists(row.job_id)
        message = await self._message(row.job_id, declared, input, data, identity)
        try:
            await self.queue.enqueue(message)
        except Exception as exc:  # the job stays as it is: calling again sends it
            logger.error(
                "job_not_queued job_id=%s name=%s error_type=%s", row.job_id, declared.name, error_fields(exc)[0]
            )
            raise
        # Only if the job still has the input that was sent: another call may have replaced it, and then `queued_at` is its.
        await self.metadata_store.mark_job_queued(row.job_id, digest)
        logger.info(
            "job_triggered job_id=%s name=%s resume_from=%s new=%s", row.job_id, declared.name, resume_from, created
        )
        return row.job_id

    def _checked(
        self, job: type[Job] | type[AgentBase], input: BaseModel, identity: Any
    ) -> tuple[type[Job], dict[str, Any]]:
        """The job class, and the input as the message will carry it, once the input and the identity are checked. The input is
        dumped once, so that the hash on the row is the hash of what is sent."""
        declared = as_job(job)
        if not isinstance(input, declared.input_model):
            raise TypeError(f"{declared.name} expects a {declared.input_model.__name__}, got {type(input).__name__}")
        if self._identity.declared_type:
            self._identity.check(identity)
        elif identity is not None and not isinstance(identity, BaseModel):
            raise TypeError(f"identity must be a Pydantic model, got {type(identity).__name__}")
        return declared, input.model_dump(mode="json")

    async def _message(
        self,
        job_id: str,
        declared: type[Job],
        input: BaseModel,
        data: dict[str, Any],
        identity: Any,
        *,
        parent_attempt_id: str | None = None,
        parent_tool_call_id: str | None = None,
    ) -> JobMessage:
        """The message of a job that is about to be sent. It tells the observers, whose carrier travels in it."""
        trace_context: dict[str, str] = {}
        if self._observers:  # nothing about a trace is stored: the carrier goes in the message and nowhere else
            trace_context = await self._observers.submitted(
                JobSubmitted(
                    job_id=job_id,
                    name=declared.name,
                    version=declared.version,
                    job_hash=declared.job_hash(),
                    input_hash=json_input_hash(data),
                    parent_attempt_id=parent_attempt_id,
                    parent_tool_call_id=parent_tool_call_id,
                    input=input.model_dump(mode="json") if self._observers.wants_content else None,
                )
            )
        identity_data, identity_kind = self._identity.dump(identity)
        return JobMessage(
            job_id=job_id,
            job_name=declared.name,
            input=data,
            trace_context=trace_context,
            identity=identity_data,
            identity_kind=identity_kind,
        )

    async def status(self, job_id: str) -> JobRow:
        """The job's row. `LookupError` for a job that does not exist."""
        job = await self.metadata_store.get_job(job_id)
        if job is None:
            raise LookupError(f"No such job: {job_id}")
        return job

    async def cancel(self, job_id: str) -> bool:
        """Cancel a job. A queued job becomes `CANCELLED` (its message stays on the queue: the worker sees the status when it
        arrives, and skips it). A running job gets `cancel_requested`, and its worker stops it. Returns False for a job that is
        already final, or does not exist."""
        if await self.metadata_store.cancel_queued_job(job_id):  # one atomic step: it still waited, so it will not run
            return True
        # It was taken by a worker, or is final, or does not exist: ask a running job to stop (False for the others).
        return await self.metadata_store.request_job_cancel(job_id)

    async def fail(self, job_id: str, error_type: str = DEAD_LETTERED) -> bool:
        """End a job that will never run: its message was dead-lettered by a queue that gave up on it. Call it from your dead-letter
        handler. The job becomes `FAILED` (a `failed` event) with this error type, in one atomic step, **only if it is not running**:
        it is still `INIT`, or `RUNNING` with an expired lease (its worker was lost). Returns `False` for a job that is running, is
        already final, or does not exist. The user resumes it, as any failed job.

        The attempts that its lost execution never finished are finished as `CANCELLED`."""
        failed = await self.metadata_store.fail_queued_job(job_id, error_type, text_hash(error_type))
        if failed:
            await cancel_unfinished_attempts(self.metadata_store, job_id)
        return failed

    async def list_stuck(self, *, older_than: timedelta, limit: int = 100) -> list[StuckJob]:
        """The submitted jobs that no worker is working on and that are stuck, the oldest first, at most `limit` of them. Nothing is changed.

        - `WORKER_LOST`: `RUNNING`, with a lease that ended more than `older_than` ago. A job that runs in your own process
          has no lease, and is not looked for.
        - `NOT_CONFIRMED_QUEUED`: `INIT`, with no `queued_at`, never started, created more than `older_than` ago.

        `older_than` is required and more than zero (`ValueError`): only age tells a job that is being sent right now from one
        that never was, so choose it well above the time a send can take, and for `WORKER_LOST` well above the time that the queue takes to deliver
        an unacknowledged message again (a fail before then ends a job that another worker was about to take over). A job that waits on the queue is not stuck, however
        long it waits. `NOT_CONFIRMED_QUEUED` does not mean that no message exists: if `submit` sent and then could not write
        `queued_at`, or 0.2 queued the job, it is listed, and failing it drops its message. So is a job that you created in the
        database and never submitted or started. A job that is listed and left alone is listed again, so more than `limit` such
        jobs hide newer ones. See docs/specs/submitted-jobs.md#stuck-jobs."""
        if older_than <= timedelta(0):
            raise ValueError(f"older_than must be more than zero, got {older_than}")
        if limit < 0:
            raise ValueError(f"limit must not be negative, got {limit}")
        return [_stuck_job(*found) for found in await self.metadata_store.list_stuck_jobs(older_than, limit)]

    async def fail_stuck(self, jobs: Sequence[StuckJob]) -> list[str]:
        """End the jobs that you pick of `list_stuck`; returns the ids that were failed. Each one is checked, in the same step
        that writes `FAILED`, to be still stuck for that reason as of its `stuck_before`: one that was queued, taken over, put
        back, that finished or does not exist is left alone, with no error.

        A job that is failed gets a `failed` event, the error type `Stuck`, `queued_at` if it was empty (so `trigger` raises
        `JobAlreadyExists` for it from then on: to keep a trigger job, call `trigger` again instead), and its unfinished
        attempts are `CANCELLED`. A message of it that arrives later is acknowledged and not run, and a worker that was only
        stalled has its writes refused. Do not call `trigger` for a job while you fail it: the fail can win while the message
        is on its way, and the message is then dropped. A scheduler calls it by itself: fail a scheduled job only once a newer run
        has replaced it."""
        failed = []
        for job in jobs:
            if await self.metadata_store.fail_stuck_job(
                job.job_id, job.reason, job.stuck_before, STUCK, text_hash(STUCK)
            ):
                await cancel_unfinished_attempts(self.metadata_store, job.job_id)
                failed.append(job.job_id)
        return failed

    async def result(self, job: type[Job] | type[AgentBase], job_id: str) -> BaseModel | None:
        """The output of a job that succeeded, read from your result store and parsed into the job's output model; `None` while
        there is none (the job is not `SUCCESS`, the store has nothing, or `results` is `None`). `LookupError` for a job that
        does not exist. It never reads our tables, which hold no results."""
        row = await self.status(job_id)
        if row.status is not Status.SUCCESS or self.results is None or row.job_hash is None or row.input_hash is None:
            return None
        stored: dict[str, Any] | None = await self.results.get(
            ResultKey(job_id=job_id, agent_hash=row.job_hash, input_hash=row.input_hash)
        )
        return None if stored is None else as_job(job).output_model.model_validate(stored)

    def events(self, job_id: str, after: int = 0) -> AsyncGenerator[JobEvent, None]:
        """The events of the job after `after`: the stored ones, then each as it happens, ending at a final one. Send it as SSE
        with `sse.encode`."""
        return job_events(self.metadata_store, job_id, after)

    async def wait(self, job_id: str, timeout: float | None = None) -> JobRow:
        """The job once it is final. `TimeoutError` after `timeout` seconds. A convenience for scripts and tests: a web handler
        should return the job id and let the caller follow `events`."""
        return await wait_for_job(self.metadata_store, job_id, timeout)
