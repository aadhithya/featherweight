"""The schedule store as the scheduler sees it, and the scheduler (docs/specs/scheduler.md)."""

import asyncio
import contextlib
import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator, model_validator

from featherweight import config
from featherweight.client import TRIGGER_TEXT_BYTES, JobClient, Trigger
from featherweight.db import FINAL
from featherweight.errors import JobAlreadyExists
from featherweight.fingerprint import error_fields
from featherweight.jobs import Job, as_job
from featherweight.models import AgentBase
from featherweight.scheduler.timing import Every, latest_run, next_run

logger = logging.getLogger(__name__)

SOURCE = "schedule"  # the `source` of the trigger of every scheduled run; its `id` is the schedule's
MIN_MAX_LATE = timedelta(minutes=5)
BATCH = 100
TRIES = 3  # a run whose `trigger` raises `TypeError` or `ValueError` is tried this often, and then skipped
REMEMBERED = 1000  # the most runs whose failures are counted: a schedule that was deleted meanwhile leaves one behind


def check_schedule_id(schedule_id: str) -> str:
    if not isinstance(schedule_id, str) or not schedule_id or len(schedule_id.encode()) > TRIGGER_TEXT_BYTES:
        raise ValueError(f"a schedule's id is a string of 1 to {TRIGGER_TEXT_BYTES} bytes (UTF-8)")
    return schedule_id


def check_max_late(max_late: timedelta | None) -> timedelta | None:
    if max_late is not None and max_late < MIN_MAX_LATE:
        raise ValueError("max_late is at least 5 minutes")
    return max_late


