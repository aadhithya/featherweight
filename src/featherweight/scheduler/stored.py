"""What the two stores that we ship have in common: they keep text, find the job by name as the worker does, and add the methods
that manage schedules (docs/specs/scheduler.md#our-two-stores)."""

import builtins
import logging
from abc import abstractmethod
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict

from featherweight import config
from featherweight.fingerprint import error_fields
from featherweight.identity import IdentitySpec
from featherweight.jobs import (
    JOB_NAME,
    Job,
    JobLookupError,
    JobsLookup,
    UnknownJob,
    as_job,
    jobs_by_name,
    look_up,
)
from featherweight.models import AgentBase
from featherweight.scheduler.core import DueSchedule, ScheduleStore, check_max_late, check_schedule_id
from featherweight.scheduler.timing import Every, next_run, zone_of

logger = logging.getLogger(__name__)

# The columns of a schedule, in the order the stores write them.
COLUMNS = (
    "id",
    "job",
    "input",
    "identity",
    "identity_kind",
    "cron",
    "every",
    "start_at",
    "timezone",
    "paused",
    "next_due",
    "last_job_id",
    "skip_if_running",
    "max_late",
)


class ScheduleRow(BaseModel):
    """A schedule as one of our stores keeps it: the job is its name, the input and the identity are JSON."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    job: str
    input: dict[str, Any]
    identity: dict[str, Any] | None = None
    identity_kind: str | None = None
    cron: str | None = None
    every: Every | None = None
    start_at: AwareDatetime | None = None
    timezone: str
    paused: bool = False
    next_due: AwareDatetime
    last_job_id: str | None = None
    skip_if_running: bool = True
    max_late: timedelta | None = None

    @property
    def timing(self) -> str | Every:
        return self.every if self.every is not None else str(self.cron)


Change = Callable[[ScheduleRow | None], ScheduleRow | None]


class StoredScheduleStore(ScheduleStore):
    """The base of `SqliteScheduleStore` and `PostgresScheduleStore`.

    `jobs` are the `Job` classes (or plain agent classes) a schedule may name, and `jobs_lookup` is asked for any other, with
    the same checks and timeout as a worker's, and `job_hash=None`. `identity_type` rebuilds the identity of a schedule. A
    schedule that cannot be rebuilt is logged and moved on; one whose lookup fails stays due."""

    def __init__(
        self,
        *,
        jobs: Sequence[type[Job] | type[AgentBase]] = (),
        jobs_lookup: JobsLookup | None = None,
        identity_type: Any = None,
    ):
        self._jobs = jobs_by_name(jobs, "a schedule store")
        self._jobs_lookup = jobs_lookup
        self._identity = IdentitySpec(identity_type)
        self.jobs_lookup_timeout = float(config.JOBS_LOOKUP_TIMEOUT.read() or 0)

    # what a store implements

    @abstractmethod
    def _decode(self, raw: Mapping[str, Any]) -> ScheduleRow:
        """A stored row as a `ScheduleRow`. Raises if the row is spoiled."""

    @abstractmethod
    async def _read(self, schedule_id: str) -> Mapping[str, Any] | None: ...

    @abstractmethod
    async def _read_all(self) -> builtins.list[Mapping[str, Any]]: ...

    @abstractmethod
    async def _read_due(
        self, now: datetime, after: Mapping[str, Any] | None, limit: int
    ) -> builtins.list[Mapping[str, Any]]:
        """Up to `limit` due rows that are not paused, by `next_due` and id, from the one after the row `after`."""

    @abstractmethod
    async def _modify(self, schedule_id: str, change: Change) -> None:
        """Read the row, give it to `change`, and write what it returns (`None`: nothing), with no other write between."""

    @abstractmethod
    async def _pause_row(self, schedule_id: str) -> bool: ...

    @abstractmethod
    async def _delete(self, schedule_id: str) -> bool: ...

    # the contract of the scheduler

    async def due(self, now: datetime, limit: int) -> builtins.list[DueSchedule]:
        found: builtins.list[DueSchedule] = []
        after: Mapping[str, Any] | None = None
        while len(found) < limit:
            page = await self._read_due(now, after, limit)
            for raw in page:
                after = raw
                schedule = await self._schedule(raw, now)
                if schedule is not None:
                    found.append(schedule)
                    if len(found) == limit:
                        break
            if len(page) < limit:
                break
        return found

    async def _schedule(self, raw: Mapping[str, Any], now: datetime) -> DueSchedule | None:
        """The row as a `DueSchedule`, or `None`: it is broken (and dealt with here) or its lookup failed (it stays due)."""
        schedule_id = raw["id"]
        try:
            row = self._decode(raw)
        except Exception as exc:  # nothing can be worked out from it: pause it, so that it is not read at every tick
            logger.error("schedule_broken schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0])
            await self._pause_row(schedule_id)
            return None
        try:
            identity = self._identity.load(row.identity, row.identity_kind)
            job = await self._job(row.job, identity)
            return DueSchedule(
                id=row.id,
                job=job,
                input=job.input_model.model_validate(row.input),
                identity=identity,
                cron=row.cron,
                every=row.every,
                start_at=row.start_at,
                timezone=row.timezone,
                next_due=row.next_due,
                last_job_id=row.last_job_id,
                skip_if_running=row.skip_if_running,
                max_late=row.max_late,
            )
        except JobLookupError as exc:  # not the row's fault: it stays due
            logger.error("schedule_not_queued schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0])
            return None
        except Exception as exc:
            logger.error("schedule_broken schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0])
            try:
                following = next_run(row.timing, row.timezone, now, start_at=row.start_at)
            except ValueError:
                await self._pause_row(schedule_id)
            else:
                await self.advance(schedule_id, row.next_due, following, None)
            return None

    async def _job(self, name: str, identity: Any) -> type[Job] | type[AgentBase]:
        job = self._jobs.get(name)
        if job is None and self._jobs_lookup is not None and JOB_NAME.fullmatch(name):
            job = await look_up(self._jobs_lookup, name, None, identity, self.jobs_lookup_timeout)
        if job is None:
            raise UnknownJob(f"The store was not given a job called {name!r}, and no lookup knows it")
        return job

    # what the application calls

    async def save(
        self,
        schedule_id: str,
        job: type[Job] | type[AgentBase],
        input: BaseModel,
        *,
        timezone: str,
        cron: str | None = None,
        every: Every | None = None,
        start_at: datetime | None = None,
        identity: Any = None,
        skip_if_running: bool = True,
        max_late: timedelta | None = None,
    ) -> None:
        """Create the schedule, or replace the one with this id (a paused one stays paused, `last_job_id` stays, and `next_due`
        is kept unless the cron expression, the interval, `start_at` or the time zone changed). Give `cron` or `every`.
        Without `start_at`, a new interval first runs one interval from now, and one saved again keeps what it has. Everything
        is checked before anything is written (`ValueError`, `TypeError`)."""
        check_schedule_id(schedule_id)
        declared = as_job(job)
        if not isinstance(input, declared.input_model):
            raise TypeError(f"{declared.name} expects a {declared.input_model.__name__}, got {type(input).__name__}")
        if (cron is None) == (every is None):
            raise ValueError("give cron or every: one of them, not both")
        if every is not None and not isinstance(every, Every):
            raise TypeError(f"every must be an Every, got {type(every).__name__}")
        if start_at is not None and every is None:
            raise ValueError("start_at is for an interval (every)")
        if start_at is not None and start_at.utcoffset() is None:
            raise ValueError("start_at must have a time zone")
        zone_of(timezone)
        check_max_late(max_late)
        self._identity.check(identity)
        data, kind = self._identity.dump(identity)
        now = datetime.now(UTC)
        if cron is not None:
            next_run(cron, timezone, now)  # a bad expression is refused before anything is read

        def change(old: ScheduleRow | None) -> ScheduleRow:
            start = start_at
            if every is not None and start is None:  # count from now, or from what a schedule saved before has
                start = (old.start_at if old is not None else None) or now
            timing: str | Every = every if every is not None else str(cron)
            changed = old is None or (old.cron, old.every, old.start_at, old.timezone) != (cron, every, start, timezone)
            return ScheduleRow(
                id=schedule_id,
                job=declared.name,
                input=input.model_dump(mode="json"),
                identity=data,
                identity_kind=kind,
                cron=cron,
                every=every,
                start_at=start.astimezone(UTC) if start is not None else None,
                timezone=timezone,
                paused=old.paused if old is not None else False,
                next_due=next_run(timing, timezone, now, start_at=start) if changed else old.next_due,
                last_job_id=old.last_job_id if old is not None else None,
                skip_if_running=skip_if_running,
                max_late=max_late,
            )

        await self._modify(schedule_id, change)

    async def pause(self, schedule_id: str) -> None:
        """Nothing of this schedule is due until it is resumed. `LookupError` if there is none."""
        if not await self._pause_row(schedule_id):
            raise LookupError(f"No such schedule: {schedule_id}")

    async def resume(self, schedule_id: str) -> None:
        """Take the next time after now: nothing that fell during the pause runs. A schedule that is not paused is left as it
        is. `LookupError` if there is none."""
        now = datetime.now(UTC)

        def change(old: ScheduleRow | None) -> ScheduleRow | None:
            if old is None:
                raise LookupError(f"No such schedule: {schedule_id}")
            if not old.paused:
                return None
            following = next_run(old.timing, old.timezone, now, start_at=old.start_at)
            return old.model_copy(update={"paused": False, "next_due": following})

        await self._modify(schedule_id, change)

    async def delete(self, schedule_id: str) -> bool:
        """Delete the schedule; `False` if there was none. A job that is running is not cancelled."""
        return await self._delete(schedule_id)

    async def get(self, schedule_id: str) -> ScheduleRow | None:
        """The stored schedule, or `None`."""
        raw = await self._read(schedule_id)
        return self._decode(raw) if raw is not None else None

    async def list(self) -> builtins.list[ScheduleRow]:
        """Every stored schedule, by id."""
        return [self._decode(raw) for raw in await self._read_all()]
