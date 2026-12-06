<!-- Copied from docs/submitted-jobs.md by scripts/build_skill.py. Edit the original, not this file. -->

# Submitted jobs

[![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)

A client submits a named, typed job. A separate worker takes it from a queue and runs it. The result goes to your result
store. featherweight keeps the status and the events of the job, never its input or its result.

**Which call:** you are asking for a job, use [`submit`](#submitting-and-following). Something happened and it must make only one job, use [`trigger`](#one-job-for-one-event-trigger).

Spec: [Submitted jobs](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md). Example: `examples/jobs` (`make example-jobs`).

- [The model](#the-model)
- [Defining a job](#defining-a-job)
- [Submitting and following](#submitting-and-following)
- [One job for one event: `trigger`](#one-job-for-one-event-trigger)
- [Who the job is for: the identity](#who-the-job-is-for-the-identity)
- [Cancelling](#cancelling)
- [Events and SSE](#events-and-sse)
- [Running a worker](#running-a-worker)
- [Several workers](#several-workers)
- [Stuck jobs](#stuck-jobs)
- [Your own queue](#your-own-queue)
- [What is not here](#what-is-not-here)

## The model

```text
JobClient --submit--> database (job row, "queued" event) + JobQueue --> JobWorker --> your ResultStore
    ^                                                                       |
    +---------------------- status, events, result -------------------------+
```

The client and the worker never talk to each other. The queue and the database are their only connection, so they can be two
processes, or two machines. A job is the same thing as in [Jobs](jobs.md): a row with a status. Submitting only adds
`queued` to it; the worker is what runs it.

## Defining a job

The example of this page, declared with the decorator ([jobs](jobs.md#declaring-a-job) says more):

```python
from featherweight import job, JobContext
from pydantic import BaseModel


class Text(BaseModel):
    text: str


class Shouted(BaseModel):
    shouted: str


@job
async def shout(ctx: JobContext, input: Text) -> Shouted:
    return Shouted(shouted=input.text.upper())
```

How to declare a job (`@job`, a `Job` class, the version, the timeout, `ctx.run`) is in [jobs](jobs.md#declaring-a-job). An agent is a job too: pass an agent class to `submit` and the worker runs it.

## Submitting and following

```python
client = JobClient(metadata_store, queue)  # results="default" uses the default result store
job_id = await client.submit(shout, Text(text="hello"))

await client.status(job_id)  # the JobRow
async for event in client.events(job_id):  # queued, running, succeeded
    ...
print(await client.result(shout, job_id))  # Shouted(shouted='HELLO'), read from your result store
```

The same job runs in your process with `run_job(runner, shout, Text(text="hello"))`: it writes the same row, events and result, and
returns the outcome. `result` is `None` until the job succeeded. `wait(job_id, timeout)` polls the database until the job is final: fine in
a script or a test, but a web handler should return the job id and let the caller follow `events`.

`submit` makes a new job each time you call it. If the queue refuses the message, the job is `FAILED` and `submit` raises. The id is always generated: `submit` takes no `job_id`.

**A job can run again by itself:** after an error of the database while it runs, after a worker shuts down, or after a worker dies ([running a worker](#running-a-worker),
[several workers](#several-workers)). So a job must be safe to run twice. If its steps are expensive, submit it with `resumable=True`, so that the next execution reuses the
steps that finished. It is off unless you ask, and it needs this of your pipeline:

- **A result store on the worker's runner,** to keep the output of each step: the default with `SqliteMetadataStore`, and `AgentRunner(metadata_store, results=...)` with any other database.
  The outputs are content, kept there under your own rules.
- **Deterministic code between agents** (no clock, no `random`, no unordered iteration), or the next steps get other inputs and run again.
- **Nothing that a later step needs is kept only in memory:** a reused step does not run.
- **Only the agents that the job runs itself are reused** (`ctx.run`, `ctx.run_many`). Your own code runs again, and so does a step that stopped halfway, with its tools.

Read [resuming a job](jobs.md#resuming-a-job) before you turn it on.

## One job for one event: `trigger`

An email arrives, a webhook is called, a schedule comes due. The same thing can be reported twice, and a call can stop halfway. `client.trigger` takes a `Trigger`, which says
what caused the job, and makes **at most one job** for it. featherweight receives no events: your handler calls it, and for what comes due, [the scheduler](scheduler.md) or yours.

```python
from featherweight import JobAlreadyExists, Trigger

# an email: the mailbox is in `source`, the id of the message in `id`
try:
    job_id = await client.trigger(
        shout, Text(text=email.subject), trigger=Trigger(source=f"gmail:{mailbox_id}", id=email.id)
    )
except JobAlreadyExists as exists:
    job_id = exists.job_id  # nothing was sent: answer your webhook as handled

# a schedule: `scheduled_for` is the time the run was meant for, not the time now
job_id = await client.trigger(
    shout, Text(text="weekly"), trigger=Trigger(source=f"schedule:{user_id}", id="weekly-report", scheduled_for=due)
)
```

[One job for one event](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/one-job-for-one-event.md) is the same as a program that runs. For jobs that run on a schedule, [`featherweight.scheduler`](scheduler.md) calls `trigger` for you.

`trigger(job, input, *, trigger, identity=None, resumable=False, resume_from=None)` returns the job id.

**What makes it one job:** the job's name, `source`, `id` and `scheduled_for`. The input and the identity are not part of it.

- **`source` must tell users apart.** With a plain `"gmail"`, two users whose messages have the same id share one job, and the second gets none. Put a user or connection id in it.
- `source` and `id` may not be empty, and are at most 512 bytes (UTF-8) each: shorten or hash a longer one.
- `scheduled_for` needs a time zone, and must be the same every time the same run is tried. Without it, two triggers with the same `source` and `id` are the same.
- It is remembered as long as the job row. Delete the row, and the trigger is forgotten.

**Call it again whenever a call did not return** (it raised, or your process died), with the same trigger. What happens depends on the job that the trigger has:

| The job of this trigger | `trigger` |
|---|---|
| none | creates it, queues it, sets `queued_at` |
| `queued_at` empty, not `CANCELLED` | queues **this** job (same id), with the latest input, identity, job definition, `resumable` and `resume_from` |
| `CANCELLED`, or `queued_at` set (any status) | raises `JobAlreadyExists`, which has the `job_id`; nothing is sent |

- **A failed send leaves the job `INIT` with no `queued_at`,** where `submit` would make it `FAILED`. It stays so until you call again: nothing sends it for you. [Stuck jobs](#stuck-jobs) finds it.
- **A failed job is not run again by calling `trigger`.** Resume it with `submit(job, input, resume_from=old_job_id)` (it must have been `resumable`), or submit it again.
- **Observers hear `submitted` before each send,** so they can hear one job id more than once.
- **Upgrade every worker before you call `trigger`:** an older one does not check which message it received ([migrating](migration.md#after-02)).

**Keep a job's definition compatible while it is queued.** A queued job is run by whichever version of your code the worker has. Do not change its name, change its input or identity
model so that a queued message no longer fits, or (with `jobs_lookup`) lose the definition that has the recorded hash, while jobs are queued.

### Known limits

These need something to go wrong at a bad moment. The [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#a-second-message) has the details.

- **A trigger job can have two messages** (a call that died between the send and `queued_at`, or two calls at the same moment). A worker runs only a message whose input is the job's. It still runs
  once, apart from the cases of [a job that runs again](#submitting-and-following).
- **If your own queue dead-letters one of two messages of a job,** `client.fail` can mark the job `FAILED` although the other message is still queued, and
  that one is then skipped. It happens to an old or duplicate message that no worker received, and to a duplicate of a running job that is then put back
  to `INIT`. `SqliteQueue` does not have this limit: it waits for the other message.
- **An old identity can win:** if the first message was sent and the retry changed only the identity, either message may run, usually the first. A tool that does something sensitive checks again.
- **An old message with the same input can fail a retried job,** when it can no longer be run (its identity no longer fits, `jobs_lookup` fails).
- **A retry during a deployment** that changed the job's definition can fail the job with `JobLookupError`, or run the old class.
- **A `job_lost` warning can be false.** If the heartbeat renews the lease just after the worker wrote the final status, the renewal changes no row, and the worker logs `job_lost` (and its observers hear `JobLost`) for a job that ended well. Look at the job's status before you act on one.
- **A `worker.cancel` or a cancel request whose `CANCELLED` write fails** (the run log is down for all four tries) gives the job back like any run-log error, and it runs again from the start.

In each case where the job ends `FAILED`, `trigger` raises `JobAlreadyExists`: use its `job_id` to resume it, or submit again.

## Who the job is for: the identity

A tool on a worker can act for the user who started the job, as a tool in your process can ([who is asking](agents.md#who-is-asking-the-identity-of-a-run)).
`submit` takes `identity=`, the message carries it as JSON together with its kind (the name of its class), and the worker rebuilds it as the model that the kind names, from its own `identity_type`:

```python
runner = AgentRunner(metadata_store, identity_type=Teacher)
worker = JobWorker(metadata_store, queue, runner, jobs=[shout], identity_type=Teacher)
client = JobClient(
    metadata_store, queue, identity_type=Teacher
)  # optional: it only checks the identity before a job is made

job_id = await client.submit(shout, Text(text="hello"), identity=Teacher(user_id="u1", tenant="uni"))
```

- **The worker's type is the authority.** A message without an identity, when the worker's type does not allow `None`, fails its job (`InvalidJobIdentity`),
  and so does an identity that does not fit the type, one whose kind the type does not have (a `Student`'s message for a worker that declares only `Teacher`), or one when the worker declares no type.
  The job is not run, and it is not retried. The error names the fields, never the values.
- **A worker can serve several kinds of people:** declare a union (`identity_type=Teacher | Student`) and the worker rebuilds each message as the model it was sent as, even when the models have the same fields.
  The kind is the name of the class, so a rename of an identity class while a job is queued fails that job, as a renamed job does. Two models of one union cannot have the same name.
- **The runner must accept the worker's type.** `JobWorker` raises `TypeError` when it is built if the runner's `identity_type` does not accept every type the worker rebuilds (and `None`, if the worker allows no identity): otherwise every job that runs an agent would fail. A worker may be stricter than its runner.
- **Fields marked `exclude=True` are not sent,** so a value that exists only in your process stays there. The worker's copy has their default, so such a field needs one (a model without one is refused when it is declared), and a tool that wants the value on a worker asks for it by user id.
- **A job that an agent starts in the background on a worker** (a runner with `background=JobClient`) is submitted with the identity of its parent.
- **It is data in the queue message,** until the message is acknowledged: the queue is trusted, so keep the identity small and keep secrets out of it, and secure the queue the way you secure the
  input. A tool on a worker gets a credential from the identity with its own code; featherweight has no provider for it. The [identity spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/identity.md) has the rules and what is yours.

## Cancelling

```python
await client.cancel(job_id)  # False if the job is already final, or does not exist
```

A queued job becomes `CANCELLED` at once, and the worker skips its message. A running job is asked to stop: the worker sees
the request within about a second (at once when the worker is in the same process), and the job ends `CANCELLED`. The client and the worker race for
a queued job, and exactly one of them wins: a job is never both cancelled and run. A running job is cancelled once: if its own code swallows the cancellation, it is not cancelled again.

## Events and SSE

`client.events(job_id, after=n)` is the stream of the job's events that [jobs](jobs.md#following-a-job-events-and-sse) describes (`job_events`): the stored ones after `n`, then each new one, ending at the final one. A worker writes the same events as `run_job` does. To send them to a browser, `sse.encode(client.events(job_id, after=after))` with `sse.HEADERS`, as in that section; `examples/jobs/api.py` is this behind FastAPI.

## Running a worker

```python
worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[shout], concurrency=10)
await worker.run()  # until stop() or cancellation
await worker.stop(grace=30)
```

- It runs only the jobs you list (and the ones your `jobs_lookup` finds, [below](#jobs-that-are-not-declared-in-code)); a message for another name fails that job.
- **A worker that cannot run a job writes nothing over what happened to it meanwhile.** It fails the job only while it is still `INIT` (after a takeover, only while this worker owns it). If the job was
  cancelled while the worker looked it up (`cancel` returned `True`), or another worker finished it or is running it, the job keeps its status, and the message is acknowledged only if the job is over.
- It never retries a failed job. If the job was `resumable`, you resume it with a new job ([Persistence](persistence.md)).
- **An error of its own plumbing is not a failed job.** If the run log (`MetadataStore`) fails while the worker handles a message or while the job runs, the job goes back to `INIT`, its message is `nack`ed, and it
  runs again after the queue's pause. If it cannot even be put back, the message is left alone and the job is taken over once its lease ends. An error from your job's own code, or from your result store, fails the job.
  featherweight knows its own database calls: a call that your code makes to a database is your code's error. If your job catches a run log error that comes out of `ctx.run`, it has handled it, so let it through
  unless you mean that. `run_job` has no queue, so there the job is `FAILED`. **One exception:** a streamed run inside a job (`ctx.stream`) does not raise for an error of the run log, so the job is not given back for it.
- **The final status is retried first.** The write of `SUCCESS`, `FAILED` or `CANCELLED` is tried 4 times, 2 seconds apart, and the job is given back only if
  all fail. A job that is writing its `SUCCESS` or `FAILED` is no longer cancelled.
- **A queue that fails does not stop the worker.** An error of `receive`, `ack` or `nack` is logged (`worker_receive_failed`, `worker_ack_failed`, `worker_nack_failed`) and the worker goes on: after a failed
  `receive` it waits `FTW_WORKER_RECEIVE_TIMEOUT` and asks again. `worker.run()` does not raise for them, so watch the logs.
- The result is written to your result store, keyed by the job id, the job hash and the input hash. If it cannot be written, the job fails.
- While it runs jobs, the worker holds a **lease** on each (`FTW_JOB_LEASE`, 60 seconds) and renews it, and the queue's lease of the message, every third of
  it (`FTW_HEARTBEAT`). A worker that finds a job taken from it stops that job at once and writes nothing more to it. A job must be safe to run twice.
- On `stop`, the worker takes no new messages, waits up to `grace` seconds, then cancels what is left, `nack`s those messages and
  sets those jobs back to `INIT`, so they run again after the queue's pause (`SqliteQueue`: `FTW_QUEUE_NACK_DELAY`, 30 seconds). A job that is writing its final status
  is waited for instead, which can take a few seconds past `grace` when the database is failing.

### Jobs that are not declared in code

A worker is given its jobs when it starts. If your users define their own agents (kept in your database, built into classes when they are needed), a worker
cannot have been given them. `jobs_lookup` is a **fallback** for those: `jobs` is tried first, and the lookup is called only for a name `jobs` does not have.

```python
async def jobs_lookup(name: str, job_hash: str | None, identity: Teacher):  # the worker declares `Teacher`: never None
    definition = await my_agents.get(identity.tenant, name)  # your storage; the identity can scope the search
    return build_agent(definition) if definition else None  # an agent class or a Job class; None: unknown


worker = JobWorker(
    metadata_store,
    queue,
    AgentRunner(metadata_store, identity_type=Teacher),
    jobs=[],
    jobs_lookup=jobs_lookup,
    identity_type=Teacher,
)
```

- It gets the name from the message, the `job_hash` recorded when the job was submitted, and the identity the worker rebuilt (an application that does not need it ignores it).
- The worker **checks what it returns** before anything runs: the name must be the one asked for, and `job_hash()` must be the recorded hash. If the user edited
  their agent while the job waited, the job fails (`JobLookupError`) instead of running the new definition. A lookup that keeps old versions of a definition can use `job_hash` to load the exact one.
  `None` is `UnknownJob`; a lookup that raises, or returns something that is not a job, fails the job with `JobLookupError`. The worker never retries a job, so a lookup that can fail for a
  transient reason retries inside itself.
- The worker caches nothing. The hash is made from the content, so you may cache what you built by `(name, job_hash)`.
- **The lookup has a timeout:** `FTW_JOBS_LOOKUP_TIMEOUT` seconds (15 by default). It runs inline in the worker's receive loop, so one that hangs would stop the worker taking messages; past the limit it is cancelled
  (so it must be safe to cancel) and the job is `FAILED` with `JobLookupError`. There is no way to switch it off: set a large value.
- **Names are yours.** A job's name is a string you choose, unique in what your lookup searches (with the identity, unique within a tenant is enough) and stable: a rename breaks the jobs queued
  under the old name. It must match `[A-Za-z][A-Za-z0-9_.-]*`, and the worker fails a job whose name does not (`UnknownJob`) without asking your lookup.
- On the client side nothing changes: `submit` takes the class that you built from the same definition.

The [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#jobs-that-are-not-declared-in-code) has the rules. It is not a registry: where definitions live, who may define one and which tools a user may pick are your application's.

## Several workers

Run as many workers as you like on one queue: a message goes to one of them, and one wins the job. (`SqliteQueue` is for one machine; for
several, share one database (`PostgresMetadataStore` ships in the package) and use a queue of your own: [your own queue](#your-own-queue).)

- **A worker that dies.** While a worker runs a job it renews two leases about every 20 seconds (a third of `lease`, 60 seconds by default): the
  job's, in the database, and its message's, in the queue. If the worker dies, the leases run out. The message comes back to another worker,
  which sees that the job's lease expired and **takes it over** (and does not run it if a cancel was requested: it is `CANCELLED`). The attempts that the dead worker never finished are closed as `CANCELLED`. It is the same job, with `executions` one higher and a `lost` event in its
  events (queued, running, lost, running, succeeded). A message that arrives while the job is running and its lease is still alive is left alone, and so is the job: it is not acknowledged, so it comes back
  after the queue's lease, until the job has ended (then it is acknowledged) or its lease has expired (then the job is taken over). A dead worker's message can
  come back a moment before the job's lease ends, and the job is then taken over the next time.
- **What the new worker reuses.** If the job is `resumable`, the steps that finished before the worker died are reused, as in a
  [resume](jobs.md#resuming-a-job); otherwise the job runs again from the start. A resume is you running a job that *ended* again, as a new
  job; a takeover is the system running a job that *did not end* again, as the same job.
- **A worker that only stalled.** If a worker was paused (not dead) and wakes up after a takeover, its writes are refused, because every write of a running
  job checks that the worker still owns it. It stops the job at once and writes nothing more. Only featherweight's writes are checked: **a job must be safe
  to run twice**, because what its own code already did (a mail sent, an API called) is not undone.
- **A job that hangs.** The heartbeat only shows that a worker is alive. Each job has a `timeout` (`@job(timeout=...)`, 600 seconds by default, `None` for no limit):
  when it passes, the job is cancelled and fails with error type `JobTimeout`. It is not retried; you resume it.
- **A message that is given back.** A worker that shuts down, or meets an error it did not expect (in the run log, say), puts its job back to `INIT`, closes the attempts it left unfinished, and `nack`s the message: the queue
  delivers it again after a pause, never at once. `SqliteQueue` waits `FTW_QUEUE_NACK_DELAY` (30 seconds).
- **How often a message may come back** is your queue's policy. `SqliteQueue` counts every delivery, however the message came back (a shutdown's `nack`
  included): after `FTW_QUEUE_MAX_DELIVERIES` (3) it marks the message `dead` and fails its job (`DeadLettered`), so a job that three shutdowns interrupt
  is failed. A job whose lease is still alive then is failed once the lease ends, and a job that has another message on the queue is not failed while that one is there. If your own queue dead-letters a message, call `client.fail(job_id)`
  from its dead-letter handler to end the job (it closes the attempts that were left too); it returns `False` while the job's lease is alive, so call it again after `FTW_JOB_LEASE`.
  It cannot see your queue: do not call it while another message for that job is still queued.

`examples/jobs/takeover.py` does it: it kills a worker with SIGKILL in the middle of a job, and another one takes the job over (`make example-takeover`).

A takeover needs the message to come back. If it never does, the job stays `RUNNING`: [stuck jobs](#stuck-jobs).

## Stuck jobs

**This is for jobs on a queue, with a client and workers.** A job that runs in your own process (`run_job`, a background job that runs here) needs no client, and one that is left
`RUNNING` is not looked for.

A job can be left unfinished with no worker working on it: its worker died and its message has not come back (or never will), or it was never put on the queue. The client **finds** such jobs and **fails**
the ones you pick. Nothing does it by itself: call it on a schedule of your own.

```python
from datetime import timedelta

stuck = await client.list_stuck(older_than=timedelta(minutes=10))  # the oldest first, at most limit=100
failed = await client.fail_stuck([found for found in stuck if not found.can_trigger_again])  # the ids that were failed
```

| `reason` | The job | `older_than` is counted from |
|---|---|---|
| `WORKER_LOST` | `RUNNING`, with a lease that has expired | when the lease ended |
| `NOT_CONFIRMED_QUEUED` | `INIT`, with no `queued_at`, never started | when it was created |

- **`older_than` is required** and more than zero: only age tells a job that is being sent right now from one that never was. Choose it well above the time that a send can take. For `WORKER_LOST`, choose it also well above the time that the queue takes to deliver an unacknowledged message again (the visibility timeout or ack deadline): a job whose worker was lost is not stuck while its message can still come back, and failing it before then ends a job that another worker was about to take over.
- **A job that waits on the queue is not stuck,** however long it waits.

Each `StuckJob` says which job it is (`job_id`, `name`, `trigger`, `reason`) and what you can do with it:

| | It means | What to do |
|---|---|---|
| `can_trigger_again` | A [`trigger`](#one-job-for-one-event-trigger) job that was never confirmed to be queued | Get the input again and call `client.trigger` with `found.trigger`: it queues **this** job. Do not fail it, unless you give the event up: a failed job ends its trigger |
| `can_resume` | A `WORKER_LOST` job that was `resumable` | `fail_stuck` it, then `submit(job, input, resume_from=found.job_id)`: a new job that reuses its finished steps |
| neither | | `fail_stuck` it, and `submit` it again if it should still run |

featherweight keeps no input of a job (a schedule store keeps the input of its own schedules, and its scheduler sends them), so sending one again needs the input from you, and a resume needs the kept results in your result store too. The flags are as of the listing.

**`fail_stuck` takes the jobs that `list_stuck` returned,** and checks each one, in the same step that writes `FAILED`, to be still stuck for that reason. One that moved on since (it was queued, taken over,
put back or finished) is left alone: its id is not in what comes back, and there is no error. A failed job has the error type `Stuck`, a `failed` event and `queued_at` set, and its unfinished attempts are
`CANCELLED`. A message of it that arrives later is acknowledged and not run, and a worker that was only stalled has its writes refused. A job that is listed and left alone is listed again, so more than
`limit` of them hide newer ones.

The whole sweep, running: [finding and failing stuck jobs](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/finding-and-failing-stuck-jobs.md).

### Known limits of finding stuck jobs

- **`NOT_CONFIRMED_QUEUED` does not mean that no message exists.** If `submit` sent and then could not write `queued_at`, or a job was queued by 0.2, a job that is waiting on the queue is listed, and failing it drops its message.
- **A job that you created in the database and never submitted or started is listed too** (`metadata_store.create_job`, or a process that died before `run_job` started it): nothing sets it apart.
- **A send that is slower than your limit** counts as stuck.
- **Do not call `trigger` for a job while you fail it:** the fail can win while the message is on its way, and the message is then dropped. A scheduler calls `trigger` by itself, so fail a scheduled job only once a newer run has replaced it.
- **A queued job whose message was lost is not found.** End it with `client.fail` if you know of it.

The [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#stuck-jobs) has the rules and why.

## Your own queue

`SqliteQueue` is the only queue that featherweight ships, for local work. For production, subclass `JobQueue`
(`enqueue`, `receive`, `ack`, `nack`, `extend`) over the queue you run, and check it with the kit. The kit gives your factory the lease in seconds
(a short one, to see a message come back):

```python
await testing.check_queue(lambda lease: MyQueue(visibility_timeout=lease))
```

**The lease.** A received message is yours for a limited time. If you do not `ack` it, `nack` it or `extend` it before the lease ends, it is
delivered again to another receiver, and its `Delivery.delivery_count` is higher. `extend` renews the lease; a delivery that has been replaced
(a stale one) must change nothing. You do not have to build it: a broker has it. On SQS the lease is the visibility timeout
(`extend` is `ChangeMessageVisibility`, and the delivery count is `ApproximateReceiveCount`); on a Redis stream it is the pending list
(`XAUTOCLAIM` takes a message over, `extend` is a `XCLAIM` of your own entry to reset its idle time, and the delivery counter is in `XPENDING`).
How many times a message may be delivered is your broker's policy, with its own dead-letter queue. The kit asks that a message can be delivered at
least three times. `SqliteQueue(metadata_store)` is the one we ship (`FTW_QUEUE_LEASE`, `FTW_QUEUE_NACK_DELAY`, `FTW_QUEUE_MAX_DELIVERIES`): after that many
deliveries it marks the message `dead`.

**`nack`** says that a message was not handled. Your queue delivers it again after a pause, never at once, with a higher `delivery_count`; how long the
pause is, is set in your queue. `ack` is the only way a receiver removes a message. The kit waits for a `nack`ed message up to the lease it asked your
factory for (30 seconds), so the queue under test pauses no longer than that. [How providers map](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#nack-gives-the-message-back).

A message also carries a `trace_context` (a small mapping of strings, empty unless the client has an observer that gives one) and an `identity` (a JSON mapping, or `None`) and its `identity_kind` (a string, or `None`: [who the job is for](#who-the-job-is-for-the-identity)): carry them
unchanged, and the kit checks that you do. A queue that drops the identity or its kind fails the kit.

A limit and a dead-letter queue are yours to configure on your queue. Have a limit: without one, a message that always fails comes back for ever.
What your dead-letter handler does: [dead letters of your own queue](https://github.com/aadhithya/featherweight/blob/main/docs/recipes/dead-letters-of-your-own-queue.md).

## What is not here

- A worker registry and priorities. (Jobs on a schedule: [scheduled jobs](scheduler.md).)
- A loop that fails stuck jobs by itself (you call [`list_stuck` and `fail_stuck`](#stuck-jobs)), and finding a queued job whose message was lost.
- An event channel such as pub/sub: events are read from the database for now.