class DueSchedule(BaseModel):
    """A schedule that is due, as a store gives it: ready to trigger. It has `cron` or `every`, never both; `start_at` goes with
    `every`. A paused schedule is never due. Building one checks its timing, so a store finds a broken schedule here."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    job: type[Job] | type[AgentBase]
    input: BaseModel
    identity: BaseModel | None = None
    cron: str | None = None
    every: Every | None = None
    start_at: AwareDatetime | None = None
    timezone: str
    next_due: AwareDatetime
    last_job_id: str | None = None
    skip_if_running: bool = True
    max_late: timedelta | None = None

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        return check_schedule_id(value)

    @field_validator("max_late")
    @classmethod
    def _max_late(cls, value: timedelta | None) -> timedelta | None:
        return check_max_late(value)

    @model_validator(mode="after")
    def _timing(self) -> "DueSchedule":
        if (self.cron is None) == (self.every is None):
            raise ValueError("a schedule has cron or every: one of them, not both")
        next_run(self.timing, self.timezone, self.next_due, start_at=self.start_at)
        return self

    @property
    def timing(self) -> str | Every:
        return self.every if self.every is not None else str(self.cron)


class ScheduleStore(ABC):
    """Where schedules are, as far as the scheduler needs it. An application implements the two methods over a table of its own,
    or uses `SqliteScheduleStore` or `PostgresScheduleStore`. `testing.check_schedule_store` runs the contract against it.

    **One broken schedule never makes `due` fail or hides the others:** what cannot be made into a `DueSchedule` is left out,
    logged, and moved on or paused by the store."""

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:  # noqa: B027  (optional: a store may have nothing to open)
        """Open what the store needs. Nothing, unless a store says so."""

    async def close(self) -> None:  # noqa: B027  (optional: a store may have nothing to open)
        """Close it."""

    @abstractmethod
    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        """Up to `limit` schedules with `next_due <= now` that are not paused, the longest due first."""

    @abstractmethod
    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        """Set `next_due`, only if it is still `expected`, in one atomic step; `False` if it is not, or there is no such
        schedule. `job_id` becomes `last_job_id`; `None` leaves it as it is."""


class Scheduler:
    """Triggers what is due in a `ScheduleStore`, with `client.trigger`: it runs no job and calls no model, workers do. `tick` is
    one pass, for cron or a test; `run` ticks every `FTW_SCHEDULER_INTERVAL` seconds (60) until `stop()` or cancellation.
    Several schedulers can share a store: for one due time, `trigger` makes one job."""

    def __init__(self, store: ScheduleStore, client: JobClient):
        self.store = store
        self.client = client
        self.interval = float(config.SCHEDULER_INTERVAL.read() or 0)  # FTW_SCHEDULER_INTERVAL
        self._stop_asked = asyncio.Event()
        self._failures: dict[
            tuple[str, datetime], int
        ] = {}  # failures of `trigger` of each run, in this scheduler's memory only

    async def run(self) -> None:
        """Tick, wait, tick. A tick that fails is logged, and the loop goes on."""
        try:
            while not self._stop_asked.is_set():
                try:
                    await self.tick()
                except Exception as exc:
                    logger.error("scheduler_tick_failed error_type=%s", error_fields(exc)[0])
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_asked.wait(), self.interval)
        finally:
            self._stop_asked.clear()

    async def stop(self) -> None:
        """Ask `run` to end, after the tick that it is in."""
        self._stop_asked.set()

    async def tick(self, now: datetime | None = None) -> None:
        """Deal with every schedule that is due at `now` (by default, now). An error of `due` is raised."""
        now = now or datetime.now(UTC)
        seen: set[str] = set()
        while True:
            batch = await self.store.due(now, BATCH)
            moved = 0
            for schedule in batch:
                moved += await self._handle(schedule, now)
            # another batch only if all of a full one moved on, or the same schedules would come back for ever
            again = {schedule.id for schedule in batch}
            if len(batch) < BATCH or moved < len(batch) or again & seen:
                return
            seen |= again

    async def _handle(self, schedule: DueSchedule, now: datetime) -> bool:
        """One schedule that is due. Whether it was moved to its next time."""
        if schedule.next_due > now:
            return False
        try:
            run = latest_run(schedule.timing, schedule.timezone, schedule.next_due, now, start_at=schedule.start_at)
            following = next_run(schedule.timing, schedule.timezone, now, start_at=schedule.start_at)
        except ValueError as exc:  # no next time to move it to
            logger.error("schedule_broken schedule_id=%s error_type=%s", schedule.id, error_fields(exc)[0])
            return False
        try:
            return await self._trigger(schedule, run, following, now)
        except Exception as exc:  # the queue or the run log is away, or the store: it stays due
            logger.error("schedule_not_queued schedule_id=%s error_type=%s", schedule.id, error_fields(exc)[0])
            return False

    async def _trigger(self, schedule: DueSchedule, run: datetime, following: datetime, now: datetime) -> bool:
        if schedule.max_late is not None and now - run > schedule.max_late:
            logger.warning("schedule_late schedule_id=%s scheduled_for=%s", schedule.id, run.isoformat())
            return await self._advance(schedule, following, None)
        if schedule.skip_if_running and schedule.last_job_id and not await self._ended(schedule.last_job_id):
            logger.warning("schedule_skipped schedule_id=%s job_id=%s", schedule.id, schedule.last_job_id)
            return await self._advance(schedule, following, None)
        try:
            job_id = await self.client.trigger(
                schedule.job,
                schedule.input,
                identity=schedule.identity,
                trigger=Trigger(source=SOURCE, id=schedule.id, scheduled_for=run),
            )
            logger.info(
                "schedule_triggered schedule_id=%s name=%s job_id=%s", schedule.id, as_job(schedule.job).name, job_id
            )
        except JobAlreadyExists as exists:  # this run was made before: a retry after a crash, or two stores with one id
            job_id = exists.job_id
            logger.info("schedule_already_triggered schedule_id=%s job_id=%s", schedule.id, job_id)
        except (
            TypeError,
            ValueError,
        ) as exc:  # the input does not fit, or something of the queue or the run log raised one
            key = (schedule.id, schedule.next_due)
            tried = (
                self._failures.pop(key, 0) + 1
            )  # taken out and put back, so that the oldest is the one that is dropped
            self._failures[key] = tried
            while len(self._failures) > REMEMBERED:
                del self._failures[next(iter(self._failures))]
            if tried < TRIES:
                raise  # it stays due: `_handle` logs it, and the next tick tries again
            logger.error("schedule_broken schedule_id=%s error_type=%s", schedule.id, error_fields(exc)[0])
            return await self._advance(schedule, following, None)
        return await self._advance(schedule, following, job_id)

    async def _advance(self, schedule: DueSchedule, following: datetime, job_id: str | None) -> bool:
        """Move the schedule on. `True` even when the store says `False`: another scheduler (or an edit) moved it first, and either
        way it is no longer due for this one."""
        self._failures.pop((schedule.id, schedule.next_due), None)
        await self.store.advance(schedule.id, schedule.next_due, following, job_id)
        return True

    async def _ended(self, job_id: str) -> bool:
        try:
            job = await self.client.status(job_id)
        except LookupError:  # a job that no longer exists has ended
            return True
        return job.status in FINAL
