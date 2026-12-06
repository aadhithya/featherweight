# Submitted jobs

Status: implemented, including [several workers](#several-workers) ([epic #103](https://github.com/aadhithya/featherweight/issues/103)): the queue's lease (#104), the job lease, the heartbeat and the owner check (#105), takeover (#106), the job timeout (#107), and the guide, the example and the skill reference (#108). #72 (the `Job` class, `JobContext`, the job columns and `CANCELLED`), #73 (the queue), #74 (job events and SSE), #75 (the client), #76 (the worker, with the compare-and-set steps for taking and cancelling a job), #77 (the `@job` decorator) and #78 (the guide, the example and the skill reference) are done. It is tracked in [epic #71](https://github.com/aadhithya/featherweight/issues/71), and each part has
its own issue (listed [at the end](#the-work)). When a part is built, this page says so, and the guide `docs/submitted-jobs.md`
shows how to use it. The [`jobs_lookup` fallback](#jobs-that-are-not-declared-in-code) is implemented too ([#199](https://github.com/aadhithya/featherweight/issues/199), in epic [#190](https://github.com/aadhithya/featherweight/issues/190)).

It builds on [the persistence spec](persistence.md) (the `MetadataStore`, the result store, the rule that featherweight keeps no
data). It changes [jobs](jobs.md) (the job columns, the `CANCELLED` status, the job events),
[the runner](runner.md) (a job context runs agents in the job) and [agents](agents.md) (jobs).

- [Goal](#goal)
- [The principle](#the-principle)
- [The job](#the-job)
- [The queue](#the-queue)
- [The client](#the-client)
- [The worker](#the-worker)
- [Jobs that are not declared in code](#jobs-that-are-not-declared-in-code)
- [Several workers](#several-workers)
- [Cancelling](#cancelling)
- [Triggers](#triggers) (built; the guide and the migration guide for them are [#289](https://github.com/aadhithya/featherweight/issues/289))
- [Stuck jobs](#stuck-jobs)
- [Job events](#job-events)
- [Decisions](#decisions)
- [Later](#later)
- [Not supported](#not-supported)
- [Tests](#tests)
- [The work](#the-work)

## Goal

A job is a declared class that runs in your process (`run_job`) or on a worker, by the same code. It should be something a client can
**submit**, from anywhere, that a **separate worker** picks up and runs, with the client able to follow it, cancel it, and read
its result. The client and the worker are independent: **the queue and the metadata store are their only connection**, so they can live
in different processes, or on different machines. It covers the queue, the client and the worker, and **several workers** on one queue
(leases, a dead worker: [several workers](#several-workers)). Background jobs have [their own spec](background-jobs.md).

## The principle

featherweight passes what the user gives to the job's agents, and writes the result into the user's result store. It stores **no
inputs and no results** of its own ([the rule](persistence.md#the-rule)):

- **The input** travels in the queue message, as JSON. It can also be a reference (an id, a URL) that the job looks up itself.
- **The result** goes to the user's `ResultStore`, and the client reads it from there. Our tables hold the job's status, its
  timing, hashes and its events, and nothing of the content.

## The job

A job is a **declared class**, like an agent:

```python
class Summarise(Job):
    name = "summarise"
    version = "1"
    input_model = SummariseInput  # Pydantic
    output_model = SummariseOutput  # Pydantic

    async def run(self, ctx: JobContext, input: SummariseInput) -> SummariseOutput:
        result = await ctx.run(Summariser, SummaryInput(url=input.url))  # an agent of this job
        ...
```

- `Job` is an abstract class: one that misses `run` cannot be built, and `name`, `version` and the two models are checked when
  the class is defined.
- **`JobContext`** is what the job runs its agents with: its `run`, `run_many` and `stream` give each run the job's id, so the agents of a job share it (and its
  trace, and its resume). All of it: [what a job's context gives](#what-a-jobs-context-gives).
- **`job_hash`** is the SHA-256 of the name, the version, and the JSON schemas of both models: it says that the job changed.
- **A worker knows its jobs by name:** `JobWorker(..., jobs=[Summarise, ...])`. There is no global registry.
- **A plain agent can be a job:** a non-streaming agent class can be submitted directly. Its name is the job name, its input model
  the input, its output model the output, and `agent_hash` stands in for the job hash. A streaming agent cannot be a job (it
  streams to a person).
- **`timeout`**: how long one execution of the job may run, in seconds. The default is 600 (ten minutes), and `None` means no limit. It is
  checked when the class is defined (a positive number, or `None`), it is not part of `job_hash`, and `@job(timeout=...)` sets it. An agent used
  as a job has the default. See [the timeout](#several-workers).
- **`@job`** is sugar: it builds a `Job` class from an async function, taking the name from the function (or `name=`), the
  version `"1"` (or `version=`), and the models from the annotations of `input` and the return type.
- **`run_job`** runs a `Job` class in your process, with the same code as the worker ([running a job
  class](jobs.md#running-a-job-class)). A job whose task is cancelled is `CANCELLED`.

### What a job's context gives

Decided on 2026-12-05, built in [#322](https://github.com/aadhithya/featherweight/issues/322). Before it the context gave the runner, so it was a breaking change.

| `JobContext` | |
|---|---|
| `job_id`, `identity` | The job's id, and who it is for |
| `run(...)`, `run_many(...)` | A run in this job, with its identity |
| `stream(agent, chat_input)` | A streaming run in this job, with its identity. As any streaming run, it is not reused by a resume |
| `metadata_store` | The runner's `MetadataStore`. A property: it cannot be replaced |
| `results` | The runner's `ResultStore`, or `None`. A property too |
| `cancel(run_id)` | `runner.cancel`, as it is: it stops any streaming run of the runner with that id, of this job or not |
| `background_message(job_id)` | `runner.background_message`, as it is |

- **The runner is not given.** `run` takes no `job_id` any more ([groups](runner.md#groups)), so a run started through the runner from a job would look like part of the job and not be.
- **No forwarder for `aclose`:** it closes the MCP connections that every job on the runner shares. A job's code can no longer call `run_job(ctx.runner, ...)`.
- A context is still built with `JobContext(runner=..., job_id=..., identity=...)`, as a test does.
- **Not taken: a runner bound to the job,** a shallow copy of the runner. It would keep everything without forwarders, but whatever the runner replaces after it is made would differ between the two
  copies without anyone noticing. A forwarder that is missing is noticed at once.

**A context that is kept and used later** would file runs under its old job, with that job's identity, and nothing would say so. So **a job's context starts runs only from code that runs
inside its job.** `run`, `run_many` and `stream` of a context raise `RuntimeError`:

1. **once the execution it was made for is over** (success, failure or cancellation);
2. **when the calling code does not run in that execution of the job:** in another job, or in none, as a request handler that was handed the context while the job is still going. The context variable
   that `execute_job` already sets for the job it runs (`CURRENT_JOB_EXECUTION`, so for `run_job` and the worker alike) says where the calling code runs.

What the job starts is inside it: its tasks (`asyncio.create_task`, `gather`) and `asyncio.to_thread` carry the variable. Code that does not carry it is refused, such as a thread the application starts
itself, or a long-lived task made before the job that calls `ctx.run` on its behalf. Accepted: the other mistake is silent, and can act as the wrong user.

`stream` checks at the call and again when its loop starts. `metadata_store`, `results`, `cancel` and `background_message` are not guarded: they start no run, so nothing is filed under a job. A run that is already
in progress when the job ends carries on. A context that was built by hand, as in a test, was made for no execution: it works, and is refused only inside a running job that is not its own.

## The queue

`JobQueue` is an **abstract class** that connects a client to a worker:

```python
class JobMessage(BaseModel):            # frozen
    job_id: str
    job_name: str
    input: dict[str, Any]               # JSON, or references inside it
    trace_context: dict[str, str] = {}  # the W3C trace context of the submitter, if an observer gave one (see below)
    identity: dict[str, Any] | None = None  # the identity of the run as JSON, if it has one ([identity](identity.md#across-the-queue))
    identity_kind: str | None = None  # which model the identity is: the name of its class; set whenever there is an identity

class Delivery(BaseModel):              # frozen
    message: JobMessage
    token: str                          # opaque: the implementation's own
    delivery_count: int = 1             # how many times this message has been delivered, this one included

class JobQueue(ABC):
    async def enqueue(self, message: JobMessage) -> None
    async def receive(self, timeout: float) -> Delivery | None
    async def ack(self, delivery: Delivery) -> None      # done: remove the message
    async def nack(self, delivery: Delivery) -> None     # not done: deliver it again, later
    async def extend(self, delivery: Delivery) -> None   # still working: renew the lease of a received message
```

`nack` has no flag (built, [#297](https://github.com/aadhithya/featherweight/issues/297): [why](#nack-gives-the-message-back)).

**The contract:** delivery is at-least-once. A message comes back as it was sent, and its input exactly (`check_queue` compares its hash:
[a second message](#a-second-message)). A received message is invisible to other receivers until it is acknowledged or
nacked. **A message that is not acknowledged comes back, until the queue gives up on it.** `nack` says that it was not handled: the queue
delivers it again after a pause, never at once, and how long is set in the queue. `ack` is the only way a receiver removes a message. Messages
come out in the order they went in where the implementation can. `receive` returns `None` after the timeout. Calls can be
concurrent. **A lease** (built: [#104](https://github.com/aadhithya/featherweight/issues/104)): a received message is invisible to other receivers for a limited
time, and not for ever. If it is neither acknowledged, nacked nor `extend`ed before the lease ends, it becomes available again,
with a higher `delivery_count`, so that a worker that died does not hold a message for ever. `extend` renews the lease, and a stale delivery (one whose message was delivered again since) changes nothing. These are
what real brokers already have (SQS's visibility timeout, `ChangeMessageVisibility` and receive count; a Redis stream's pending list), so an implementation
over one is thin. How many redeliveries are allowed is the queue's business. `featherweight.testing.check_queue(make_queue)` runs the contract against any queue; `make_queue(lease)` makes a fresh queue with that lease in seconds, and the kit uses a short one to see a message come back.

**What we ship:**
- **`SqliteQueue(metadata_store)`**: a `job_queue` table in the run log's sqlite file, for local development, and our only product
  implementation. A message is claimed atomically, `ack` deletes the row, `nack` gives it back, to be delivered again after a delay (`FTW_QUEUE_NACK_DELAY`, 30 seconds). With the lease (`FTW_QUEUE_LEASE`, 60 seconds, and `FTW_QUEUE_MAX_DELIVERIES`, 3: [configuration](configuration.md)): `SqliteQueue(metadata_store)`; a message whose lease ends is delivered again (`ready` or `claimed` with an expired lease, in the order it went in), and one that was delivered `FTW_QUEUE_MAX_DELIVERIES` times and whose lease ends again is marked `dead`, kept in the table for inspection, and logged (`queue_message_dead`). Its job is then failed (`DeadLettered`, [#106](https://github.com/aadhithya/featherweight/issues/106)). A delivery's token names its claim (`<seq>:<delivery count>`), so that a stale `ack`, `nack` or `extend` cannot touch a message that was delivered again. **Every delivery counts** against `max_deliveries`, however the message came back (a `nack`, a shutdown's included, or a lease that ended): a `nack` of the last allowed delivery marks it `dead` too. The payload is in the table
  until it is acknowledged, on the same terms as the sqlite result store: sqlite is for local development.
- **`MemoryQueue(lease=60, nack_delay=30)`**, in `featherweight.testing`, for tests: the same lease and `nack` semantics (pass very short ones in a test), and no limit on redeliveries.

There is no Redis, SQS or Postgres queue: how jobs travel in a deployment is the user's decision, and the abstract class and its
kit are how they check theirs. Dead-lettering is the user's broker's business.

The **trace context** ([#93](https://github.com/aadhithya/featherweight/issues/93), built) is how a worker's span joins the trace of
the client that submitted the job ([observers and OpenTelemetry](observability.md#opentelemetry)). It is empty unless the client has an observer
that gives one, and it travels in the message only: it is stored in no table. Every queue carries it, and `check_queue` checks that it does.

The **identity** ([identity](identity.md)) is how a tool on a worker knows who the run is for. It is the identity as JSON and its kind (the name of its class), and it too travels in the message only. Every queue
carries both, and `check_queue` checks that a queue returns them unchanged, so a queue that drops a field fails the kit. `SqliteQueue` keeps them in its `job_queue` table until
the message is acknowledged, on the same terms as the input. The queue is trusted: how to secure it (and a queue that signs its messages) is the deployment's, see [identity](identity.md#across-the-queue).

### `nack` gives the message back

**Why there is no flag.** The one place that dropped a message was the worker's handling of an error it did not expect, such as a database
that failed once. The message was gone, nothing ran the job again, and its row said queued or running for ever. SQS and Pub/Sub have no
way to say "drop this": a message that is not acknowledged is delivered again. A message that can never work (an unknown job, an input that does not
validate) does not need one: the worker fails the job and acknowledges it ([the worker](#the-worker)).

**The pause.** A message that came back at once, while the metadata store is down, would use up its deliveries in seconds.

**What stays with the provider:** how long until the message comes back, how many times it is delivered, and where it goes after that.
They are the provider's settings, and not part of the interface. A queue should have a limit, or a message that always fails comes back
for ever. When it gives up, `client.fail(job_id)` ends the job ([several workers](#several-workers)).

**A queue can give up before the job's lease ends** (a short pause and a low limit, with a job whose worker could not put it back). `client.fail` then returns
`False`, because the job still counts as running: call it again after the lease (`FTW_JOB_LEASE`), or give the queue enough tries to last longer than the lease.
`SqliteQueue` does the same for the jobs it gives up on: the `dead` row keeps the time the job's lease ends, and the first `receive` after it fails the job (or
finds it ended, and stops). The time is in the table, so no timer is needed and a restart loses nothing; a failure to write it is logged and tried again. It needs
someone to receive from the queue, as a lease that ends does.

**`SqliteQueue` does not fail a job that has another message on the queue** (decided on 2026-12-04, [#310](https://github.com/aadhithya/featherweight/issues/310)).
A job can have two messages ([a second message](#a-second-message)), and the one that the queue gives up on need not be the one that runs it. While another
message for the same `job_id` is not `dead` (waiting, paused or claimed), the `dead` row stays due and every later `receive` looks again. Once there is none
(it was acknowledged, or it is `dead` too), the job is failed, unless it has ended.
**Why:** that message can still run the job. If it cannot, it is acknowledged or becomes `dead` itself, and the job is still ended.
The check and the failing are two steps. In between, a message of the job can be claimed, acknowledged or become `dead`, in this process or another: none of
that adds a message. Only a send does, and a `trigger` that sends just as the job is failed meets the same end as one that sends just after: its message is dropped.
Making the two one step would not change that, and was not taken. Nor was a change to `JobQueue`: `client.fail` is as it was, and a queue of your own
[keeps this limit](#a-second-message).

**How it maps** (from the providers' documentation: featherweight ships none of these, and none was tested):

| Provider | `ack` | `nack` | `extend` | Giving up |
|---|---|---|---|---|
| SQS | delete | a visibility timeout above 0 | a longer visibility timeout | a dead-letter queue |
| Pub/Sub | acknowledge | nack, with a backoff retry policy on the subscription | a longer ack deadline | a dead-letter topic (without one it does not count deliveries) |
| RabbitMQ | ack | `basic.reject` with requeue (since 4.3 a `basic.nack` requeue is not counted); the queue class arranges the pause | nothing to call | the delivery limit of a quorum queue |
| Redis Streams | `XACK` | nothing: it is claimed again once idle | claim it again, to reset the idle time | none built in: the queue class does it |

On RabbitMQ a job longer than the consumer timeout (30 minutes by default) needs it raised. On Redis Streams a job returned by a shutdown
waits for the idle time before it runs again.

**Breaking** for a user's own queue and for `check_queue`.

**Our queues.** `SqliteQueue` and `MemoryQueue` both pause 30 seconds by default before they deliver a `nack`ed message again: `SqliteQueue`
reads `FTW_QUEUE_NACK_DELAY` (one of [the settings](configuration.md#the-settings)), and `MemoryQueue(nack_delay=)` is an argument, as its lease is. `SqliteQueue`'s limit stays 3, with every delivery
counted, so a job interrupted by three shutdowns is failed. `check_queue` waits for a `nack`ed message up to the lease it asked `make_queue` for, so a queue under test pauses no longer than that. It does not check the pause itself: a queue that delivers a `nack`ed message at once passes.

**The worker's two rules** (built: the first [#295](https://github.com/aadhithya/featherweight/issues/295), the second [#298](https://github.com/aadhithya/featherweight/issues/298)):
- **`ack` only when the job is over,** or the message has nothing left to do (its job is final or unknown, or it is [outdated](#a-second-message)). A message
  for a job that is `RUNNING`, here or elsewhere, is left alone, not acknowledged: it comes back, and if the job's lease has expired by then, a worker takes the job over. The same goes for a message that lost a step to another worker (the start, the
  takeover, or the failing of a job that cannot run): the worker reads the job again, and acknowledges only if it has ended, is unknown, or the message is outdated.
  **Why:** the queue's lease starts at `receive` and the job's when the worker takes the job, so a dead worker's message can come back a moment before the job's lease
  ends. Acknowledged then, nothing would take the job over, and it would stay `RUNNING`. Each time it comes back is a delivery, which a queue with a limit counts.
- **One way to give up a job that did not finish,** for a shutdown and for an unexpected error alike: put the job back to `INIT`, then `nack`. It runs again after the queue's pause, with no lease to wait for. Only the worker that owns the job puts it back. If the database does not let the job be put back, the message is left alone, and the first rule recovers it (the attempts of that execution are still closed, as it is over: the write may have gone through and only its answer been lost).
  The write of a job's final status is retried first ([jobs](jobs.md#running-a-job-class), #299): the job is given back only if every try fails.
  This includes an error of the run log (`MetadataStore`) while the job runs: it is not the job's failure. The runner lets such an error out, and does not return it as a failed run. A result store that fails to keep the job's result still fails the job ([the worker](#the-worker)).

**How a run log error is told from the job's own** ([#298](https://github.com/aadhithya/featherweight/issues/298)). featherweight **marks the exception** that comes out of a call of its own to the `MetadataStore`
while a job or a run goes on, and the worker looks for the mark: on the exception, on what it was raised `from`, and in an exception group. The exception keeps its type and its text, and nothing new is asked of a `MetadataStore`.
Not taken: wrapping it in an exception of our own (a caller of `runner.run`, or a job's `except`, would no longer see the metadata store's error), and a new exception that every `MetadataStore` has to raise.

- `LookupError`, `ValueError` and `JobLost` are not marked: they are answers of the `MetadataStore` contract (no such job, a job that cannot be resumed), and the job fails as before.
- **Only our calls.** An error of a call that the job's own code makes to a database (the run log included) is the job's.
- **What the job's code does with it counts.** One that it lets out, or raises another exception `from`, is the run log's. One that it catches is dealt with: what the job returns or raises afterwards is its own.
- Where the runner already goes on after such an error, it still does: `start_background` tells the model, and a result that could not be kept for a resume is logged.
- **A known limit:** a streamed run inside a job ends with `RUN_ERROR` and does not raise, so the worker does not see the error.
- **`run_job`** has no queue to give a job back to: there the job is `FAILED`, also when the error left it unfinished ([jobs](jobs.md#running-a-job-class), #299).

**Also** (built, [#298](https://github.com/aadhithya/featherweight/issues/298)):
- **Attempts of a lost execution are closed.** An attempt that was never finished is finished as `CANCELLED` by the worker that gives the job
  back after an error, by the worker that takes the job over, and by whatever fails the job when the queue gave up (`client.fail`, or `SqliteQueue` itself), with the operations `MetadataStore` already has (`list_attempts`, `finish_attempt`): nothing new is asked of a
  `MetadataStore`. If that fails, it is logged and the job goes on. There is no sweeper. A worker closes the attempts of its own execution and earlier ones, never of a later one.
- **A takeover honours a cancel request.** After it takes a job over, and before it runs it, the worker reads `cancel_requested`: if it is set, the job is
  marked `CANCELLED`, not run, and its message is acknowledged.
- **A job's task is cancelled once.** Nothing (the cancel poll, `worker.cancel`, a shutdown) cancels a task again while it writes its end: a second cancel would cut off the write, and leave the job or an attempt
  `RUNNING`. A job whose own code swallows the cancellation is therefore not cancelled again; its `timeout` still applies. Nor is a job cancelled once it writes
  its `SUCCESS` or `FAILED` (#299): a cancel that arrives then is too late, and a shutdown waits for the write and its retries, which can be a few seconds past the grace period. Its lease is
  renewed while it does.
- **A known limit:** a shutdown that lands in the instant between taking a job and starting its task does not give the job back. Its message is not
  acknowledged, so it returns, and the job is taken over once its lease ends.
- **A failing queue does not stop the worker.** If `receive` raises, it logs the error, waits (`FTW_WORKER_RECEIVE_TIMEOUT`) and asks again; if `ack` or `nack`
  raises, it logs and goes on, and the message comes back by the queue's lease. A fault that does not go away (the queue is set up wrongly, say) is the developer's to fix: the logs show it.

## The client

`JobClient(metadata_store, queue, results, observers=[...], identity_type=None)` submits and follows jobs, from any process. The observers are heard when a message is about to be sent (`submit` and [`trigger`](#triggers)) and nowhere else: each can return a
carrier (the trace context) that travels in the message ([the queue](#the-queue)), and an observer that raises changes nothing.

```python
client = JobClient(metadata_store, queue, results)
job_id = await client.submit(Summarise, SummariseInput(url="https://..."))
async for event in client.events(job_id):
    ...  # queued, running, succeeded
row = await client.wait(job_id, timeout=60)  # the same stream, until a final status
output = await client.result(Summarise, job_id)  # read from YOUR result store
```

| Method | |
|---|---|
| `submit(job, input, *, resumable=False, resume_from=None, identity=None)` | Returns the job id, which is always generated ([why `run_job` still takes one](#job_id-and-resume)). Validates the input against the job's model, creates the job row (name, `job_hash`, `input_hash`, `resumable`, `resumed_from`, and a `queued` event), then puts a `JobMessage` on the queue, and sets `queued_at`. If the enqueue fails the job is marked `FAILED` and the error is raised |
| `trigger(job, input, *, trigger, identity=None, resumable=False, resume_from=None)` | At most one job for a [trigger](#triggers): creates it and queues it, or finishes what an earlier call left. Returns the job id, or raises `JobAlreadyExists` |
| `list_stuck(*, older_than, limit=100)`, `fail_stuck(jobs)` | Find the [stuck jobs](#stuck-jobs), and fail the ones you pick |
| `status(job_id)` | The `JobRow` |
| `cancel(job_id)` | See [cancelling](#cancelling). Returns whether there was anything to cancel |
| `result(job, job_id)` | The output, read from the user's `ResultStore` under `ResultKey(job_id, job_hash, input_hash)` and parsed into the job's output model, or `None` while there is none. It never reads our tables, which hold no results |
| `events(job_id, after=0)` | The [events](#job-events) of the job |
| `wait(job_id, timeout=None)` | The `JobRow` once the job is final (`SUCCESS`, `FAILED` or `CANCELLED`); `TimeoutError` otherwise. A convenience for scripts and tests: a web handler should return the job id, not wait |

**`identity=`** is the identity of the run ([identity](identity.md#declaring-and-passing-it)). With `identity_type` the client checks it before it creates a job; the message carries it and its kind, and the worker
rebuilds it as the model the kind names.

**Resuming** is `submit(job, input, resume_from=failed_job_id)`: a new job points to the old one, and the worker's runner reuses the
finished steps exactly as `run_job(..., resume_from=...)` does. Nothing resumes a failed job by itself.

## The worker

`JobWorker(metadata_store, queue, runner, jobs, results, concurrency, jobs_lookup=None, identity_type=None)` is the process that runs jobs. It holds no state of its own: it is the
database, the queue and the user's store. `jobs` are the jobs declared in code; `jobs_lookup` is an optional fallback for jobs that are not
([below](#jobs-that-are-not-declared-in-code)).

`await worker.run()` loops:

1. **Receive** a message. If the job is already `CANCELLED`, acknowledge and skip it. For a job made for a [trigger](#triggers), a message whose input is not the job's is acknowledged
   and changes nothing ([a second message](#a-second-message)). If the job name is unknown (not in `jobs`, and
   `jobs_lookup`, if there is one, found nothing), or the input does not validate, or the identity does not (it is missing and the worker's `identity_type` does not allow `None`, or it does not fit the type, or its kind is not one the type has, or there is no kind: `InvalidJobIdentity`), mark the job
   `FAILED` (`error_type`, `error_hash`) and acknowledge. A job that fails for this is not run, and is not retried.
   **The step is conditional, for every job, as it is for a job of a trigger:** the job is still `INIT` (not started, not cancelled, not finished by another worker), or, after a
   takeover, still this worker's. A job that was cancelled meanwhile (`cancel` returned `True`), that another worker finished, or that another worker is running keeps its status: the
   worker writes nothing, and acknowledges the message only if nothing is left to do (its job is over or unknown). Like every failure it sets `queued_at` if it is empty. A job that was
   made by hand with `create_job` and has no `input_hash` is failed only while it is `INIT` or `RUNNING` with a lease that has ended (`fail_queued_job`), or, after a takeover, only while
   this worker owns it.
2. **Start:** take the job (`start_job`: `RUNNING`, `started_at`, a `running` event) and run it as an asyncio task, up to `concurrency` at a time. What the
   task does is `execute_job`, the function that also runs a job for `run_job` ([running a job class](jobs.md#running-a-job-class)): the worker adds the queue.
3. **Success:** write the output through the user's `ResultStore` under `ResultKey(job_id, job_hash, input_hash)`, mark the job
   `SUCCESS`, acknowledge. **If the store fails to keep the result, the job is `FAILED`**, because the result is its product (a lost
   step result only reruns the step; a lost job result is the deliverable). `results=None` keeps nothing, and `client.result` has
   nothing to read.
4. **Failure:** mark the job `FAILED` with the error's type and hash, and acknowledge. **A failed job is never retried by the
   worker**: the user resumes it. The failure is a recorded outcome, not a delivery failure, so there is nothing to dead-letter.

**An error the worker did not expect** while it handles a message (the metadata store fails, say) is not an outcome of the job: the worker
puts the job back to `INIT` and `nack`s the message, as for a shutdown ([the worker's two rules](#nack-gives-the-message-back)).

**Shutdown.** `await worker.stop(grace)` takes no new messages, waits the grace period for running jobs, then cancels the rest and
`nack`s their messages: those jobs return to `INIT` (a `queued` event), the interrupted attempts are `CANCELLED`,
and a worker (this one, later, or another) runs them again after the queue's pause, as a takeover does ([several workers](#several-workers)): the steps that finished
before the interruption are reused if the job is `resumable`.

## Jobs that are not declared in code

A worker is given its jobs when it starts. A platform where users define their own agents, stored in the platform's own database and
built into classes when they are needed, has jobs that a worker could not have been given. `jobs_lookup` is how the worker finds them.

```python
async def jobs_lookup(name: str, job_hash: str | None, identity: Any | None) -> type[Job] | type[AgentBase] | None: ...


worker = JobWorker(metadata_store, queue, runner, jobs=[Summarise], jobs_lookup=jobs_lookup)
```

- **It is a fallback.** The worker looks the job name up in `jobs` first. If `jobs` has the name, `jobs_lookup` is **not called**, so
  declaring jobs in code behaves exactly as without it. Only for a name `jobs` does not have does the worker call `jobs_lookup(name, job_hash, identity)`.
  `jobs` may be empty.
- **What it gets:** the name from the message, the `job_hash` recorded at submit, and **the identity** the worker rebuilt from the message (`None` if there is none). A lookup that
  does not need the identity ignores it; one that does can scope what it searches (by tenant, say).
- **What it returns:** a `Job` class, a plain (non-streaming) agent class, which is made a job as in `jobs` (`as_job`), or `None`. `None` is
  an unknown job, as before: the job is `FAILED` with `UnknownJob`, and the message is acknowledged.
- **What the worker checks** about a class it got from `jobs_lookup`, before it runs anything:
  - its name is the name that was asked for (a lookup that returns another job is a bug, and a job is run by its name);
  - its `job_hash()` is the hash recorded on the job row when the job was submitted. If the definition changed while the job was queued
    (a user edited their agent), the job is **not** run as the new definition: it is `FAILED`, and the user can resubmit.
  - A job whose row has no recorded hash (one that a client did not make) is not checked against one, and the lookup gets `None` for it.
  - A job that fails either check, or whose `jobs_lookup` raises, or that returns something that is not a job, is `FAILED` with the error type `JobLookupError` (the message
    says which), and the message is acknowledged. The worker **rebuilds the identity first**, because the lookup receives it, so a message whose identity does not fit fails
    before the lookup is asked. **A failed job is not retried by the worker** (as always), so a lookup that can fail for a transient reason
    (a database that is briefly away) retries inside itself.
  - **A lookup that takes too long fails the job.** The lookup runs inline in the worker's receive loop, so a lookup that hangs (a database or an object store that does not answer) would stop the worker
    from taking any message. It has a timeout, `FTW_JOBS_LOOKUP_TIMEOUT` seconds (15 by default; [configuration](configuration.md)), read when the worker is built and with no argument and no way to switch it off.
    When it passes, the lookup is cancelled and the job is `FAILED` with `JobLookupError` ("jobs_lookup took longer than N seconds"), the message is acknowledged and the worker goes on to the next one. So a lookup must be safe to cancel,
    and a message behind a slow lookup waits at most the timeout. A lookup that raises a `TimeoutError` of its own is reported as one that raised, not as one that was too slow.
  - **The name is checked first.** A message whose job name does not match the pattern below is not a job: it is `FAILED` with `UnknownJob` (the text names the rule, not the value), the message is acknowledged, and neither `jobs` nor
    `jobs_lookup` is asked. The pattern is only checked when a `Job` class is made, so a message that did not come from `submit` (a forged one, a client of another version or language) could otherwise hand the application's lookup any string, such
    as `../../other-tenant/agent`, before the application has had a chance to validate it. The queue is trusted, so this is a safeguard and not a boundary.
- **`job_hash`** is the hash of the job's declaration: for an agent, the whole of its declaration (its prompt, model settings, tools,
  sub-agents, skills, MCP servers, the system prompt and the schemas of its input and output); for a `Job` class, its name, its version and
  the schemas of its input and output (not the code of `run`: bump `version` when that changes). A lookup may ignore it, and then a job queued
  before an edit fails, which is safe. A lookup that keeps saved versions of a definition uses it to load the exact one. It is made from the
  content, so a lookup may cache what it built by `(name, job_hash)` without it going stale. The worker caches nothing.
- **Names are the application's.** The name is the job's key: a worker runs a job by it, and the worker refuses a name that does not (see above). A name must match, whole, `^[A-Za-z][A-Za-z0-9_.-]*$` (a newline at the end does not) (a letter first, then letters, digits, `_`, `.` and
  `-`). It is a plain string that the application chooses: unique in what its lookup searches (with the identity, unique within a tenant is enough), and stable, because a rename breaks the jobs
  queued under the old name and changes the agent's hash. An agent's `name` is also what a model sees when it launches the agent as a sub-agent and what the run log shows, so a readable name
  and a unique one pull apart: an application that needs ids in the name can use them (`agent-7f3a...`), and one that wants readable names keeps them unique per tenant. featherweight
  has no `key` and does not decide which.
- **The client needs nothing.** `submit` takes a class: the platform builds it from its definition, the same way, and sends it.
- **Not for classes that are known.** It is a fallback for what the code cannot name. It does not scan for jobs, and it is not a registry.

## Several workers

**Built** ([epic #103](https://github.com/aadhithya/featherweight/issues/103), with one issue for each part: [#104](https://github.com/aadhithya/featherweight/issues/104) the queue, [#105](https://github.com/aadhithya/featherweight/issues/105) the job lease and the owner check, [#106](https://github.com/aadhithya/featherweight/issues/106) takeover, [#107](https://github.com/aadhithya/featherweight/issues/107) the timeout, [#108](https://github.com/aadhithya/featherweight/issues/108) the guide). Several workers on one queue already work today: a message is claimed by one receiver, `start_job` is a
compare-and-set that exactly one worker wins, a cancel is checked by the worker that owns the job, the events have one reader per
process, and a shutdown requeues. What does not work is a worker that **dies**: its message stays claimed, and its job stays `RUNNING`
for ever. This section is the recovery from that, and it is all that it is: we do not build a broker, a scheduler or a registry of workers.

- **Two leases, with one job each** (built, [#105](https://github.com/aadhithya/featherweight/issues/105)). The queue's lease keeps a *message* from other receivers, and it comes back by itself when the worker
  stops renewing it. The job's lease is on the job row (`jobs.worker_id`, `jobs.lease_expires_at`), and is what makes it *exclusive*:
  at-least-once delivery can deliver a message twice even without a lease running out, so the job needs a lock of its own. The default
  lease is 60 seconds (`FTW_JOB_LEASE`). A job that runs in your process (`run_job`) has an owner and no lease: nothing renews one and
  nobody takes it over, so it has none to lose.
- **The heartbeat** (built, #105). One task per worker renews, every third of the lease (20 seconds; `FTW_HEARTBEAT`), the job lease of every job it runs
  (**one `UPDATE`, in place, no new rows**) and the queue lease of each of their messages (`extend`). It proves that the worker is alive,
  and not that a job makes progress: that is the timeout.
- **Takeover** (built, [#106](https://github.com/aadhithya/featherweight/issues/106)). A message comes back after its lease ended and reaches a worker. If the job is `RUNNING` and its lease has expired, the
  worker takes it over with one compare-and-set (`MetadataStore.take_over_job`): the job goes back to `INIT` (a `lost` event), and at once
  to `RUNNING` with the new owner and `executions` higher by one (a `running` event), in one transaction. The worker then closes the attempts that were left, and does not run a job whose cancel was requested ([the worker's two rules](#nack-gives-the-message-back), #298). If the lease has not
  expired (a duplicate delivery of a job that is alive, or a dead worker's message that came back early), the worker leaves the job and the message alone; so it does for a
  message for a job that **this worker** is running (its heartbeat can still renew a lease that merely expired, because renewing needs only the
  ownership). Neither message is acknowledged (built, #295: [the worker's two rules](#nack-gives-the-message-back)). A job whose message never comes back is not found by a worker: the queue's redelivery is the only trigger. Finding it is [stuck jobs](#stuck-jobs).
- **Executions.** `jobs.executions` counts how many times a worker started the job: 1 for the first, and one more each time it is started again (built,
  #105: a job that a shutdown put back in the queue is started again as execution 2; a takeover, #106, does the same). (It is not `attempt`, which is the
  retry of one agent call.) Each run records the execution that made it (`attempts.job_execution`, built, #106), and the job's span
  has `ftw.job.execution`. The execution comes from the task that runs the job (`execute_job` sets it, as it sets who the owner is), and not from the
  job's row, so that a worker that lost the job and has not noticed yet still records the execution it was.
- **A takeover reuses the steps that finished** (built, #106), if the job is `resumable`, with the same mechanism as a resume ([the runner](runner.md#resuming)): the
  source of the reuse is **this same job, executions before the current one**, and not another job. The results are already under this job's key, so
  nothing is copied forward. A job that is not resumable kept no results, and a takeover reruns it from the start.
- **The owner is checked on every write** (built, #105). The writes of a running job (renewing the lease, the final status and its event) are conditional on
  `worker_id` and `executions` being the worker's own, and on the job being `RUNNING`, in the same statement (`set_job_status(..., owner=JobOwner(...))`;
  `MetadataStore.owns_job` is the cheap read for the check before a result is written). A worker that was stalled and wakes up after a takeover finds
  that its write changes no row, which is how it learns that it lost the job. There is no token and no timer in it: the metadata store
  decides, and the stalled worker's clock does not matter.
- **A lost job** (built, #105) is dropped quietly: the worker cancels the task at once (so that it stops spending), writes nothing to the job,
  does not acknowledge the message (the delivery is stale), logs `job_lost job_id=... execution=...`, and tells its observers (the job's span
  ends with error type `JobLost`, for tracing only: nothing is written to the job; its attempts end `CANCELLED`, as for any cancelled task). It keeps running its other jobs. Before the worker writes a result it checks that it still owns the
  job; that is not atomic, so in a very small window a stalled worker can write a result under the same key as the new owner, for the same
  input, and the last write wins. The effects that the job's own code already had (a mail sent, an API called) are not undone: **a job must be safe to run twice**.
  **A known limit:** the check is not atomic with the heartbeat either. If the lease is renewed just after the final write, the renewal changes no row and the worker logs `job_lost` for a job that ended well; look at the job's status before acting on one.
- **The timeout** (built: [#107](https://github.com/aadhithya/featherweight/issues/107)). One execution of a job may run for `Job.timeout` seconds (default 600, `None` for no limit). When it is exceeded the
  task is cancelled and the job is `FAILED` with error type `JobTimeout`; it is not retried (the user resumes it). It applies to a job run
  by `run_job` too, because it is in the shared `execute_job`. Only the limit's own expiry counts: a `TimeoutError` that the job raises itself, and a
  cancellation from outside, do not (the job ends `FAILED` with that error, and `CANCELLED`). The runs that it interrupts end `CANCELLED`. A heartbeat cannot do this, because a hung job in a healthy worker still
  heartbeats.
- **Delivery count.** `Delivery.delivery_count` says how many times a message has been delivered. **How many redeliveries are allowed is the
  queue's business**: a broker has its own policy and dead-letter queue. Ours, `SqliteQueue`, allows 3 by default (`FTW_QUEUE_MAX_DELIVERIES`), then marks
  the message `dead` and fails the job with error type `DeadLettered` (once no other message of the job is left: [why](#nack-gives-the-message-back)). A user's queue that dead-letters a message ends its
  job with **`client.fail(job_id)`** (built, #106), from its dead-letter handler: a compare-and-set that moves a job that is not running to `FAILED`
  with error type `DeadLettered` (a `failed` event, and `queued_at` set if it was empty): one that is still `INIT`, or `RUNNING` with an expired lease (its worker was lost). It returns
  `False` for a job that runs with a live lease, is final, or does not exist. Until it is called, the job stays as it was. `SqliteQueue` calls it itself. Both close the attempts that were never finished.

## Cancelling

- **A queued job** (`INIT`): `cancel` marks it `CANCELLED` (a `cancelled` event), in **one atomic step that succeeds only if the job is still `INIT`** (`MetadataStore.cancel_queued_job`). The worker takes a job with the matching step (`MetadataStore.start_job`: `RUNNING` only if still `INIT` and no one asked to cancel it). The two cannot both succeed, so a job is never cancelled and run at once. A cancel that loses falls through to a running job's flag. Its message stays on the queue, because brokers
  cannot remove by id; the worker sees the status when the message arrives, acknowledges it and skips it.
- **A running job:** `cancel` sets `cancel_requested` (a `cancel_requested` event). Inside the worker each running job is an asyncio
  task, so cancelling it is `task.cancel()`, which is event-driven. **In the same process**, `worker.cancel(job_id)` does it at once.
  **From another process**, one background task of the worker checks, about every second, which of **its own** running jobs have the
  flag, in one query, and cancels them. The job is then `CANCELLED` and its interrupted attempts are `CANCELLED`. A task is cancelled once.
- **A job whose worker was lost:** the worker that takes it over reads the flag, and does not run it.
- **A final job:** `cancel` returns `False` and changes nothing.
- **A known limit:** if the `CANCELLED` write fails every try (the run log is down), the worker gives the job back as for any run-log error, and it runs again from the start, although `cancel` said it was cancelled.

## Triggers

**Built**, in the epic [#285](https://github.com/aadhithya/featherweight/issues/285): the metadata store part ([#286](https://github.com/aadhithya/featherweight/issues/286): the columns, the unique index and the operations of
[what changes](#what-changes)); the worker's side ([#287](https://github.com/aadhithya/featherweight/issues/287): the hash check of [a second message](#a-second-message), `queued_at` on a message that arrived, and the check of the input in
`check_queue`); and the client's side ([#288](https://github.com/aadhithya/featherweight/issues/288): `client.trigger`, `Trigger`, `JobAlreadyExists`, `submit` setting `queued_at` and taking no [`job_id`](#job_id-and-resume)). The [guide](../submitted-jobs.md#one-job-for-one-event-trigger), the book,
the [recipe](../recipes/one-job-for-one-event.md) and the [migration guide](../migration.md#after-02) are [#289](https://github.com/aadhithya/featherweight/issues/289).

Something outside featherweight makes a job happen: an email arrives, a webhook is called, a schedule comes due. The same thing can be reported twice, and
a call can stop halfway. A **trigger** says what caused a job, so that one cause makes one job, and calling again finishes what is left.

featherweight does not receive events and does not watch a clock: the application, or a scheduler, calls `trigger`. Our own
[scheduler](scheduler.md) calls `trigger` in the same way, with the input and the identity that its schedule store gives it for each run.

```python
class Trigger(BaseModel):  # frozen
    source: str  # where it came from, as specific as it must be: "gmail:<connection id>"
    id: str  # which one: any text, usually the id the source already gives
    scheduled_for: AwareDatetime | None = None  # schedules only: the time the run was meant for


job_id = await client.trigger(Summarise, input, identity=user, trigger=Trigger(source=mailbox.id, id=message.id))
```

### Two methods

`trigger(job, input, *, trigger, identity=None, resumable=False, resume_from=None)` is its own method, and not an argument of `submit`: calling it again and failing to send behave differently, and one method with both
behaviours would be hard to follow. The common steps (validating the input and the identity, hashing, creating the row, building and sending the message, observers) are shared code that both use.

Both names, `Trigger` and `JobAlreadyExists`, are on the package. A `Trigger` refuses a field that it does not have, as the other models that a caller writes do: a misspelled `scheduled_for` would
otherwise be dropped, and every run of a schedule after the first would be "already exists".

| | `submit` | `trigger` |
|---|---|---|
| `trigger=Trigger(...)` | not accepted | required |
| `job_id` | always generated | always generated |
| The send fails | the job is `FAILED` | the job stays `INIT` |
| Calling again | another job | finishes the same job, or raises `JobAlreadyExists` |

`submit` otherwise stays as it is: the rules below are for jobs made by `trigger`. One thing is shared: **`submit` sets `queued_at` too**, after a send that worked, so the column means the same for every job. Nothing retries or
behaves differently by it for a `submit` job.

**If `queued_at` cannot be written** after a send that worked (the metadata store fails at that moment), the two differ, because only one of them can safely be called again. `trigger` raises the database's error: the application calls
again, as for any call that did not return, and the second message is [handled](#a-second-message). `submit` logs `job_queued_at_not_set` and returns the `job_id`: the message is on the queue, and a caller that saw an error would
submit again and make a second job. The write is tried once.

### What the statuses mean

A job is [`FAILED`](jobs.md#statuses) only if nothing can still run it. So the same cause, a message that could not be sent,
ends differently: nothing can send a `submit` job again, and a `trigger` job can be sent by calling again.

What `FAILED` means, and what an `INIT` job with and without `queued_at` is, are in [the statuses](jobs.md#statuses). For a `trigger` job that is not confirmed to be queued (still being sent, the send failed, or the process
died), a retry handles all three.

There is no new status, and the error of a failed send is not recorded: the caller gets it, and it is logged. A process that dies cannot record anything, so a status or an error would not cover that case.

Known, and unchanged by this: if a queue accepts a `submit` message and still raises, the job is marked `FAILED` although a worker may have it.

### One job for one trigger

- A job is unique per **job name, `source`, `id` and `scheduled_for`**. A missing `scheduled_for` counts as a value: two triggers without one, and otherwise equal, are the same.
  The database enforces it, so two processes that report one event at once make one job.
- **One unique index, which reads an empty `scheduled_for` as a fixed value** (a plain unique constraint treats each `NULL` as different, so one email could make two jobs). The column stays empty: empty means "not a scheduled run".
  Not taken: two partial indexes; a placeholder date stored in the column, which would look like a real time; and defaulting to "now", which would differ on every call and block nothing. When an event first arrived is the job's `created_at`.
  The `MetadataStore` conformance kit checks two calls at once without a `scheduled_for`.
- The job name is part of it, so one event can start different jobs, each once.
- featherweight compares these values and understands none of them. **Choosing them is the application's.** `source` is required, and it must tell apart whatever must not share a job:
  with plain `gmail`, two users whose messages have the same id share one job, and the second gets none. A user or connection id in `source` keeps them apart. The guide must say this.
- **`source` and `id` are both required, and neither may be empty:** `Trigger` refuses it. An empty id is a bug (a missing message id), and accepting it would make every later one a duplicate.
- **`source` and `id` are at most 512 bytes each** (UTF-8), and `Trigger` refuses a longer one: Postgres limits the size of an index entry (about 2,700 bytes), and the same rule applies on every database. A caller with a longer id
  shortens or hashes it. The guide says so. Not taken: indexing a hash of the values, which makes the unique rule harder to read.
- `scheduled_for` must have a time zone (a time without one is refused) and is stored in UTC. The named zone of a schedule ("Europe/London") belongs to the schedule. A scheduler must give the same time for the same run
  each time it tries.
- **No expiry.** A trigger is remembered as long as its job row. Deleting rows forgets their triggers.
- A job made by `submit` has none of this: calling again makes another job.

### Calling it again

The application retries a `trigger` that did not return. The job row has a new `queued_at`, empty until the message is known to be on the queue.

| The job of this trigger | `trigger` |
|---|---|
| none | creates it, queues it, sets `queued_at` |
| `queued_at` empty, not `CANCELLED` | queues **this** job (same `job_id`) and sets `queued_at` |
| `CANCELLED` | raises "already exists" |
| `queued_at` set, any status | raises "already exists" |

- **A failed send does not change the job:** it stays `INIT` with `queued_at` empty, and the caller gets the error. So a process that died and a queue that refused the message look the same, and the second
  row covers both. Marking it `FAILED` could overwrite a job that another call had queued, and would make a final job run later. The cost: a refused job that nobody retries stays `INIT` ([stuck jobs](#stuck-jobs) finds it).
- It takes the **latest input, identity and job definition**, and updates `input_hash`, `job_version` and `job_hash`. The job never ran, so nothing depends on the old ones. Duplicates are not checked by identity.
- **The latest `resumable` and `resume_from` count too:** the row (`resumable`, `resumed_from`) is updated, with the same checks as when a job is created (the job resumed from exists and was resumable).
- The "already exists" error is **`JobAlreadyExists`**, a featherweight exception, the same for every database, and **it carries the existing `job_id`**.

**What is checked before anything is looked up:** the input, the identity, and `resume_from` (the job exists and was resumable). So a call with a `resume_from` that cannot be resumed raises that error, also when the job
of the trigger is queued.

**The order for a job that exists and is not queued:**

1. Update the row (`input_hash`, `job_version`, `job_hash`, `resumable`, `resumed_from`) only if the job is still `INIT` with `queued_at` empty. If nothing is updated (a worker just received the earlier message, or the job was cancelled), send
   nothing and raise `JobAlreadyExists`.
2. Send the message. The row is updated first so that a fast worker does not compare it with the old hash. If the send fails, the job stays `INIT` and the caller gets the error.
3. Set `queued_at` as below. If nothing is updated, the call still returns the `job_id`.

For a new job, step 1 is creating the row. **No lock is held across these steps:** each is a conditional update. A lock was considered, to stop two calls colliding, and not taken. A lock would have to cover the send, a network call, and would be held for as long as the send takes: a lock held across it would hold a pool connection
(Postgres), or SQLite's only writer, and a mark on the row would need an expiry for a caller that dies. A lock would not remove the crash cases either.

**A call sets `queued_at` only if the job's `input_hash` is still the hash of the input it sent**, in one statement (the check and the update together), and only if `queued_at` is still empty, so that the first confirmation stays. Otherwise a call whose input another call has replaced would mark the job queued
although the only message on the queue is outdated, and if the other call's send failed, the job could never run. When the hash has changed, nothing is updated: `queued_at` is the newer call's to set. The older call still returns
its `job_id`, but its input is not used; if the newer call is never retried, the job stays unqueued.

**A worker that receives a job's current message** (see [a second message](#a-second-message)) **sets `queued_at`**, if it is empty, in the same step that takes or fails the job; so does `client.fail`. A message that arrived proves that it was queued, so a job that ran after a
crash is never queued again. `queued_at` therefore means when the job was first *confirmed* to be queued, which can be a little after it was sent. There is no separate column for it: `started_at` and `executions`
do not cover a job that a worker fails without starting it.

**Two calls at the same moment** can both find `queued_at` empty. Both queue the job and both return the same `job_id`, and neither raises "already exists". This is accepted: preventing it would need a lock on the job, with a lease of
its own for a caller that dies. Queuing an existing job is one compare-and-set (`queued_at` empty, status `INIT`). The job still runs once: starting it is a single atomic step, and a worker acknowledges and drops a
message for a job that has ended; one for a job that another worker has is left alone ([the worker's two rules](#nack-gives-the-message-back)). (A takeover of a dead worker's job runs it again, as it does today.)

### A second message

A process can die after it sent the message and before it set `queued_at`. The retry then sends a second one. For a job made by `trigger`, **the worker runs a message only if the hash of its input is the job's `input_hash`**;
it acknowledges any other and **changes nothing** (not the status, and not `queued_at`). **The hash is checked first**, before anything that could fail the job (the input model, the identity, the name, `jobs_lookup`), so that an old message with another input cannot fail a retried job (one with the same input can: see below).
**It is checked again in the same atomic step that starts, takes over or fails the job**, so that a retry cannot change it between the check and the step. If a worker already has the job, `trigger` raises "already exists" and changes nothing.

**The worker hashes the input as the message carries it**, with the same function as `submit` (JSON with sorted keys; lists keep their order). It does not parse it into the input model first: a set, which travels as a list,
could come out in another order, and a valid message would be dropped.

A test must send two messages for one job, with equal and with different inputs, also at the same time, and see one run.

**A dead-lettered message of a job with another one is a known limit of your own queue.** `client.fail` gets only a `job_id`, so it cannot tell which
message the queue gave up on, or whether another is left. `SqliteQueue` can, and waits for the other ([nack gives the message back](#nack-gives-the-message-back), #310).
With a queue of your own, two cases mark a job `FAILED` although a message that could run it is queued, and that one is then dropped:
- an old or duplicate message of a `trigger` job is dead-lettered without a worker having received it (it expired while it waited, say);
- a duplicate of a running job's message comes back, unacknowledged, until the queue gives up on it, and the dead-letter handler calls `client.fail`
  after the job was put back to `INIT` (a shutdown, an unexpected error) and before a worker started it again.

Calling `trigger` again raises `JobAlreadyExists`; the caller recovers with its `job_id`, by resuming the job (if it was resumable) or submitting it again.
It takes several things going wrong at once, and it is visible. Passing the message to `client.fail` was not taken: it would change what every
deployment's dead-letter handling calls.

**An old identity can win: a known limit.** The hash covers the input only. If the first message was sent, the process died before setting `queued_at`, and the identity changed before the retry sent the same input again, both
messages pass the check and the first to arrive runs, usually with the **old** identity. So "the latest identity wins" holds only when the earlier message was not sent. If that execution dies after recording attempts and the other
message takes the job over with the new identity, the job fails the one-identity check ([identity](identity.md)). It needs a crash in a narrow window and a changed identity, and a queued identity can be out of date anyway: a tool that
does something sensitive re-checks. Not taken: an id for each send (a new field in the queue message), and replacing the job with a new one on a retry.

**An old message with the same input can fail a retried job: a known limit.** It passes the hash check. If it can no longer be run (its identity no longer fits a changed identity model, say, or `jobs_lookup` fails), the worker marks the job `FAILED`, the newer
message is dropped, and calling `trigger` again raises `JobAlreadyExists`: the job never runs. The caller sees `FAILED` and recovers with its `job_id`, by resuming it or submitting again. It needs a crash and an incompatible change before the retry.
A hash of input and identity on the row would prevent it, and the old-identity limit too; not taken, because no identity hash is stored on the job row.

**A retry during a deployment: a known limit.** A retry rewrites `job_hash` and `job_version`. A worker that read the old row for the earlier message and is still starting it (waiting in `jobs_lookup`, say) can fail the retried job with `JobLookupError`, or run the old
class under the new hash. It needs a retry with a changed definition at that moment. Jobs queued by one version and run by another are a usual hazard of deployments; the guide says to keep a job's definition compatible while its jobs are queued.

**A queue must not change the input.** It only carries it: a value that comes back different (`2.0` as `2`) changes the hash, and the worker would drop every message while the job counts as queued. `check_queue` checks that the input hash of a received message is
the hash of what was sent (comparing with `==` is not enough), with floats such as `2.0`, large integers, nested values, lists and non-ASCII text.

### Observers

Observers hear `submitted` **every time a message is about to be sent**: a new job, and a retry that sends. When `trigger` raises `JobAlreadyExists`, nothing is sent, so they hear nothing. So each message carries the trace context of the call that sent it, and an observer
may hear the same `job_id` more than once. The notice comes before the send and does not say whether it worked; the caller gets the error. Not taken for now: a "send failed" notice (a new observer method for `submit` and `trigger`, which
could not cover a process that dies; it can be added later without breaking an observer).

### `job_id` and resume

- **`job_id` is removed from `submit`** (built, #288), and `trigger` has none: it is always generated. `run_job` keeps it, because it returns only when the job has ended, so a caller that needs the id sooner has to choose it. A breaking change, in the [migration guide](../migration.md#after-02).
  Advice that relied on choosing the id changes with it ([tenants](persistence.md#tenants), and a grant looked up by the job id in [identity](identity.md)): the application makes its own reference before it submits, saves what it needs
  under it, and passes it in the job's input or identity, where a tool reads it. A job id is known only when `submit` returns, and a worker may run the job before that.
- A failed job made by `trigger` is resumed as any other: `submit(job, input, resume_from=old_job_id)`. The original must have been submitted with `resumable=True`.
- The new job does not copy the old trigger; it is reached through `resumed_from`.
- `client.trigger` also takes `resume_from`: the trigger says what caused the job, `resume_from` which finished steps to reuse. With the trigger of an old job that was queued, that is "already exists".
- **A job cannot resume from itself.** With the trigger of a job that was never queued, `trigger` would send that same row: if `resume_from` is its `job_id`, it raises `ValueError`, changes nothing and sends nothing.
- A resume made with `submit` has no second chance of its own: if it dies before queuing, resuming again makes another job.

### What changes

The `jobs` table has `trigger_source`, `trigger_id`, `scheduled_for` and `queued_at`, with a migration; [persistence](persistence.md#the-schema) owns the schema. The `MetadataStore` abstract class and its conformance kit
changed, so a `MetadataStore` of a user's own must change too, even one whose application never calls `trigger`: the worker relies on the fourth operation. The migration guide says so. The operations, each covered by the conformance kit
([their methods](persistence.md#the-metadata-store)):

1. **Create or find** (`create_or_find_job`): create the job for a trigger, or return the one that exists, safely when two calls arrive at once.
2. **Update a job that is not queued** (`update_unqueued_job`): only if it is still `INIT` with `queued_at` empty.
3. **Set `queued_at`** (`mark_job_queued`): only if it is empty and `input_hash` is the hash of what was sent.
4. **Start, take over or fail a job from a message** (`start_job` and `take_over_job` with `input_hash=`, and `fail_job_from_message`): only if the message's input hash is the job's, setting `queued_at` in the same step. A failure is only for a job that is still `INIT`, or `RUNNING` and owned by the worker that fails it: never for one that ended or that another worker has.
5. **Fail a dead-lettered job** (`client.fail`, through `fail_queued_job`): also sets `queued_at`.

**Upgrading:** this release needs one stop of every process that uses the metadata store (clients, workers, and anything that runs agents or `run_job` on it), and every worker must be upgraded before `trigger` is used (an older one neither checks the hash nor sets `queued_at`). The release notes and the migration
guide say so. Later additive changes to the schema need no stop: [upgrading](persistence.md#migrations).

### Left for later

- Jobs that were never queued are found by [stuck jobs](#stuck-jobs), which cannot send them (we keep no input of a job; a schedule store keeps its schedules' inputs, and its scheduler sends those).
- A **scheduler** is [its own spec](scheduler.md): missed and overlapping runs, and time zones.

## Stuck jobs

Designed on 2026-12-04, built in [#314](https://github.com/aadhithya/featherweight/issues/314); the guide and the recipe in
[#323](https://github.com/aadhithya/featherweight/issues/323). A job can be left unfinished with no worker working on it: its worker died and its message has not come back (or never will), or it was
never put on a queue. featherweight **finds** such jobs and **fails** the ones you pick. It is for **submitted jobs**: a job that runs in your own process (`run_job`, a background job that runs here)
needs no client, and one that is left `RUNNING` is not looked for. It does this when you call it: there is no loop of ours, and a
scheduled job of yours can call it.

```python
stuck = await client.list_stuck(older_than=timedelta(minutes=10))
for job in stuck:
    if job.can_trigger_again:
        ...  # your code: fetch the input again, and call trigger with job.trigger
failed = await client.fail_stuck([job for job in stuck if not job.can_trigger_again])  # the ids that were failed
```

**Why only find and fail.** We keep no input of a job, so nothing of ours can send one again (a schedule store keeps the input of its schedules, and its scheduler sends those). Which jobs to give up, and how old is too old, depend on what the job is for:
a report that was due at 9 may be worthless at 12, and an email is worth reading late.

### What is stuck

| `reason` (`StuckReason`) | The job | Older than the limit, counted from |
|---|---|---|
| `WORKER_LOST` | `RUNNING`, with a lease that has expired | when the lease ended |
| `NOT_CONFIRMED_QUEUED` | `INIT`, no `queued_at`, never started (`executions` is 0) | when the job was created |

- **`older_than` is required,** and must be more than zero. There is no default. **Why:** only age tells a job that is being sent right now from one that never was.
  For `WORKER_LOST` it must also be well above the time that the queue takes to deliver an unacknowledged message again: a job whose worker was lost is not stuck while its message can still come back, and a fail before that
  ends a job that another worker was about to take over.
- **A job waiting on the queue is not stuck,** however long it waits. **Not taken:** a limit on the waiting time, or one worked out from the average wait. A backlog
  makes healthy jobs wait far longer than usual, and a long wait does not say that the message is lost.
- **A job that has started was queued,** so one that was put back to `INIT` is never `NOT_CONFIRMED_QUEUED`.

### `list_stuck`

`list_stuck(*, older_than, limit=100)` returns at most `limit` jobs, the oldest first: by the time that the age is counted from (the table above). A negative `limit`
raises `ValueError`, as an `older_than` of zero or less does. Each is a `StuckJob` (a frozen Pydantic model):

| Field | |
|---|---|
| `job_id`, `name` | The job |
| `reason` | Why it is listed |
| `trigger` | Its `Trigger`, or `None` for a job without one |
| `can_trigger_again` | Made by `trigger` and `NOT_CONFIRMED_QUEUED`: calling `trigger` again [queues this job](#calling-it-again) |
| `can_resume` | `WORKER_LOST` and `resumable`: once failed, `submit(..., resume_from=job_id)` reuses its finished steps |
| `stuck_before` | The time that the job's age was measured against; `fail_stuck` measures against it again |

- **The flags are as of the listing.** They do not expire at a time: another call, a queue or a worker can change the job at any moment. **Not taken:** a "valid
  until", which nothing could promise.
- **They say nothing about the input.** `trigger` and `submit` need it from you, and a resume also needs the kept results in your result store.
- A job that is listed and left alone is listed again, so more than `limit` such jobs hide newer ones.

### `fail_stuck`

`fail_stuck(jobs)` takes `StuckJob`s, as `list_stuck` returned them, and returns the ids of the jobs that it failed. For each it checks, **in the same step that
writes `FAILED`**, that the job is still stuck for that reason as of `stuck_before`. One that is not (it was queued, taken over, put back, finished, or does not
exist) is left alone, and its id is not returned. No error is raised for it.

A job that is failed gets a `failed` event, error type `Stuck`, and `queued_at` if it is empty (so that `trigger` raises `JobAlreadyExists`, as for any failed
job). Its unfinished attempts are `CANCELLED`, as by `client.fail`. A message of it that arrives later is acknowledged and not run, and a worker that was only
stalled has its writes refused.

- **Why it takes the listed jobs and not ids and a limit.** The limit is given once, and a job cannot be failed by this method unless it is stuck.
- **It is not a lock against you.** A `StuckJob` built by hand is not refused for that, and `client.fail` can already end any job that is not running. The check is there
  for what you cannot see: the job changing between the list and the fail.
- **Failing a trigger job ends its trigger.** `trigger` raises `JobAlreadyExists` for it from then on. To keep it, do not pass it: call `trigger` again.

### What the metadata store does

Two new `MetadataStore` methods, so a metadata store of your own must add them ([persistence](persistence.md#the-metadata-store)):

- `list_stuck_jobs(older_than, limit)`: the jobs of [the table above](#what-is-stuck), each as `(JobRow, StuckReason, stuck_before)`: its row, its reason and the time it was measured against. Where the database has a
  clock, it decides, as for a lease.
- `fail_stuck_job(job_id, reason, stuck_before, error_type, error_hash)`: the check and the `failed` write in one atomic step; says whether it did. For `WORKER_LOST` the
  lease must also have expired by now, so that a `StuckJob` with a later `stuck_before` cannot end a job whose worker is alive.

Both of ours find the jobs with an index of the unfinished ones ([the schema](persistence.md#the-schema)). `created_at` is written by the process that creates the job, so
on Postgres the age of a `NOT_CONFIRMED_QUEUED` job is the database's clock against that one.

**Why not `fail_queued_job`.** It ends any `INIT` job, queued or not. A job that was queued after the listing, or taken over and put back, would be failed while it is
fine.

`testing.check_metadata_store` covers both, a takeover at the same time as a fail among its cases.

### Known limits

- **`NOT_CONFIRMED_QUEUED` does not mean that no message exists.** If `submit` sends and then cannot write `queued_at`, or a job was queued by 0.2, which wrote none,
  a job that is waiting on the queue is listed, and failing it drops its message.
- **A job that was created in your database and never submitted or started** (`metadata_store.create_job`, or a process that died before `run_job` started it) is listed too: nothing
  sets it apart.
- **A send that is slower than your limit** counts as stuck. Choose a limit well above the time that a send can take.
- **Do not call `trigger` for a job while you fail it.** The fail can win while the message is on its way, and the message is then dropped. A scheduler calls `trigger` by itself, so you cannot keep to this for
  the latest run of a schedule: fail a scheduled job only once a newer run has replaced it, and the scheduler no longer calls `trigger` for its time.
- **A queued job whose message was lost is not found.** End it with `client.fail` if you know of it.

The guide says what the spec says first: this is for jobs on a queue, with a client and workers, and not for jobs that run in your own process. The [guide](../submitted-jobs.md#stuck-jobs), [a recipe](../recipes/finding-and-failing-stuck-jobs.md) and the skill have it. The book chapter [events and schedules](../book/05-in-production/07-events-and-schedules.md) covers triggers, schedules and stuck jobs together.

## Job events

The worker, the client and `run_job` all change a job's status, and every change is an **event**, for anyone who wants to follow
a job. Events are metadata only: no content (content goes out only through [an observer](observability.md)).

```python
class JobEvent(BaseModel):  # frozen
    seq: int  # monotonic
    job_id: str
    type: Literal[
        "queued", "running", "succeeded", "failed", "cancelled", "cancel_requested", "lost"
    ]  # "lost": a takeover, see several workers
    status: Status
    error_type: str | None
    error_hash: str | None
    at: datetime
```

**The database writes the event in the same transaction as the status change** (the outbox pattern), not the worker after it: a crash
cannot leave a change without its event, and every change makes exactly one event whoever makes it. `insert_job` writes `queued`,
`set_job_status` writes the event of the new status, and `request_job_cancel(job_id)` sets the flag and writes `cancel_requested`.
`list_job_events(job_id, after, limit)` reads them, and `poll_job_events(job_ids, after)` reads those of several jobs in one query (what the one reader asks for). These are methods of the `MetadataStore` abstract class, and its conformance kit covers them. `insert_job` writes `queued`, and a job going back to `INIT` writes `queued` again. After the commit the database **publishes** the event to the listeners in its own process.

**`client.events(job_id, after=0)`** is an async stream: it replays the stored events after a sequence number, then goes live, and
ends after a final event. A listener that starts late misses nothing, and one that reconnects resumes from its last `seq`.

**An event written in this process only wakes the reader**, which reads the table at once: every event reaches a stream from the table,
in `seq` order. It is not handed to the streams directly, because it could then overtake an event of another process that had not been read, which
the stream would drop.
`wait` reads the status and, if the job is not final, consumes the stream, so there is no gap between checking and listening.

**How it is delivered.** **One reader task for each `MetadataStore` object** reads the events table, with one query for every open stream, and fans out
to them: a hundred open connections cost one query. In the same process the metadata store wakes it when the transaction commits, so it reads at once,
without waiting out its delay. Two reads are at least 10 ms apart, so a burst of commits is taken together and does not cost a read each. For events
of other processes it polls, with a growing delay. A read that fails is tried again after the delay, or at the next wake. The polling is inside the library, in one place.

**SSE is the only streaming protocol.** `sse.encode(events)` turns the stream into server-sent events and `sse.HEADERS`
has the headers:

```
id: 12
event: running
data: {"seq":12,"job_id":"…","status":"RUNNING","at":"2026-11-20T10:00:01Z"}
```

`id` is the sequence number, so a browser that reconnects sends `Last-Event-ID` and the stream resumes after it. A comment line goes
out every 15 seconds to keep the connection open, and the stream ends after a final event. featherweight runs **no server**: the
user's API sends the response (a `StreamingResponse` in FastAPI, about a dozen lines, in the example). No WebSockets, one job per
stream, no stream of all jobs.

## Decisions

- **Reliability before speed:** a job must run, and a short delay does not matter. The same holds for a triggered or a scheduled job: it runs about when it is due, not at that exact moment (a 9:00 job may run at 9:03).
- **Everything is passed, nothing is kept:** inputs in the message, results in the user's store, and the metadata in ours.
- **A job is a declared class,** registered with the worker by name, with a decorator as sugar. An agent can be a job.
- **`jobs_lookup` is a fallback, not a registry:** `jobs` is tried first, and the lookup is called only for a name `jobs` does not have. The worker
  checks the name and the hash of what it returns, and caches nothing. Finding a user's definition and building its class is the platform's
  code, because where definitions live is its decision, as with the result store and the queue.
- **`JobQueue` is an abstract class** with sqlite as our only product implementation and a conformance kit; the user brings Redis,
  SQS or anything else.
- **`nack` has no flag** ([why](#nack-gives-the-message-back)): a message that is not acknowledged comes back, and when, how often and what then are the queue's.
- **A worker keeps running when its queue fails:** it logs and retries, as for a failed heartbeat.
- **A message is acknowledged only when there is nothing left to do,** and a job that did not finish is given up one way, whatever stopped it.
- **Client and worker are independent:** the queue and the metadata store are their only connection.
- **A failed job is not retried by the worker;** the user resumes it. A failed job is an outcome, not a delivery failure.
- **A lost job result fails the job;** a lost step result only reruns the step.
- **Events are written by the metadata store, in the transaction of the status change,** and streamed with SSE only.
- **Polling is centralised, not removed:** one reader per process, behind `events()`.
- **Cancel:** a queued job is marked and skipped; a running job's flag is checked by the worker about every second.
- **Shutdown:** a grace period, then cancel and requeue.
- **A lease on the queue (built, #104) and one on the job (built, #105):** the queue's keeps the message, the job's keeps the job exclusive. Heartbeats are
  in-place updates. A lost lease puts the job back to `INIT`, and `FAILED` comes only when the user's policy runs out.
- **A takeover is the same job with `executions` + 1,** not a new job: the client holds the id, and its events, its cancel and its result
  are all keyed by it. A resume is a new job; a takeover is not, and both reuse finished steps with one mechanism.
- **The write is checked against the owner,** not against a clock.
- **Job timeout, default ten minutes.** Redelivery limits are the queue's, except for ours.

## Later

- **An event channel as an abstract class,** like `MetadataStore`: Postgres `LISTEN/NOTIFY`, Redis pub/sub or a cloud broker would remove
  the polling across processes. Pub/sub is vendor-specific and not available everywhere, so we do not write one per vendor now.
  If it is wanted, it is one abstract class behind the same `events()`, with a conformance kit.
- **A worker-level limit on redeliveries:** the queue's business, so there is none.
- **Background jobs:** [their own spec](background-jobs.md), built on jobs and the job events.

## Not supported

- **A durable queue we ship** beyond sqlite, and a pub/sub channel.
- **Automatic retry of a failed job.**
- **A sweeper that runs by itself,** and finding a queued job whose message was lost ([stuck jobs](#stuck-jobs) are found and failed when you ask).
- **A worker that finds jobs by itself.** `jobs_lookup` is the platform's code, and the worker scans nothing.
- **A worker registry, priorities, autoscaling,** and a broker of our own. The worker schedules nothing: the [scheduler](scheduler.md) is its own object.
- **Fencing the user's stores and the effects of their code:** only our own writes are checked.
- **Progress with content** in events, and a stream of all jobs.
- **A server, a router or WebSockets.** The example shows an SSE endpoint.
- **Pruning events:** the table grows, and pruning is the user's for now.

## Tests

No live model call. Fake models, `MemoryQueue`, the dict result store.

- **The job class:** the contract, the hash, an agent as a job, a streaming agent refused, `@job`.
- **`nack`** (built, #297): a `nack`ed message comes back after the pause and not before, with a higher count; `SqliteQueue` marks it `dead` and fails its job on
  the last allowed delivery, also after the job's lease when that is still alive; the kit fails a queue that drops a `nack`ed message; a worker whose handling
  raises gives the message back.
- **The worker's other rules** (built, #298, [test_worker_failures.py](../../tests/test_worker_failures.py)): a worker whose metadata store fails once while it starts a job does not lose the job, before and after the job is taken, also when the step committed and then raised; an error of the database during a run puts the job back, and does not fail it, while an error of the job's own does; a job that cannot be put back keeps its message; a worker whose queue raises on `receive`, `ack` or `nack` goes on; a task is cancelled once; a takeover, `client.fail` and `SqliteQueue` leave no attempt `RUNNING`; a taken-over job whose cancel was requested is not run.
- **A message of a job that is running** (built, #295): on `MemoryQueue` and `SqliteQueue`, it is not acknowledged, whether this worker or another runs the job, also when the
  start was lost to another worker; one that comes back before the dead worker's job lease ends comes back again, and the job is taken over and finishes.
- **The queue:** `check_queue` against `SqliteQueue` and `MemoryQueue`, two receivers on one queue; the input hash of a received message is that of what was sent, and
  the kit fails a queue that changes the input in a way `==` does not see.
- **`client.trigger`** (built, #288, [test_trigger.py](../../tests/test_trigger.py)): each row of [the retry table](#calling-it-again); what `Trigger` refuses; one job for a trigger, and another for another name, source, id or time; a send that is
  refused, and a process that dies before and after the send; two calls at once, with equal and with different inputs, on sqlite and Postgres, and one run; a retry with another input, definition, identity and resume options, with the row
  updated before the send; an older call that does not mark the job queued; a job that cannot resume from itself; observers on every send; `submit` setting `queued_at`.
- **A message of a trigger job** ([a second message](#a-second-message)): two messages for one job, with equal and with different inputs, one after the other and at the same
  time, and one run; an outdated message changes nothing, whatever would have failed the job, and also when the job's input changes between the check and the step; a start,
  a takeover and each failure set `queued_at`; a job without a trigger is not checked. **A worker that cannot run a job** (an unknown name, a slow lookup, an input or an identity that
  does not fit) leaves a job that was cancelled meanwhile `CANCELLED`, one that another worker finished `SUCCESS`, and one that another worker is running `RUNNING`, with and without a
  trigger; and after a takeover it fails the job only while it owns it.
- **Stuck jobs** (built, #314, [test_stuck.py](../../tests/test_stuck.py), and the `MetadataStore` conformance kit): each reason, and its age on both sides of the limit; a waiting job, a job in your process and one put back to `INIT` are not listed; the flags; `limit` and the order;
  `fail_stuck` after the job was queued, taken over, put back or finished (left alone); a takeover at the same time as a fail, on sqlite and Postgres; the event, the error type, the attempts, and `trigger`
  afterwards.
- **Events:** every status change makes exactly one event, whoever makes it; a late listener replays; the same-process wake-up; a
  writer and a reader on one file in two processes; one reader serving many streams; the stream ends at a final event; the SSE
  format and `Last-Event-ID`; the `MetadataStore` conformance kit on sqlite and Postgres.
- **Several workers:** `check_queue` with a short lease (built, #104: a message comes back with a higher count, `extend` keeps it, an acknowledged one
  does not, a stale delivery changes nothing); `SqliteQueue` with `FTW_QUEUE_MAX_DELIVERIES` (dead, and its job `FAILED`); two workers, one killed mid-job: the other takes the job over,
  `executions` is 2 and the events read queued, running, lost, running, succeeded; a duplicate delivery of a live job is left alone; a stalled
  worker that wakes up loses its job quietly and writes nothing; the heartbeat keeps a long job alive; a takeover of a resumable job reuses its finished steps (and one that is not resumable reruns them), and
  never its own execution's; `client.fail` on an `INIT` job, and on a final one; the timeout fails a hung job (in the worker and in `run_job`).
- **`jobs_lookup`:** it is not called for a name `jobs` has; a name `jobs` lacks is looked up, and the class it returns runs (an agent class too);
  `None` is `UnknownJob`; a lookup that returns another name, a job whose hash is not the one recorded at submit, and a lookup that raises each
  fail the job with `JobLookupError` and do not run it; a lookup that ignores the hash runs a job whose definition did not change; an empty `jobs`; the identity reaches the lookup.
- **The timeout and the name:** a lookup that sleeps past a short timeout fails the job with `JobLookupError`, is not asked again, its message is acknowledged and the next job runs (also one that is in `jobs`); a lookup that raises its
  own `TimeoutError` is a lookup that raised; unset, the timeout is 15 seconds, and a bad value is a `ValueError` that names the variable; a name with `/`, with `..`, empty or starting with a digit fails with `UnknownJob`
  without the lookup being asked, and the text does not hold the name.
- **The identity** ([the spec](identity.md#tests)): a job submitted with an identity whose tool reads it on a worker; a message without one for a worker whose type does not allow `None`, and one
  that does not validate, one whose kind the type does not have, and one with no kind, fail the job without running it; a worker whose type its runner does not accept is refused when it is built; `check_queue` and the identity and its kind.
- **The client and the worker:** submit, status, wait, result; a failing enqueue; every cancel case, in the same process and from
  another; success, failure, an unknown job, an invalid input, a failing result store, a skipped cancelled job; shutdown with the
  grace period and the requeue; concurrency; resuming through `submit`; and a client in one process with a worker in another.

## The work

| Issue | |
|---|---|
| [#71](https://github.com/aadhithya/featherweight/issues/71) | The epic |
| [#72](https://github.com/aadhithya/featherweight/issues/72) | The `Job` class, `JobContext`, the job columns and `CANCELLED` |
| [#73](https://github.com/aadhithya/featherweight/issues/73) | The `JobQueue` abstract class, `SqliteQueue`, `MemoryQueue` and the kit |
| [#74](https://github.com/aadhithya/featherweight/issues/74) | Job events and SSE |
| [#75](https://github.com/aadhithya/featherweight/issues/75) | `JobClient` |
| [#76](https://github.com/aadhithya/featherweight/issues/76) | `JobWorker` |
| [#77](https://github.com/aadhithya/featherweight/issues/77) | The `@job` decorator |
| [#78](https://github.com/aadhithya/featherweight/issues/78) | The guide, an example and the skill reference |
| [#285](https://github.com/aadhithya/featherweight/issues/285) | The epic for [triggers](#triggers), with #286 to #289 |
| [#316](https://github.com/aadhithya/featherweight/issues/316) | The epic for [stuck jobs](#stuck-jobs): #314 the metadata store and the client, #323 the documentation |
| [#103](https://github.com/aadhithya/featherweight/issues/103) | The epic for several workers (see [several workers](#several-workers)), with #104 to #108 |
