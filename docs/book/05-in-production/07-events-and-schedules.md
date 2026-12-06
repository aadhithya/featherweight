<!-- nav:top -->
[Book](../README.md) › [Part 5: In production](../README.md#part-5-in-production) › Events and schedules  [![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)
<!-- /nav:top -->

# Events and schedules

Start jobs that nobody asked for: when something happens, and when the time comes.

So far you submitted each job yourself. A proactive app starts them on its own: a report arrives by mail, or it is 8 in the morning. Install the extra: `pip install 'featherweight[scheduler]'`.

<!-- code: code/5-7/app.py -->
```python
"""Chapter 5-7: a job started by an event, and a job started by a schedule."""

import asyncio
from pathlib import Path

from digest import Reports, summarise_all
from once import once
from sweep import sweep

from featherweight import AgentRunner, JobClient, JobWorker, SqliteMetadataStore, SqliteQueue, Trigger, default_db_path
from featherweight.scheduler import Scheduler, SqliteScheduleStore


async def main() -> None:
    reports = Reports(paths=sorted(str(p) for p in Path("reports").glob("*.txt"))[:1])  # one is enough here
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        queue = SqliteQueue(metadata_store)
        client = JobClient(metadata_store, queue)
        worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[summarise_all])
        running = asyncio.create_task(worker.run())

        event = Trigger(source="mail:ops", id="msg-7")  # the mailbox, and the id that the message has
        first = await once(client, reports, event)
        print("same event, same job:", first == await once(client, reports, event))

        async with SqliteScheduleStore(default_db_path(), jobs=[summarise_all]) as store:
            await store.save("morning", summarise_all, reports, cron="0 8 * * *", timezone="Europe/London")
            row = await store.get("morning")
            assert row is not None
            await Scheduler(store, client).tick(now=row.next_due)  # as if it were 8:00. In real life: `run()`
            row = await store.get("morning")
            assert row is not None and row.last_job_id is not None

        print("event:", (await client.wait(first)).status.value)
        print("scheduled:", (await client.wait(row.last_job_id)).status.value)
        await sweep(client, {event.source: reports})  # what you kept, by the source of the event

        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
```

```
same event, same job: True
event: SUCCESS
scheduled: SUCCESS
stuck: 0 failed: 0
```

```
docker compose run --rm --no-deps book python 5-7/app.py
```

One event, one job, however often it is reported:

<!-- code: code/5-7/once.py -->
```python
"""Chapter 5-7: one job for one event, however often the event is reported."""

from digest import Reports, summarise_all

from featherweight import JobAlreadyExists, JobClient, Trigger


async def once(client: JobClient, reports: Reports, trigger: Trigger) -> str:
    try:
        return await client.trigger(summarise_all, reports, trigger=trigger)
    except JobAlreadyExists as exists:  # reported before: nothing is sent
        return exists.job_id
```

A job on a queue can be left with no worker working on it. A sweep of yours finds those:

<!-- code: code/5-7/sweep.py -->
```python
"""Chapter 5-7: a sweep for the jobs that no worker is working on. Run it on a schedule of its own."""

from datetime import timedelta

from digest import Reports, summarise_all
from once import once

from featherweight import JobClient


async def sweep(client: JobClient, inputs: dict[str, Reports], older_than: timedelta = timedelta(minutes=10)) -> None:
    """`inputs` is what your app kept, by the `source` of the event: featherweight keeps none, so only you can send a job again."""
    stuck = await client.list_stuck(older_than=older_than)
    to_fail, unknown = [], []
    for found in stuck:
        if found.can_trigger_again and found.trigger:  # never queued
            if (
                found.trigger.source == "schedule"
            ):  # a schedule's: its scheduler sends it again, with the input it saved
                continue
            reports = inputs.get(found.trigger.source) if found.name == summarise_all.name else None
            if reports is None:  # not a job and an event that you know: say so, and leave it
                unknown.append(found.job_id)
            else:
                await once(client, reports, found.trigger)  # the same job, with your input
        else:
            to_fail.append(found)
    failed = await client.fail_stuck(to_fail)
    print("stuck:", len(stuck), "failed:", len(failed))
    if unknown:
        print("no input for:", ", ".join(unknown))
```

**What to notice**

- **`trigger`, not `submit`, for what happens.** A mail can be reported twice and a call can stop halfway: for one job name, `source`, `id` and time there is one job, and calling again finishes what is left.
- **A schedule is data.** `save` writes a job, its input, a cron expression and a time zone. Saving the same id again replaces it, so saving at every start does no harm.
- **The scheduler only triggers.** `Scheduler` asks the store what is due and calls `trigger`; your worker runs the job. `run()` looks once a minute until you stop it, and can be a process of its own.
- **It does not pile up.** By default nothing is queued while the last job of a schedule has not ended, and after a pause or an outage there is one catch-up run, not one for each missed time. Skipping is best effort: a crash at the wrong moment can lose track of the last job, so a job that must never overlap itself needs a lock of its own.
- **A stuck job holds its schedule.** A job whose worker was lost stays unfinished until your sweep fails it, and the schedule skips its runs until then. A job whose message was never sent does not: the scheduler calls `trigger` for it again at its next tick, while it is the latest run, so the sweep leaves a `"schedule"` job to the scheduler. If a newer run has replaced it, the sweep may fail it.
- **The sweep sends again only what it can.** featherweight keeps the input of a schedule and none of an event, so the sweep above sends again only an event it has the input for (found by the job's name and the event's `source`), and says which others it left.

> **Why a store and not a list in code.** Schedules are often made while the app runs, by a user. The store is a class of two methods, so your own table of users' schedules can be it. See [the scheduler spec](../../specs/scheduler.md#the-store).

**Also possible**

- [Intervals, time zones, identity and missed runs](../../scheduler.md), in the guide.
- [A schedule store over your own table](../../recipes/a-schedule-store-over-your-own-table.md), with users.
- [Another clock or scheduling service](../../recipes/another-clock-for-your-schedules.md) instead of this scheduler.

Next: Part 6 shows how to plug in your own storage.

<!-- nav:bottom -->
---

[← Approvals](06-approvals.md) · [Part 5: In production](../README.md#part-5-in-production) · [Postgres →](../06-bring-your-own-storage/01-postgres.md)
<!-- /nav:bottom -->
