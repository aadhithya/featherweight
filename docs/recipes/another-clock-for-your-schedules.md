# Another clock for your schedules

You may have a clock already: cron, a Kubernetes CronJob, a cloud scheduling service. There are two ways to use it ([other schedulers](../scheduler.md#other-schedulers)): let it be only the **clock** and call `tick()`, or let
it keep the **schedules** and call `trigger`.

## Their clock, your schedule store

Instead of `scheduler.run()`, run one `tick()` each minute. Everything about the schedules stays as [the guide](../scheduler.md) says: catch-up, skipping, time zones.

```python
import asyncio

from pydantic import BaseModel

from featherweight import JobClient, JobContext, SqliteMetadataStore, SqliteQueue, default_db_path, job
from featherweight.scheduler import Scheduler, SqliteScheduleStore


class Report(BaseModel):
    team: str


class Written(BaseModel):
    text: str


@job
async def write_report(ctx: JobContext, input: Report) -> Written:  # your pipeline: your workers run it
    return Written(text=f"report for {input.team}")


async def tick() -> None:
    """tick.py, once a minute: `* * * * * cd /srv/app && python tick.py`, or the command of a Kubernetes CronJob."""
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        async with SqliteScheduleStore(default_db_path(), jobs=[write_report]) as store:
            await Scheduler(store, JobClient(metadata_store, SqliteQueue(metadata_store))).tick()


if __name__ == "__main__":
    asyncio.run(tick())
```

Ticks that overlap or repeat make no second job for a due time. A tick raises only if the schedule store cannot be asked: a run that could not be queued is logged
(`schedule_not_queued`) and tried again at the next tick, so watch the logs, not only the exit code.

## Their schedules

Here the service keeps the schedule and calls you when it fires. You use no `Scheduler` and no schedule store: the handler calls `trigger` with the time the run was **meant** for.

```python
from datetime import datetime

from featherweight import JobAlreadyExists, Trigger


async def fire(client: JobClient, team: str, schedule_name: str, due: datetime) -> str:
    # `due` is the same every time the service delivers this firing, so a redelivery makes no second job
    try:
        return await client.trigger(
            write_report,
            Report(team=team),
            trigger=Trigger(source=f"clock:{team}", id=schedule_name, scheduled_for=due),
        )
    except JobAlreadyExists as exists:
        return exists.job_id  # handled before: answer success, or the service tries again


async def google_cloud_scheduler(client: JobClient, headers: dict[str, str], team: str) -> int:
    """The handler of an HTTP target. Check that the caller is your scheduler before this."""
    due = datetime.fromisoformat(headers["X-CloudScheduler-ScheduleTime"])
    await fire(client, team, "morning-report", due)
    return 200


async def eventbridge_scheduler(client: JobClient, event: dict) -> None:
    """The target's input: {"team": "ops", "due": "<aws.scheduler.scheduled-time>"}"""
    await fire(client, event["team"], "morning-report", datetime.fromisoformat(event["due"]))
```

- **Never use "now" as `scheduled_for`.** A retry would make a second job.
- **`source` must tell apart what must not share a job:** here the team.
- **Their rules apply,** for overlapping runs, lateness, missed runs and clock changes. Read them: they differ between services, and from [ours](../scheduler.md#time-zones-and-clock-changes).
- **Plain cron gives a script no due time,** so with cron use `tick()`.
- A handler that raises asks the service to deliver again, and the next call finishes what is left.
