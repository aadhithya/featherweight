# Scheduler

Status: **built** (decided 2026-12-05).

It makes jobs run when they are due. It is built on [triggers](submitted-jobs.md#triggers): the scheduler asks a store what is due and
calls `client.trigger`, and workers run the jobs. It runs no job and calls no model itself.

- [Goal](#goal)
- [The parts](#the-parts)
- [A schedule](#a-schedule)
- [Cron or an interval](#cron-or-an-interval)
- [The store](#the-store)
- [The scheduler](#the-scheduler)
- [Time](#time)
- [Our two stores](#our-two-stores)
- [A store of your own](#a-store-of-your-own)
- [Other schedulers](#other-schedulers)
- [What is kept](#what-is-kept)
- [Logging](#logging)
- [Known limits](#known-limits)
- [Decisions](#decisions)
- [Not supported](#not-supported)
- [Tests](#tests)

## Goal

featherweight is for proactive apps and workflows: jobs that run on a schedule, as well as on an event. A schedule is often made while
the application runs ("check my email every morning"), by a user, through the application's own screens or an agent's proposal
([approvals](approvals.md)), and sometimes in code. The jobs can be written in code, or built from stored definitions
([jobs that are not declared in code](submitted-jobs.md#jobs-that-are-not-declared-in-code)).

The application's data stays the application's. featherweight knows no users: whose schedule it is, who may make one and what may be
done with it are in the application's store and code.

**Events** need nothing from the scheduler: whatever receives an event calls `trigger`.

## The parts

| Part | What it does |
|---|---|
| `ScheduleStore` | An abstract class: which schedules are due, and moving one on. **It holds one record for each schedule** |
| `Scheduler` | A loop: asks the store, calls `client.trigger`, moves the schedule to its next time |
| `SqliteScheduleStore`, `PostgresScheduleStore` | The stores we ship, with methods to save, pause and delete schedules |
| `next_run` | The next time of a cron expression or an interval |
| `Every` | An interval: every so many days, hours or minutes |

They are in `featherweight.scheduler`, which nothing else in featherweight imports (the [conformance kit](#a-store-of-your-own) does, when it is called). Its cron library comes with the extra
`featherweight[scheduler]`, which `all` includes. The Postgres store needs the `postgres` extra too.

`metadata_store` below is a [`MetadataStore`](persistence.md#the-name-metadatastore).

```python
from featherweight.scheduler import Scheduler, SqliteScheduleStore

store = SqliteScheduleStore("schedules.db", jobs=[TriageMail])
async with store:
    await store.save("morning-triage", TriageMail, Mailbox(), cron="0 8 * * *", timezone="Europe/London")
    scheduler = Scheduler(store, JobClient(metadata_store, queue))
    worker = JobWorker(metadata_store, queue, runner, jobs=[TriageMail])
    await asyncio.gather(worker.run(), scheduler.run())
```

## A schedule

What the scheduler gets for a schedule that is due, a frozen Pydantic model:

| `DueSchedule` field | |
|---|---|
| `id` | Chosen by the application. 1 to 512 bytes (UTF-8), the limit of a trigger's `id` |
| `job` | The `Job` class or plain agent class to run, **already found by the store** |
| `input` | An instance of the job's input model |
| `identity` | Who the job is for ([identity](identity.md)), or `None` |
| `cron` | A cron expression, or `None`. Five fields: minute, hour, day of month, month, day of week. No seconds |
| `every` | An `Every`, or `None`. **A schedule has `cron` or `every`, never both and never neither** |
| `start_at` | With `every`: the time the intervals are counted from, with a time zone. `None` with `cron` |
| `timezone` | An IANA name, such as `Europe/London`. Required: there is no default |
| `next_due` | The time that is due, with a time zone |
| `last_job_id` | The job of the last run that was triggered, or `None` |
| `skip_if_running` | `True` (the default): nothing is queued while the last job has not ended |
| `max_late` | `None` (the default), or how late a run may still start: at least 5 minutes |

A paused schedule is never due, so it has no field here: pausing is the store's.

## Cron or an interval

Cron says times of the day, week and month. It cannot say "every 2 days": `*/2` as the day of the month starts over each month. That is an
interval:

```python
class Every(BaseModel):  # frozen: exactly one of the three, a whole number of 1 or more
    days: int | None = None
    hours: int | None = None
    minutes: int | None = None
```

The runs are `start_at`, `start_at` plus one interval, plus two, and so on. They are counted from `start_at`, so a late run moves none of
the later ones.

**The unit decides what happens at a clock change:**

- **`days` are calendar days:** each run is at the time of day that `start_at` has in the schedule's time zone, summer and winter.
- **`hours` and `minutes` are elapsed time:** `Every(hours=48)` is 48 hours, and its time of day moves with the clocks. It is not `Every(days=2)`.

`Every` is a type of its own because a `timedelta` cannot tell the two apart.

## The store

```python
class ScheduleStore(ABC):
    async def connect(self) -> None: ...  # and close(), and `async with`

    @abstractmethod
    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        """Up to `limit` schedules with `next_due <= now` that are not paused, the longest due first."""

    @abstractmethod
    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        """Set `next_due`, only if it is still `expected`. `job_id` becomes `last_job_id`; `None` leaves it. In one atomic step."""
```

- **Only what the scheduler calls.** Creating, changing, pausing and deleting are not in the class: they are the application's, or the
  methods of [our two stores](#our-two-stores).
- **`advance` is conditional,** so that a schedule that was changed meanwhile, or moved by another scheduler, is left alone. It returns
  `False` then, and for a schedule that is gone.
- **One broken schedule never makes `due` fail or hides the others.** A schedule that cannot be made into a `DueSchedule` is the store's
  to deal with: it is left out, logged, and moved on or paused, so that it does not stay at the front of every batch.

## The scheduler

```python
scheduler = Scheduler(store, client)
# one pass over what is due, then return: for cron or a Kubernetes CronJob. `tick(now=...)` is for tests
await scheduler.tick()
await scheduler.run()  # tick, wait, tick: until stop() or cancellation
await scheduler.stop()
```

It is its own object and not part of the worker, so each is run as many times as it is needed. `run` ticks every
`FTW_SCHEDULER_INTERVAL` seconds, 60 by default ([configuration](configuration.md)). A cron expression's smallest step is a minute, and
[reliability comes before speed](submitted-jobs.md#decisions): a run due at 9:00 may start at 9:03.

A tick takes the due schedules in batches. It asks for the next batch at once only if every schedule of a full batch was moved on: a schedule
that another scheduler moved meanwhile (`advance` returns `False`) counts as moved on, so that several schedulers do not each stop after one batch.
For each schedule:

1. **The run that is due** is the latest time of the schedule that is not before `next_due` and not after now. Earlier ones that
   were missed are dropped: **there is never more than one catch-up run.**
2. **Too late:** with `max_late`, a run that is later than that is not triggered. Without it, a missed run can start until the next one is
   due, when the newer one takes its place.
3. **Still running:** with `skip_if_running`, nothing is triggered while the job of `last_job_id` is not `SUCCESS`, `FAILED` or
   `CANCELLED`. A job that waits in the queue has not ended. A job that no longer exists has.
4. **Trigger:** `client.trigger(job, input, identity=identity, trigger=Trigger(source="schedule", id=schedule.id, scheduled_for=run))`.
   `JobAlreadyExists` means that this run was made before: its `job_id` is taken.
5. **Advance** to the first time of the schedule after now.

A run that is not triggered (2 and 3) is not made up later: the schedule goes on to its next time.

**When something fails:**

| What | The schedule |
|---|---|
| `due` raises | Nothing happens in this tick. `run` logs it and goes on |
| `trigger` raises `TypeError` or `ValueError` (the input or the identity does not fit, or a queue or run log of your own raises one for a fault of its own) | It stays due, and is tried again at the next tick. After the **third** failure of one run it is skipped: logged as `schedule_broken`, and the schedule moves to its next time (it is not paused) |
| `trigger` raises anything else (the queue or the run log is away) | It stays due, and is tried again at the next tick, for as long as the run is the latest |
| The process dies after `trigger` and before `advance` | The next tick triggers the same run, gets `JobAlreadyExists` and advances |
| `advance` returns `False` | Nothing more: someone else changed it |

The three tries are counted in the scheduler's memory, for each schedule and `next_due`: a restart starts the count again, and each scheduler counts its own. There
is no separate check of the input before the call: a schedule whose input does not fit is rejected by `trigger` before anything is written or sent, so trying it
three times costs nothing.

`run` does not end because of one of these, as [the worker](submitted-jobs.md#the-worker) does not.

**Several schedulers can run on one store** with no leader: for one due time, `trigger` makes one job ([known limits](#known-limits)).

**A schedule's id must be unique among all schedules whose jobs go to one run log,** also across stores: the trigger is
`("schedule", id, time)` under the job's name.

## Time

- `next_due` and `scheduled_for` are UTC. A cron expression, and the time of day of an interval in days, are read in the schedule's time zone.
- `next_run(timing, timezone, after, *, start_at=None) -> datetime` is public: `timing` is a cron expression or an `Every`, and the answer is the
  first of its times after `after`. An `Every` needs `start_at`, and a `start_at` that is after `after` is itself the answer. It raises `ValueError`
  for an expression, a time zone or a combination that is not valid, and for a timing that is neither a string nor an `Every`.
- **The library is [`cronsim`](https://github.com/cuu508/cronsim),** and we take its behaviour at clock changes, which is that of Debian's
  cron. Checked with 2.9 on `Europe/Berlin`:

| Schedule | Spring (02:00 jumps to 03:00) | Autumn (the hour from 02:00 happens twice) |
|---|---|---|
| Daily at 02:30 | once, at 03:00 | once, the first time |
| Cron, every hour (`0 * * * *`) | one run fewer | one run more |

**Intervals:** `days` follows the first row (a time of day that does not exist runs when the clock jumps, and one that happens twice runs
the first time). The next days are counted from `start_at`, so the move does not stay. `hours` and `minutes` are not touched by a clock change.

- **A time that has passed is never taken as the next one.** Asked from inside the second pass of the repeated hour, `cronsim` 2.9 gives
  the first 02:30, which has passed. `next_run` compares in UTC (not in local wall time) and asks again until the time is after `after`.

## Our two stores

`SqliteScheduleStore(path, *, jobs=(), jobs_lookup=None, identity_type=None)` is for local development.
`PostgresScheduleStore(dsn, schema="featherweight", pool_size=None, *, jobs=(), jobs_lookup=None, identity_type=None)` is for deployment. Each has its
own tables and its own migrations, and does not need to be in the same file or database as the run log.

They keep text, so they find the job themselves, **as the worker does**: `jobs` by name first, then `jobs_lookup(name, None, identity)`
for any other, with the same checks and the same timeout (`FTW_JOBS_LOOKUP_TIMEOUT`). `None` as the job hash asks for the definition as
it is now. `identity_type` rebuilds the identity, as for the worker. The Postgres store keeps a pool of its own, of at most `pool_size`
connections (else `FTW_PG_POOL_SIZE`, else 5: [configuration](configuration.md)), as `PostgresMetadataStore` does. A process that uses both can hold up to twice that.

**A write that is cancelled never leaves the sqlite store inside a transaction.** One that is cancelled while it waits for another process's write lock
ends when that wait ends (30 seconds at most), because the connection has to be given back clean.

**Lookups are bounded.** A `due` call runs at most 8 lookups at once, and asks once for each job name and identity. The answers of the last 60 seconds are kept (256 at most,
by job name **and** identity, since a lookup may decide by the identity), so a definition that was changed can take up to a minute to show. A lookup that times out
is remembered for the same 60 seconds, so that a hanging definition store is not paid for at every tick by every schedule that needs it. A failure is never kept as an
answer, and a job that the lookup does not know is not kept at all.

They add what the application needs to manage schedules:

| Method | |
|---|---|
| `save(schedule_id, job, input, *, timezone, cron=None, every=None, start_at=None, identity=None, skip_if_running=True, max_late=None)` | Create the schedule, or replace the one with this id |
| `pause(schedule_id)`, `resume(schedule_id)` | `resume` takes the next time after now: nothing that fell during the pause runs. An interval keeps counting from `start_at` |
| `delete(schedule_id)` | Delete it. A job that is running is not cancelled |
| `get(schedule_id)`, `list()` | The stored rows (`ScheduleRow`: the fields as stored, with `paused`). The job is its name and the input is JSON |

- **`save` is checked** before anything is written: the id, one of `cron` and `every`, the cron expression, the time zone, `start_at` (only with
  `every`, and with a time zone), `max_late`, that the input is of the job's input model, and that it can be loaded again (it is dumped and validated:
  a required field marked `exclude=True` is refused here, and not at every period).
- **Without `start_at`,** a new interval schedule first runs one interval after it is saved, and one that is saved again keeps the
  `start_at` it has, so that saving at every start does not push the next run away.
- **Saving an id again** replaces what was saved. A paused schedule stays paused, and `last_job_id` stays. `next_due` is kept unless the
  cron expression, the interval, `start_at` or the time zone changed. So code that saves its schedules at every start does no harm, and it also overwrites a change
  that was made elsewhere to the same id.
- **Nothing is deleted because code no longer saves it.** Call `delete`.
- **Ids are one space.** Two users' schedules with one id are one schedule, so generate ids for schedules that users make.

**A broken row** (a job name that nothing knows, an input or an identity that no longer fits) is left out of `due`, logged
(`schedule_broken`) and moved to its next time, so it works again once it is fixed. **A row that cannot be read** at all, or whose timing is not valid (an expression
or an interval that cannot be worked out), has no next time to move to: it is paused (`schedule_paused`, a line of its own), and `resume` starts it again once it is
fixed. **A time zone that this process cannot load** is not the row's fault, because `save` checks zones: the schedule stays due, is left out of this answer, and is
logged (`schedule_zone_unavailable`), so it runs again once the time zone data is there. (`featherweight[scheduler]` brings `tzdata`.) **A lookup that fails or takes too long** is not
the row's fault either: the schedule stays due, is left out of this answer, and never keeps others from being returned.

**Do not run an older scheduler against schedules that a newer featherweight saved:** it may not understand a row (a new interval unit, for example), and pauses it.
`resume` starts such a row again.

**Reading a row that cannot be read:** `save` replaces it (what the row had, such as a pause or `last_job_id`, is lost, as it could not be read). `list` leaves it out and
logs `schedule_unreadable schedule_id= error_type=`. `get` and `resume` raise a `ValueError` that names the schedule.

## A store of your own

An application that has users keeps its schedules in its own table, with whatever columns it needs, and implements the two methods over
it. There is then one record for each schedule: nothing in featherweight can be left over when the application deletes its own, and no
user is known to featherweight. It finds the job and builds the input and the identity however it likes. It sets `next_due` with `next_run`
when it creates a schedule, changes its timing or resumes it. For an interval it keeps `start_at`, and sets one when it creates the schedule.

`featherweight.testing.check_schedule_store(make_store, samples, *, pause, break_schedule)` is the conformance kit. **You give it examples of your own schedules, and what a
sample holds must come back**, so the kit puts no limit on how your table looks.

- **`samples`** are at least four `DueSchedule`s with different ids, as your application would have them: its jobs, inputs, identity type, timing and limits. The kit makes no job, input or
  identity of its own. It sets only `next_due` (whole seconds: a store may keep times to the second) and `last_job_id`, which `due` and `advance` are about. A table with no `max_late`
  column, one that only knows cron, or one with integer ids has samples that fit it. Give samples that differ in everything that your application lets differ (two users, an interval in hours and
  one in days, a limit and none): **the kit checks only what the samples show.**
- **`make_store(schedules)`** is your function (it may be async): it returns a fresh, **open** store that holds exactly these `DueSchedule`s, none of them paused. The kit closes it.
- **`pause(store, schedule_id)`** pauses one stored schedule, and **`break_schedule(store, schedule_id)`** spoils one stored row (a job name that nothing knows, say). Both are keyword
  arguments with no default, and either may be `None` for a store that cannot do it, so that skipping a check is deliberate.

It checks: the order and the limit of `due`, and that `next_due` equal to now is due; every field of every sample comes back, the identity included; `advance` is conditional and
atomic when calls are made together, `None` leaves `last_job_id`, it is `False` for an id that the store does not have, and it moves only the schedule with that id when two have one
`next_due`; a paused schedule is not due and takes no place in `limit`; and two broken rows at the front hide no other. It does not check what happens between processes.

## Other schedulers

featherweight meets every scheduler at [`trigger`](submitted-jobs.md#triggers). Another system fits in one of two ways:

| Setup | Schedules are kept in | The clock is | Your code calls |
|---|---|---|---|
| Our scheduler | a `ScheduleStore`, ours or yours | `Scheduler.run()` | |
| **Their clock** | a `ScheduleStore`, ours or yours | cron, a Kubernetes CronJob, a scheduling service, once a minute | `scheduler.tick()` |
| **Their schedules** | their service (EventBridge Scheduler, Google Cloud Scheduler, Temporal, ...) | theirs | `client.trigger(...)` |

**Their clock** changes nothing else: everything on this page holds. Calls that overlap or repeat make no second job for a due time.
Whatever takes the call (a script, or an endpoint that you protect) is yours.

**Their schedules** leave `Scheduler` and `ScheduleStore` out. What receives a firing calls `trigger`, and treats `JobAlreadyExists` as
done, because these services deliver at least once:

```python
# Google Cloud Scheduler, for a unix-cron job
due = datetime.fromisoformat(request.headers["X-CloudScheduler-ScheduleTime"])
try:
    await client.trigger(
        TriageMail,
        Mailbox(),
        identity=user,
        trigger=Trigger(source=f"gcp:{user.user_id}", id="morning-triage", scheduled_for=due),
    )
except JobAlreadyExists:
    pass
```

- **`scheduled_for` is the time the run was meant for,** never "now": a retry would make a second job. EventBridge Scheduler puts it where
  `<aws.scheduler.scheduled-time>` stands in the target's input. Plain cron gives a script no due time, and a Kubernetes CronJob (1.32 and
  later) writes it on the Job that it makes, which the process would have to read from the cluster. Work it out from the schedule, or use
  `tick()`.
- **Their rules apply, not ours:** overlapping runs, lateness, missed runs and clock changes. For example, EventBridge Scheduler skips a
  time that does not exist in spring, where we run it when the clock jumps.
- **A `ScheduleStore` does not wrap such a service.** It answers "what is due now?", and they push.

## What is kept

**Our two stores keep the input and the identity of a schedule,** because a run weeks later needs them. This is a second exception to
[the rule](persistence.md#the-rule) that featherweight keeps no content, and it is placed as the [result store](persistence.md#the-result-store)
is: in a store of its own, that the application chooses, and can replace.

- They are stored as JSON, as given, and nothing of featherweight reads them but to rebuild them. Fields marked `exclude=True` are not
  stored, as they are not sent in a queue message.
- Keep the identity small (an id, not details of a person), never put a secret in either, and secure the store as you secure the queue.
- Deleting a user's schedules when the user goes is the application's.
- **An identity is as old as the schedule.** featherweight does not know whether its user may still do what it could. The tools check, as
  [they do today](identity.md). A store of your own can read it fresh for every run.
- The run log holds the trigger (`schedule`, the schedule's id, the time), so an id holds no personal data.

## Logging

Metadata only: `schedule_triggered schedule_id= name= job_id=`, `schedule_skipped schedule_id= job_id=` (the last job has not ended),
`schedule_late schedule_id= scheduled_for=`, `schedule_broken schedule_id= error_type=`, `schedule_paused schedule_id= error_type=` (a row with no next time), `schedule_zone_unavailable schedule_id= error_type=` (stays due),
`schedule_unreadable schedule_id= error_type=` (`list` left it out), `schedule_not_queued schedule_id= error_type=` (tried again later),
`schedule_already_triggered schedule_id= job_id=` (this run was made before: a retry after a crash, or two stores with one id), `schedule_store_migrated version= name=`
and `scheduler_tick_failed error_type=`.

## Known limits

- **A schedule that is more frequent than the ticks** runs once for each tick at most.
- **A stuck job holds its schedule** while `skip_if_running` is set. The skips are in the log, and
  [stuck jobs](submitted-jobs.md#stuck-jobs) are listed and failed as usual. A job whose message was lost, but which was queued, is not listed as stuck and holds its schedule
  for ever: `client.fail(job_id)` is the way out.
- **Skipping is best effort.** A crash between queueing and saving `last_job_id`, or an edit in that moment, loses it, and a later run can then start beside a running job. A job
  that must never overlap needs a lock of its own, or another scheduler. With a scheduling service of the application's own ([another clock](../recipes/another-clock-for-your-schedules.md)),
  skipping is the application's code.
- **`pause` and `delete` do not stop a run** whose batch is being worked through: the batch was read before.
- **A `max_late` shorter than the time between ticks** drops healthy runs: a run that was due just after a tick is later than `max_late` at the next one. Keep it above the time between ticks.
- **A run whose message could not be sent** is tried again only while it is the latest. If the next time comes first, its job stays `INIT`,
  never queued, and is found as a stuck job.
- **Several schedulers at the moment a new time comes due,** after one was missed, can each trigger a different run: the missed one and the
  new one. `skip_if_running` is checked, not locked.
- **A schedule that always fails** because the queue refuses its message (anything but `TypeError` or `ValueError`) stays due, so it stays at the front of every batch.
  With 100 of them the schedules behind get no turn until they are fixed.
- **A schedule that is not due is not looked at,** so a job renamed in code is found out when its schedule next comes due.

## Decisions

- **Our own small scheduler, over `trigger`.** The existing ones fit badly (looked at 2026-12-05): APScheduler 3 does not let processes
  share a job store, so a web process cannot add schedules; Procrastinate's periodic tasks are declared in code; DBOS brings its own runtime
  and workflows.
- **An interface only for what featherweight calls.** The store has no create, pause or delete, so it does not decide how an application
  manages schedules. There is no interface over scheduling services: they call `trigger` themselves.
- **One record, in a store that can be the application's.** Two records (ours for the time, the application's for the user) can drift apart.
- **No owner and no user in featherweight.** The application's store knows them.
- **The store returns the class,** so the scheduler needs no list of jobs.
- **Skip while running, by default:** these jobs call paid models, and a worker that is slow or down would otherwise pile them up.
- **At most one catch-up run,** for the same reason.
- **A time zone is required:** "8 o'clock" means nothing without one.
- **The unit of an interval decides** what a clock change does: someone who says days means a time of day, and someone who says hours means a duration.

## Not supported

- **One-off runs** at a time.
- **Intervals in weeks or months, in seconds, or of mixed units.** Cron says weeks and months.
- **Running every missed time.** A job that needs each period can work out what it missed.
- **Resumable scheduled jobs.**
- **A job reading the time it was meant for** from its context. The job row has `scheduled_for`.
- **A tool that creates schedules.** An agent proposes, and the application's code saves ([approvals](approvals.md)).
- **Stores for scheduling services,** and a UI.

## Tests

No live model call, and no waiting for the clock: the tests give the scheduler the time. Each rule above has one, among them: two
schedulers on one store make one job; a death between `trigger` and `advance`; a queue that fails and recovers; skip, `max_late` and a
single catch-up run; both clock changes, with the repeated hour asked from inside, for cron and for an interval in days; an interval in hours across them; a late run that moves no later one; saving again without `start_at`; a broken row beside good ones; both stores pass the
kit, the Postgres one on a real server, and so do a table of one's own with integer ids and fixed limits, and the recipe's; the kit finds a store that ignores pause, moves by time and
not by id, drops or swaps an identity, changes an interval's unit, or leaves broken rows at the front; a cancelled write on the sqlite store at every step; three tries and then a skip; several schedulers over more than
one batch; a row that cannot be read; a time zone that cannot be loaded; lookups at most 8 at once, kept for 60 seconds by name and identity, and a timeout remembered, and an answer that comes after the timeout not used; several processes starting on a fresh schema (connections held at a barrier, so that they start together), and a second sqlite store that looks again under the write lock; the Postgres lock and `FOR UPDATE` of a change, and the order of three changes of one schedule; `FTW_PG_POOL_SIZE` in the pool; a change of only `start_at` moving `next_due`; `run` clearing the stop request when it ends.
