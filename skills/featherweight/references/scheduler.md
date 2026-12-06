<!-- Copied from docs/scheduler.md by scripts/build_skill.py. Edit the original, not this file. -->

# Scheduled jobs

`featherweight.scheduler` runs a job when it is due: every morning, every two days, every ten minutes. A **schedule store** says which schedules are due, the **scheduler** calls
[`client.trigger`](submitted-jobs.md#one-job-for-one-event-trigger) for each, and your [workers](submitted-jobs.md) run the jobs. The scheduler runs no job and calls no model itself.
It is for [jobs on a queue](submitted-jobs.md), and nothing else in featherweight needs it. The [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/scheduler.md) says what it does and why.

```
pip install 'featherweight[scheduler]'    # cron expressions and time zone data; PostgresScheduleStore needs the postgres extra too
```

- [A first schedule](#a-first-schedule)
- [Saving and managing schedules](#saving-and-managing-schedules)
- [When a run is due](#when-a-run-is-due)
- [Time zones and clock changes](#time-zones-and-clock-changes)
- [Who a schedule is for](#who-a-schedule-is-for)
- [What is kept](#what-is-kept)
- [When something goes wrong](#when-something-goes-wrong)
- [Schedules in your own table](#schedules-in-your-own-table)
- [Other schedulers](#other-schedulers)
- [What is not here](#what-is-not-here)

## A first schedule

```python
import asyncio

from pydantic import BaseModel

from featherweight import AgentRunner, JobClient, JobContext, JobWorker, SqliteMetadataStore, SqliteQueue, job
from featherweight.scheduler import Scheduler, SqliteScheduleStore


class Mailbox(BaseModel):
    name: str


class Sorted(BaseModel):
    count: int


@job
async def triage_mail(ctx: JobContext, input: Mailbox) -> Sorted:  # your pipeline: run agents with ctx.run
    return Sorted(count=0)


async def main() -> None:
    async with SqliteMetadataStore("app.db") as metadata_store:
        queue = SqliteQueue(metadata_store)
        async with SqliteScheduleStore("schedules.db", jobs=[triage_mail]) as store:
            await store.save(
                "morning-triage", triage_mail, Mailbox(name="inbox"), cron="0 8 * * *", timezone="Europe/London"
            )
            scheduler = Scheduler(store, JobClient(metadata_store, queue))
            worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[triage_mail])
            await asyncio.gather(worker.run(), scheduler.run())  # until you stop them


asyncio.run(main())
```

The scheduler and the worker are separate objects: in production they are usually separate processes, and you run as many of each as you need. They share the queue and the metadata store, and the processes that
save or read schedules share the schedule store.

## Saving and managing schedules

`SqliteScheduleStore(path, jobs=...)` is for local work, `PostgresScheduleStore(dsn, jobs=...)` for deployment. Each has tables of its own; it may use the file or the schema of the run log, or another.
The Postgres store keeps a connection pool of its own, of `pool_size=` connections at most (else `FTW_PG_POOL_SIZE`, else 5), as `PostgresMetadataStore` does.

```python
await store.save("weekly-report", report, Report(team="ops"), cron="0 9 * * 1", timezone="Europe/Berlin")
await store.save("sync", sync_mail, Mailbox(name="inbox"), every=Every(minutes=15), timezone="UTC")

await store.pause("sync")
await store.resume("sync")  # the next time after now: nothing from the pause is run
await store.delete("sync")  # a job that is running is not cancelled
rows = await store.list()  # ScheduleRow: the job's name, the input as JSON, next_due, paused, last_job_id, ...
row = await store.get("weekly-report")  # None if there is no such schedule
```

**A row that cannot be read** (written by a newer featherweight, or edited by hand): `list` leaves it out and logs `schedule_unreadable`, `get` and `resume` raise a `ValueError` that names it,
and `save` replaces it.

| `save` | |
|---|---|
| `schedule_id`, `job`, `input` | The id is yours (1 to 512 bytes). The job is a `Job` class, a `@job` function or a plain agent class, with an instance of its input model |
| `cron` **or** `every` | One of the two. `cron` has five fields: minute, hour, day of month, month, day of week. No seconds |
| `timezone` | Required: an IANA name such as `Europe/London`. "8 o'clock" means nothing without one |
| `start_at` | With `every`: the time the intervals are counted from, with a time zone. Without it, the first run is one interval after the save |
| `identity` | [Who the job is for](#who-a-schedule-is-for) |
| `skip_if_running` | `True` by default: [nothing is queued while the last job has not ended](#when-a-run-is-due) |
| `max_late` | `None` by default, or how late a run may still start: 5 minutes at least |

The input must load again from what is stored, so a required field marked `exclude=True` is refused at `save` (it needs a default).

**Cron or an interval.** Cron says times of the day, week and month. It cannot say "every 2 days" (`*/2` as the day starts over each month): use `Every`, which takes exactly one of `days`, `hours` or `minutes`.

**Saving an id again replaces it,** so code can save its schedules at every start. `next_due` is kept unless the cron expression, the interval, `start_at` or the time zone changed, a paused schedule stays
paused, and without `start_at` an interval keeps the one it has. Two things follow:

- **Nothing is deleted because your code stopped saving it.** Call `delete`.
- **Ids are one space.** Give each user's schedules ids of their own (generate them).

## When a run is due

`await scheduler.run()` looks every 60 seconds (`FTW_SCHEDULER_INTERVAL`) until `await scheduler.stop()` or cancellation. `await scheduler.tick()` is one look, then return. A run due at 9:00 may start at 9:01.

For each due schedule the scheduler triggers the job and moves the schedule to its next time:

| Situation | What happens |
|---|---|
| The scheduler was off and runs were missed | **One** catch-up run, for the latest missed time. The older ones are dropped |
| `max_late` is set and the run is later than that | It is not triggered. The schedule goes to its next time |
| The last job has not ended (`skip_if_running`) | Nothing is queued: a job that waits on the queue has not ended either. The schedule goes to its next time. This is best effort: [see the limits](#when-something-goes-wrong) |
| Two schedulers share a store | One job for each due time, because it is a [trigger](submitted-jobs.md#one-job-for-one-event-trigger). No leader is needed |

The job of a scheduled run has `trigger_source="schedule"`, `trigger_id=` the schedule's id and `scheduled_for=` the time it was due. A job's context does not give the time yet; the run log row has it
(`await client.status(job_id)`).

**A job can run again by itself,** as any job on a worker, so it must be [safe to run twice](submitted-jobs.md#the-worker).

## Time zones and clock changes

A cron expression, and the time of day of an interval in days, are read in the schedule's time zone. What is stored and triggered is UTC.

| Schedule | Spring (the clock skips an hour) | Autumn (an hour happens twice) |
|---|---|---|
| Daily at a time in that hour | Runs once, when the clock jumps | Runs once, the first time |
| Cron, every hour | One run fewer | One run more |
| `Every(days=...)` | As the daily time; later days are back at the usual time | As the daily time |
| `Every(hours=...)`, `Every(minutes=...)` | Elapsed time: not touched | Elapsed time: not touched |

So `Every(days=2)` keeps its time of day, and `Every(hours=48)` is 48 hours, whose time of day moves with the clocks.

`next_run(timing, timezone, after, *, start_at=None)` gives the first time after `after`, to show a user when a schedule would run:

```python
from featherweight.scheduler import Every, next_run

next_run("0 8 * * 1-5", "Europe/London", datetime.now(UTC))
next_run(Every(days=2), "Europe/London", datetime.now(UTC), start_at=first_run)
```

## Who a schedule is for

A schedule keeps an [identity](agents.md#who-is-asking-the-identity-of-a-run), and every run of it has it. Declare the type on the store, as on the worker:

```python
store = SqliteScheduleStore("schedules.db", jobs=[triage_mail], identity_type=Teacher)
await store.save(
    schedule_id, triage_mail, Mailbox(name="inbox"), cron="0 8 * * *", timezone="UTC", identity=Teacher(user_id="u1")
)
worker = JobWorker(metadata_store, queue, runner, jobs=[triage_mail], identity_type=Teacher)
```

- **It is as old as the schedule.** featherweight does not know whether the user may still do what they could. A tool [checks at each call](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/a-tool-that-gets-a-token-for-its-identity.md).
- **Keep it small and without secrets:** an id. A tool gets a fresh token when it runs.
- **featherweight knows no users.** Who may create, see or delete a schedule is your application's check.

**Jobs that are not declared in code** work as on a worker: `jobs_lookup=` on the store is asked for a name that `jobs` does not have, with the job hash `None` (the definition as it is now)
([jobs that are not declared in code](submitted-jobs.md#jobs-that-are-not-declared-in-code)). The store asks at most 8 at a time, once for each job name and identity, and keeps the answer for
60 seconds (so a definition that you changed shows within a minute); a lookup that times out is not asked again for the same 60 seconds.

## What is kept

The run log keeps metadata only, as always. **The two schedule stores also keep the input and the identity of each schedule,** because a run weeks later needs them. Secure the store as you secure the queue,
put no secret in either, mark a field `exclude=True` if it must not be stored (it needs a default), and delete a user's schedules when the user goes. An id is written to the run log, so put no personal data in it.

## When something goes wrong

Nothing here stops the scheduler. Its log lines hold ids and names only:

| Log line | Meaning |
|---|---|
| `schedule_triggered` | A job was queued |
| `schedule_skipped` | The last job has not ended. If this repeats, look for a [stuck job](submitted-jobs.md#stuck-jobs): it holds its schedule |
| `schedule_late` | Later than `max_late` |
| `schedule_broken` | It cannot run as it is: a job that nothing knows, or an input or an identity that no longer fits. It is moved to its next time and works again once fixed. A run that `trigger` rejects with a `TypeError` or `ValueError` is tried at the next three looks, and then skipped the same way |
| `schedule_paused` | A row that cannot be read, or whose cron expression or interval is not valid, has no next time, so it is paused. `resume` it once it is fixed |
| `schedule_zone_unavailable` | The process cannot load the schedule's time zone (no time zone data: `featherweight[scheduler]` brings `tzdata`). It stays due and runs once the data is there |
| `schedule_unreadable` | `list` left out a row that cannot be read |
| `schedule_already_triggered` | `trigger` said that this run was made before: a retry after a crash, or two stores with one schedule id and one run log |
| `schedule_not_queued` | The queue, the run log or `jobs_lookup` failed. It stays due and is tried again at the next look |
| `scheduler_tick_failed` | The schedule store could not be asked |

One limit to know: a run whose message could not be sent is retried only while it is the latest. If the next time comes first, that job stays `INIT`, and `list_stuck` finds it. A sweep of yours leaves the jobs of a schedule (`source` `"schedule"`) to the scheduler, and may fail one once a newer run has replaced it: [the sweep in the book](book/05-in-production/07-events-and-schedules.md).

More limits to know:

- **A job whose message was lost** (queued, then gone) holds its schedule for ever, and is not listed as stuck: end it with `client.fail(job_id)`.
- **Skipping is best effort.** A crash between queueing a run and saving it, or an edit of the schedule in that moment, can lose the last job, and a later run can then start beside a running one. A job that must never overlap needs a lock of your own, or another scheduler. With a scheduling service of your own, skipping is your code.
- **`pause` and `delete` do not stop a run** whose batch is being worked through.
- **Keep `max_late` above the time between ticks:** a run that was due just after a tick is later than a shorter `max_late` at the next one, and is dropped.
- **A schedule more frequent than the ticks** runs once a tick, and **several schedulers** can trigger both a missed run and the new one.

## Schedules in your own table

If your application already has a table of what each user asked for, make that the schedule store: subclass `ScheduleStore` and write `due` and `advance`. There is then one record for each schedule, with your
columns, your users and your rules, and featherweight is given only what is due.

```python
await testing.check_schedule_store(make_store, samples, pause=pause, break_schedule=break_schedule)
```

The kit checks your class, and **you give it examples of your own schedules**: at least four `DueSchedule`s with different ids, as your application has them (its jobs, users, timing and limits). What an example holds must
come back, so the kit asks nothing of how your table looks: no `max_late` column, only cron, or integer ids are all fine, because your examples fit your table. The kit sets only `next_due` and `last_job_id`. It checks
`due` (order, limit, every field including the identity), that `advance` is conditional and atomic and moves only the schedule it is given, that a paused schedule is not due, and that broken rows hide no other.
Give examples that differ in everything your application lets differ (two users, an interval in hours and one in days): **it checks only what they show.** `pause` and `break_schedule` have no default; pass `None`
for one that your table cannot do. A whole one, over a table with users: [a schedule store over your own table](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/a-schedule-store-over-your-own-table.md).

## Other schedulers

featherweight meets every scheduler at `trigger`, so you can keep the one you have.

| Setup | Schedules are kept in | The clock is | Your code calls |
|---|---|---|---|
| This scheduler | a schedule store | `scheduler.run()` | |
| **Their clock** | a schedule store | cron, a Kubernetes CronJob or a scheduling service, once a minute | `scheduler.tick()` |
| **Their schedules** | their service (EventBridge Scheduler, Google Cloud Scheduler, Temporal, ...) | theirs | `client.trigger(...)` |

With their schedules you use neither `Scheduler` nor `ScheduleStore`: whatever receives a firing calls `trigger` with the time the run was **meant** for, and takes `JobAlreadyExists` as done, because such services
deliver more than once. Their rules for overlap, lateness, missed runs and clock changes apply, not the ones on this page. Both ways, running: [another clock for your schedules](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/another-clock-for-your-schedules.md).

## What is not here

- One-off runs at a time, and intervals in weeks, months, seconds or mixed units.
- Running every missed time. A job that needs each period works out what it missed.
- Resumable scheduled jobs.
- A tool that lets an agent create a schedule: the agent proposes, the user approves and your code saves ([a schedule that an agent proposes](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/a-schedule-that-an-agent-proposes.md)).
- A UI, and stores for scheduling services.
