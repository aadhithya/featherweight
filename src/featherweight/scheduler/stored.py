"""What the two stores that we ship have in common: they keep text, find the job by name as the worker does, and add the methods
that manage schedules (docs/specs/scheduler.md#our-two-stores)."""

import asyncio
import builtins
import json
import logging
import time
from abc import abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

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

LOOKUPS_AT_ONCE = 8  # `jobs_lookup` calls of one `due` call that run together
LOOKUP_KEPT_FOR = 60.0  # seconds that the answer of a lookup, or its timeout, is remembered
LOOKUPS_KEPT = 256  # the most answers that are remembered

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
    schedule that cannot be rebuilt is logged and moved on; one whose lookup fails stays due. Lookups run at most 8 at once, once for each
    job name and identity in a call, and their answers (and timeouts) are remembered for 60 seconds."""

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
        # (job name, identity kind, identity as JSON) -> (until when, the job, or the `JobLookupError` of a timeout)
        self._kept: OrderedDict[tuple[str, str | None, str], tuple[float, Any]] = OrderedDict()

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
    async def _modify(self, schedule_id: str, change: Change, *, replace_unreadable: bool = False) -> None:
        """Read the row, give it to `change`, and write what it returns (`None`: nothing), with no other write between. A row that
        cannot be read is given as `None` when `replace_unreadable`, and raises (`_existing`) when not."""

    @abstractmethod
    async def _pause_row(self, schedule_id: str) -> bool: ...

    @abstractmethod
    async def _delete(self, schedule_id: str) -> bool: ...

    # the contract of the scheduler

    def _existing(self, raw: Mapping[str, Any] | None, replace_unreadable: bool) -> ScheduleRow | None:
        """The row for `_modify`: `None` if there is none, or it cannot be read and may be replaced; else a `ValueError` that names it."""
        if raw is None:
            return None
        try:
            return self._decode(raw)
        except Exception as exc:
            if replace_unreadable:
                logger.error("schedule_unreadable schedule_id=%s error_type=%s", raw["id"], error_fields(exc)[0])
                return None
            raise ValueError(
                f"The schedule {raw['id']!r} cannot be read ({error_fields(exc)[0]}): save it again to replace it"
            ) from exc

    async def due(self, now: datetime, limit: int) -> builtins.list[DueSchedule]:
        found: builtins.list[DueSchedule] = []
        after: Mapping[str, Any] | None = None
        resolved: dict[tuple[str, str | None, str], Any] = {}  # the lookups of this call
        while len(found) < limit:
            page = await self._read_due(now, after, limit)
            rows = [self._try_decode(raw) for raw in page]
            await self._look_up_all([row for row in rows if isinstance(row, ScheduleRow)], resolved)
            for raw, row in zip(page, rows, strict=True):
                after = raw
                schedule = await self._schedule(raw, row, now, resolved)
                if schedule is not None:
                    found.append(schedule)
                    if len(found) == limit:
                        break
            if len(page) < limit:
                break
        return found

    def _try_decode(self, raw: Mapping[str, Any]) -> ScheduleRow | Exception:
        try:
            return self._decode(raw)
        except Exception as exc:
            return exc

    async def _schedule(
        self, raw: Mapping[str, Any], row: ScheduleRow | Exception, now: datetime, resolved: Mapping[Any, Any]
    ) -> DueSchedule | None:
        """The row as a `DueSchedule`, or `None`: it is broken (and dealt with here) or its lookup failed (it stays due)."""
        schedule_id = raw["id"]
        if isinstance(
            row, Exception
        ):  # nothing can be worked out from it: pause it, so that it is not read at every tick
            logger.error("schedule_paused schedule_id=%s error_type=%s", schedule_id, error_fields(row)[0])
            await self._pause_row(schedule_id)
            return None
        try:
            identity = self._identity.load(row.identity, row.identity_kind)
            job = self._job(row, resolved)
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
            try:
                zone_of(row.timezone)
            except ValueError:  # `save` checks zones, so this process cannot load it (no time zone data): it stays due
                logger.error(
                    "schedule_zone_unavailable schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0]
                )
                return None
            try:
                following = next_run(row.timing, row.timezone, now, start_at=row.start_at)
            except ValueError:  # its timing is what is wrong: there is no next time to move it to
                logger.error("schedule_paused schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0])
                await self._pause_row(schedule_id)
            else:
                logger.error("schedule_broken schedule_id=%s error_type=%s", schedule_id, error_fields(exc)[0])
                await self.advance(schedule_id, row.next_due, following, None)
            return None

    def _job(self, row: ScheduleRow, resolved: Mapping[Any, Any]) -> type[Job] | type[AgentBase]:
        job = self._jobs.get(row.job)
        if job is None and self._jobs_lookup is not None and JOB_NAME.fullmatch(row.job):
            job = resolved.get(self._key(row))
            if isinstance(job, BaseException):
                raise job
        if job is None:
            raise UnknownJob(f"The store was not given a job called {row.job!r}, and no lookup knows it")
        return job

    @staticmethod
    def _key(row: ScheduleRow) -> tuple[str, str | None, str]:
        """What a lookup is asked: the job's name and the identity (it may decide by the identity)."""
        return (row.job, row.identity_kind, json.dumps(row.identity, sort_keys=True))

    async def _look_up_all(self, rows: builtins.list[ScheduleRow], resolved: dict[Any, Any]) -> None:
        """Ask for each job name and identity of `rows` once, at most 8 at a time. What was asked in this call is in `resolved`:
        the job, `None` if the lookup does not know it, or the exception."""
        if self._jobs_lookup is None:
            return
        wanted = {
            self._key(row): row
            for row in rows
            if row.job not in self._jobs and JOB_NAME.fullmatch(row.job) and self._key(row) not in resolved
        }
        gate = asyncio.Semaphore(LOOKUPS_AT_ONCE)

        async def ask(key: tuple[str, str | None, str], row: ScheduleRow) -> None:
            async with gate:
                try:
                    resolved[key] = await self._asked(key, row)
                except Exception as exc:
                    resolved[key] = exc

        await asyncio.gather(*(ask(key, row) for key, row in wanted.items()))

    async def _asked(self, key: tuple[str, str | None, str], row: ScheduleRow) -> type[Job] | None:
        """The answer of the lookup: remembered for 60 seconds if it found a job, and so is a timeout. Another failure, and a job
        that it does not know, are not."""
        kept = self._kept.get(key)
        if kept is not None:
            if kept[0] > time.monotonic():
                self._kept.move_to_end(key)
                if isinstance(kept[1], BaseException):
                    raise kept[1]
                return kept[1]
            del self._kept[key]
        assert self._jobs_lookup is not None
        identity = self._identity.load(row.identity, row.identity_kind)
        try:
            job = await look_up(self._jobs_lookup, row.job, None, identity, self.jobs_lookup_timeout)
        except JobLookupError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                self._remember(key, exc)
            raise
        if job is not None:
            self._remember(key, job)
        return job

    def _remember(self, key: tuple[str, str | None, str], answer: Any) -> None:
        self._kept[key] = (time.monotonic() + LOOKUP_KEPT_FOR, answer)
        self._kept.move_to_end(key)
        while len(self._kept) > LOOKUPS_KEPT:
            self._kept.popitem(last=False)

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
        dumped = input.model_dump(mode="json")
        try:  # what is stored must load again, or the schedule is broken at every period (a required field with `exclude=True`)
            declared.input_model.model_validate(dumped)
        except ValidationError as exc:
            fields = ", ".join(
                f"{'.'.join(str(part) for part in e['loc']) or 'input'}: {e['type']}"
                for e in exc.errors(include_input=False, include_url=False)
            )
            raise ValueError(
                f"the input cannot be loaded again from what is stored ({fields}): give those fields defaults"
            ) from exc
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
                input=dumped,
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

        await self._modify(schedule_id, change, replace_unreadable=True)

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
        """The stored schedule, or `None`. `ValueError` for one that cannot be read."""
        raw = await self._read(schedule_id)
        return self._existing(raw, False) if raw is not None else None

    async def list(self) -> builtins.list[ScheduleRow]:
        """Every stored schedule, by id. One that cannot be read is left out, and logged (`schedule_unreadable`)."""
        rows: builtins.list[ScheduleRow] = []
        for raw in await self._read_all():
            row = self._try_decode(raw)
            if isinstance(row, ScheduleRow):
                rows.append(row)
            else:
                logger.error("schedule_unreadable schedule_id=%s error_type=%s", raw["id"], error_fields(row)[0])
        return rows
