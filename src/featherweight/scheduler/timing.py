"""When a schedule runs: cron expressions and intervals (docs/specs/scheduler.md#time). Everything returned is UTC."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from featherweight.model_settings import require

_Count = Annotated[int, Field(ge=1, strict=True)]


class Every(BaseModel):
    """An interval: every so many `days`, `hours` or `minutes`, exactly one of the three. The runs are counted from the
    schedule's `start_at`. **The unit decides what a clock change does:** `days` are calendar days, so a run keeps its time of
    day in the schedule's time zone; `hours` and `minutes` are elapsed time. `Every(hours=48)` is not `Every(days=2)`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    days: _Count | None = None
    hours: _Count | None = None
    minutes: _Count | None = None

    @model_validator(mode="after")
    def _one_unit(self) -> "Every":
        if sum(value is not None for value in (self.days, self.hours, self.minutes)) != 1:
            raise ValueError("Every takes exactly one of days, hours and minutes")
        return self


def zone_of(timezone: str) -> ZoneInfo:
    """The time zone of an IANA name; `ValueError` for any other string."""
    try:
        return ZoneInfo(timezone)
    except (KeyError, ValueError, OSError, TypeError) as exc:  # `ZoneInfoNotFoundError` is a `KeyError`
        raise ValueError(f"{timezone!r} is not a time zone: use an IANA name, such as 'Europe/London'") from exc


def _aware(moment: datetime, name: str) -> datetime:
    if moment.utcoffset() is None:
        raise ValueError(f"{name} must have a time zone")
    return moment.astimezone(UTC)


def _next_cron(expression: str, zone: ZoneInfo, after: datetime) -> datetime:
    if len(expression.split()) != 5:
        raise ValueError(
            f"{expression!r} is not a cron expression of five fields: minute, hour, day of month, month, day of week"
        )
    cronsim = require("cronsim", "scheduler")
    try:
        times = cronsim.CronSim(expression, after.astimezone(zone))
        for found in times:
            # Asked from inside the second pass of a repeated hour, cronsim can answer with a time of the first pass, which
            # has passed. Local times compare by the wall clock, so compare in UTC and ask again.
            if (moment := found.astimezone(UTC)) > after:
                return moment
    except cronsim.CronSimError as exc:
        raise ValueError(f"{expression!r} is not a cron expression: {exc}") from exc
    raise ValueError(f"the cron expression {expression!r} has no next time")


def _wall_time(day: date, clock: time, zone: ZoneInfo) -> datetime:
    """The moment that the clocks of `zone` say `clock` on `day`. A time that happens twice is the first of them; one that the
    clocks jump over is the moment of the jump, as for a cron expression."""
    local = datetime.combine(day, clock, zone)  # fold=0: the first of two
    moment = local.astimezone(UTC)
    if moment.astimezone(zone).replace(tzinfo=None) == local.replace(tzinfo=None):
        return moment
    # It does not exist. Before the jump the offset is the old one: find the first minute that has the new one.
    probe = local.replace(fold=1).astimezone(UTC).replace(second=0, microsecond=0)
    before = probe.astimezone(zone).utcoffset()
    while probe.astimezone(zone).utcoffset() == before:
        probe += timedelta(minutes=1)
    return probe


def _next_interval(every: Every, zone: ZoneInfo, after: datetime, start_at: datetime) -> datetime:
    if start_at > after:
        return start_at
    if every.days is None:
        step = timedelta(hours=every.hours or 0, minutes=every.minutes or 0)
        return start_at + ((after - start_at) // step + 1) * step
    first = start_at.astimezone(zone)
    clock = first.time()
    passed = (after.astimezone(zone).date() - first.date()).days // every.days
    count = max(passed - 1, 1)  # `start_at` itself has passed
    while True:
        moment = _wall_time(first.date() + timedelta(days=count * every.days), clock, zone)
        if moment > after:
            return moment
        count += 1


def next_run(timing: str | Every, timezone: str, after: datetime, *, start_at: datetime | None = None) -> datetime:
    """The first time of a schedule after `after`, in UTC. `timing` is a cron expression of five fields, read in `timezone`, or
    an `Every`, which needs `start_at`, the time its intervals are counted from (a `start_at` after `after` is itself the
    answer). `ValueError` for an expression, a time zone or a combination that is not valid, and for a timing that is neither. Needs the `scheduler` extra for
    cron."""
    zone = zone_of(timezone)
    after = _aware(after, "after")
    if not isinstance(timing, Every | str):
        raise ValueError(f"a timing is a cron expression or an Every, not {type(timing).__name__}")
    try:
        if isinstance(timing, Every):
            if start_at is None:
                raise ValueError("an interval needs start_at, the time it is counted from")
            return _next_interval(timing, zone, after, _aware(start_at, "start_at"))
        if start_at is not None:
            raise ValueError("start_at is for an interval: a cron expression says its own times")
        return _next_cron(timing, zone, after)
    except OverflowError as exc:
        raise ValueError(f"the next time of {timing!r} is later than a datetime can say") from exc


def latest_run(
    timing: str | Every, timezone: str, first: datetime, now: datetime, *, start_at: datetime | None = None
) -> datetime:
    """The latest time of a schedule that is not before `first` (a time that is due) and not after `now`; `first` itself when
    there is none later. It looks back from `now` in growing steps, so a schedule that was due long ago is not walked run by
    run."""
    first, now = _aware(first, "first"), _aware(now, "now")
    back = timedelta(hours=1)
    while True:
        since = max(first, now - back)
        found = next_run(timing, timezone, since, start_at=start_at)
        if found <= now:
            while (later := next_run(timing, timezone, found, start_at=start_at)) <= now:
                found = later
            return found
        if since == first:
            return first
        back *= 8
