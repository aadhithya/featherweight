# Jobs

Status: implemented. How to use it is in [jobs.md](../jobs.md), [persistence.md](../persistence.md). The code is
[db.py](../../src/featherweight/db.py) (the abstract class, the records and rows), [sqlite.py](../../src/featherweight/sqlite.py),
[migrations.py](../../src/featherweight/migrations.py), [jobs.py](../../src/featherweight/jobs.py) and [log.py](../../src/featherweight/log.py). The
run log holds metadata only: see the [persistence spec](persistence.md) for why, and for [`PostgresMetadataStore`](../../src/featherweight/postgres.py).

Jobs can also be submitted to a queue and run by a separate worker: see the [submitted jobs spec](submitted-jobs.md).

- [Goal](#goal)
- [Jobs](#jobs)
- [Running a job class](#running-a-job-class)
- [The run log](#the-run-log)
- [Statuses](#statuses)
- [Logging](#logging)
- [Decisions](#decisions)
- [Not supported](#not-supported)
- [Tests](#tests)

## Goal

Every attempt of every agent is on record, tied to the job it belongs to and to the agent that launched it, so that a
failed pipeline can be diagnosed from its rows, and replayed against them, without new model calls. A pipeline that is declared and recorded is a
**job**.

## Jobs

A job is a pipeline. It is declared as a `Job` class ([submitted jobs](submitted-jobs.md#the-job)), and it runs either in your
process or on a worker. `run_job(runner, job, input, *, job_id=None, resume_from=None, resumable=False)` runs it in your process:

1. creates the job (or uses `job_id`, which must exist), with the job's name, version, hash and the hash of the input, and starts it
   (`start_job`, the same compare-and-set step as a worker's), so it is `RUNNING`;
2. runs `job.run(ctx, input)`, where `ctx`, a `JobContext`, runs the job's agents ([what a job's context gives](submitted-jobs.md#what-a-jobs-context-gives));
3. writes the output through the runner's result store, if it has one, and marks the job `SUCCESS`, or `FAILED` with the error; it
   returns a `JobOutcome` (`job_id`, `status`, `result` (the output model) on success, `error` on failure).

- `job` is a `Job` class, or a plain (non-streaming) agent class, as for `submit`; the input must be an instance of its input model
  (`TypeError` otherwise). A plain function is not a job: `@job` makes one from it.
- A job that raises is a **failed outcome**, not an exception. The error is `ExceptionType: message`, up to 2,000 characters. On a worker, an error of the run log is not the job's: the job is given back
  ([the worker's two rules](submitted-jobs.md#nack-gives-the-message-back)). In `run_job` it fails the job like any error.
- A cancelled task marks the job `CANCELLED` and re-raises the cancellation. **A known limit:** a cancel that lands while the final status is being written does not cut it off, so the job keeps the status that was written (`SUCCESS`, say), while the observers record `CANCELLED`. This holds from the first step: a cancel that lands while `run_job` creates or takes the job (before the
  pipeline starts) ends a job of this call that is still `INIT` or `RUNNING` as `CANCELLED` (the job it created, or the one it was given and has not started), and leaves a job that
  has ended, or that another worker has, alone. A cancel that lands while the job is being created, before `run_job` has its id, can leave a job `INIT` that nothing runs.
- **The write of a final status is retried** (built, [#299](https://github.com/aadhithya/featherweight/issues/299)): `SUCCESS`, `FAILED` and `CANCELLED` of a job that ran, in your
  process and on a worker. It is tried 4 times, 2 seconds apart (constants, `FINAL_WRITE_TRIES` and `FINAL_WRITE_PAUSE`; there is no setting). Before each new try
  the job is read: if the earlier write went through, there is nothing more to do (a second write would find the job not `RUNNING` and report it lost). A read that
  fails uses up the try. `LookupError`, `ValueError` and `JobLost` are answers of the `MetadataStore`, and are not tried again. Only this write is retried: others, such as
  creating a job, are not safe to repeat. Nor are the writes a worker makes for a job that it does not run (one it cannot run, or a takeover of a job whose cancel was
  requested): their message comes back. It needs nothing new of a `MetadataStore`.
- **A cancellation does not cut off the write of a job's end** (built, #299): in your process, a task that is cancelled during the tries is cancelled once they are
  over, and if every try failed, the database's error is raised instead. A worker does not cancel a job any more once it is writing its `SUCCESS` or `FAILED`
  ([cancelling](submitted-jobs.md#cancelling)).
- **If the final status cannot be written** after that (built, #299), a job in your process (`run_job`, or a background job that runs here) is marked `FAILED`
  instead, tried once; the error is raised as before. The same holds for any error that leaves such a job unfinished, as a database read before it starts: a job
  that was never started (`INIT`) is failed too, and one that someone else started is left alone. If that write fails too, it is logged
  (`job_left_unfinished`) and the row stays `RUNNING` (or `INIT`). A job on a worker is not
  failed for this: it is put back to run again ([the worker's two rules](submitted-jobs.md#nack-gives-the-message-back)).
- A job that was cancelled before it could start is not run: the outcome has the status the job has, no result, and an error that says so.
- `run_job(..., resume_from=old_job_id)` and `metadata_store.create_job(name, resume_from=old_job_id)` create a **new** job that
  records `resumed_from` (an unknown job raises `LookupError`; `run_job` refuses `job_id` and `resume_from` together).
  See [resuming a job](#resuming-a-job).
- To run in the background and hand the caller the id first: `metadata_store.create_job`, then
  `asyncio.create_task(run_job(runner, job, input, job_id=job_id))`.
- `set_job_status` keeps `error` only for `FAILED`, and sets `completed_at` only for `SUCCESS` and `FAILED`. A job that
  does not exist raises `LookupError`.

## Running a job class

A job is one thing: a declared class, and it runs in your process or on a worker.

```python
@job
async def summarise(ctx: JobContext, input: In) -> Out: ...


outcome = await run_job(runner, summarise, In(...))  # you run it, in your process
job_id = await client.submit(summarise, In(...))  # a worker runs it
```

- **Parity.** The only difference between running a job in your process and on a worker is **who runs it, and where**. One function,
  `execute_job`, is used by `run_job` and by the [worker](submitted-jobs.md#the-worker): it runs the started job, writes the result, sets the
  final status and so writes the events. So both write the same job row, hashes and events (`events()` cannot tell them apart); write the
  result to the result store **if there is one** (`run_job` uses the runner's, the worker its own), and keep nothing if it is `None`
  (`run_job` still returns the output); resume the same way; and fail the same way. A job whose output cannot be kept fails, because
  the output is its product.
- **What stays different:** a submitted job's input is JSON, because it crosses a queue; in your process it is the model as you built it. A
  submitted job is cancelled through the database (`client.cancel`), and one in your process by cancelling its task. The worker also settles
  the queue's message, and puts a job back on the queue when it shuts down.
- **No file, no service:** `SqliteMetadataStore(":memory:")` ([persistence](persistence.md#the-metadata-store)) runs it all in memory.
- **Observers.** That one function enters the observers' `job` scope around the pipeline and finishes it with the status and the error
  type, so both report the same ([the runner](runner.md#observers)); a worker also gives it the message's trace context.
- **Streaming agents** cannot be jobs, as before.
- **`trace_context`** is an optional argument of `run_job`: the carrier of the trace of whoever started the job (a runner that starts a background job
  here), which the job's scope joins. It is empty otherwise.
- **A job run in your process has an owner and no lease:** `run_job` starts it as `process-<id>` (`executions` 1) and every write to it is conditional on that owner, as a worker's are
  ([several workers](submitted-jobs.md#several-workers)); nothing renews a lease or takes the job over, so it has none to lose.
- **The timeout** (`Job.timeout`, default 600 seconds) applies to both: it is in the shared function ([several workers](submitted-jobs.md#several-workers)).
- **Tests:** the same job run both ways gives the same row, hashes, events and result; `:memory:`; `results=None`; resume; a failing and a
  cancelled job.

**A job has a version,** as an agent has: `Job.version`, set by hand when the pipeline's behaviour changes (`@job` takes `version=`, default
`"1"`). It is stored on the job (`jobs.job_version`) and the job's trace carries it. **A pipeline's code is not hashed:** arbitrary Python
cannot be fingerprinted in a way that means anything (closures, imports, everything they call). `job_hash` covers the declaration: the name,
the version and the two models. The code release is the user's, as the OpenTelemetry resource attribute `service.version`.

## Resuming a job

Resume is a feature of jobs only: a function that is not a job cannot be resumed ([groups](runner.md#groups)).

A resume is the user running a job that **ended** again, as a **new** job. (A job that did not end, because its worker died, is taken over by another worker as the **same** job: [several workers](submitted-jobs.md#several-workers). Both reuse finished steps with the mechanism below.)

A pipeline that failed at step 2 is run again with `resume_from=<failed job>`, if the failed job was created `resumable=True`
(decided before it ran; otherwise nothing was kept and `create_job` raises). This is replay with memoised agent calls, not
pausing: the pipeline's own code, loops and decisions run again, and the runner answers a run from the old job's
kept results when it can ([runner](runner.md#resuming) has the rules). A job created with `resume_from` is resumable too. The new job's trace has every step: a reused step
is a `SUCCESS` row with zero tokens and `reused_from_attempt_id` pointing at the original, so the totals of the new job
count only the calls it made. The old job is not changed.

The limits:

- **The code between agents must be deterministic** (no clock, no `random`, no unordered iteration). It is the user's code
  and the user's responsibility; nothing checks it. If it takes another path, the inputs change, nothing matches, and the
  agents run again.
- **State kept in memory is not used for resumption**; the result store is. A reused step does not run, so what it kept in memory is not rebuilt.
- **Side effects** of tools in the failed job are not undone or repeated. An agent that failed halfway runs whole.
- **Rows from before `agent_hash`** existed are never reused. Neither are `FAILED`, `INIT` and `RUNNING` rows.
- **A reference stands for the file behind it.** A step is reused for the same input and identity, so for the same reference even if the file it points to has changed.
  When that matters, put a version or a hash in the reference ([files for agents and jobs](attachments.md#files-for-agents-and-jobs)).
- **Depth 1 only.** Sub-agent runs are not looked up. A parent that succeeded is reused whole; one that failed runs again
  with its children. Child reuse is not included.

## The run log

The orchestration, and no data. `MetadataStore` is an abstract class (see the [persistence spec](persistence.md#the-metadata-store)), and `SqliteMetadataStore`
(a file, `FTW_DB_PATH`, default `featherweight.db`) implements it for local development. Records go in (`AttemptRecord`, `AttemptFinish`) and rows come out
(`JobRow`, `AttemptRow`) as frozen Pydantic models, so the same constraints hold for every implementation; timestamps are timezone-aware
`datetime`s. The tables are made by numbered migrations ([persistence](persistence.md#migrations)); a database from before migrations is refused
(`SetupError`). There is **no input, output, message or error text in any table**, except the queue's message until it is acknowledged. The
columns of every table, their types and constraints are in [the schema](persistence.md#the-schema). What they record:

- **`jobs`:** one row per job. A job made without a job class has no `job_hash` and no `input_hash`.
- **`job_events`:** one row for every change of a job's status, written in the same transaction as the change.
- **`attempts`:** one row **per attempt**, so a retry is visible and a failed attempt keeps its error. `run_id` is shared by the
  attempts of one `run()` call. `agent_hash` covers the whole agent declaration, input and output schemas included ([agents](agents.md)).
  `system_prompt_hash` and `tools_hash` say what changed between two runs. `input_hash` and `output_hash` are of the canonical JSON (a streaming
  run: of the `ChatInput` and of its text). A failed attempt records the class of the exception and the hash of its message: the text can quote
  data, so it is in the logs and the result, never the log.

`completed_at - started_at` is the run, and `started_at - created_at` the wait for a slot. A reused run, or one cancelled while queued, has no
`started_at`. The whole launch tree of a job is one query on `parent_attempt_id` and `depth`, and the indexes on the job, the run, the
parent and `(job_id, agent_hash, input_hash)` (the lookup for reuse) keep the queries cheap.

## Statuses

| Status | Jobs | Attempts |
|---|---|---|
| `INIT` | Created | Created, waiting for a concurrency slot |
| `RUNNING` | The pipeline runs | Holds a slot and runs |
| `SUCCESS` | The pipeline returned | The output validated |
| `FAILED` | The pipeline raised, or was cancelled | The attempt failed |
| `CANCELLED` | The task running the pipeline was cancelled (`run_job`), or the job was cancelled before it ran | The attempt was cancelled: the task that awaited it was cancelled, a launched agent whose parent was, or a [streaming](streaming.md) run that was stopped. Or its execution was lost and it was never finished ([the worker's two rules](submitted-jobs.md#nack-gives-the-message-back)) |

`finish_attempt` accepts only a terminal status (`SUCCESS`, `FAILED` or `CANCELLED`).

**A `FAILED` job is over and did not succeed.** It does not run again: to try again, make a new job, for example by [resuming](#resuming-a-job) it. A job is marked `FAILED` only when nothing can still run it (the
known exceptions are in submitted jobs: [a send that raises after the queue took the message](submitted-jobs.md#what-the-statuses-mean), and [a second message](submitted-jobs.md#a-second-message)).

**An `INIT` job that a client made** (`submit` or [`trigger`](submitted-jobs.md#triggers)) has `queued_at` too, the time it was first confirmed to be on the queue:

| An `INIT` job | Meaning |
|---|---|
| `queued_at` set | waiting for a worker |
| `queued_at` empty | not confirmed to be queued: still being sent, the send failed, or the process died. Calling `trigger` again [handles all three](submitted-jobs.md#calling-it-again) for the job of a trigger |

A job that never goes on a queue (`run_job`, a background job that runs here) has no `queued_at`.

## Logging

`setup_logging()` sends `featherweight.*` logs to stdout as plain text (`time level logger key=value ...`). The level is the
argument, else `FTW_LOG_LEVEL`, else INFO. Calling it twice adds one handler. The libraries only use
`logging.getLogger(__name__)`; entry points call `setup_logging`.

The events: `db_connected`, `db_migrated`, `job_created`, `job_status`, `job_started`, `job_finished`, `job_failed`,
`job_cancelled`, `job_status_not_written`, `job_left_unfinished`, `job_not_failed`, `attempt_created`, `attempt_running`, `attempt_finished`, `run_reused`, `run_reuse_rejected`, and the runner's lines ([runner](runner.md#logging)).
Failures log at warning or error.

## Decisions

- **sqlite for the run log, and OpenTelemetry as an observer.** The log is small: two tables, no collector, no account. A real
  deployment sends traces to its own backend through an observer ([observers and OpenTelemetry](observability.md)), and the
  log stays the source of truth.
- **One row per attempt**, so a retry is visible, and a failed attempt keeps its error.
- **The prompt is recorded as a hash**, not as text: enough to tell two runs apart, and it keeps secrets and size out of
  the table.
- **Inputs and outputs are not in the log.** It keeps metadata only ([persistence](persistence.md)); content leaves only through an observer that asks for it.
- **A failed job is a value** (`JobOutcome`), the same rule as for a failed run.

## Not supported

- Exporting traces from the log. That is an observer ([observers and OpenTelemetry](observability.md)), not a table.
- Rows for tool calls. Skill reads and MCP calls are log lines only.
- Redaction of inputs and outputs, and retention or cleanup.
- Several processes writing one database.
- Resuming from a crash inside the pipeline's code, mid-step. The code runs again; runs are answered from the log.
- Reusing the runs of sub-agents.

## Tests

[test_db.py](../../tests/test_db.py) (tables, statuses, ordering, the foreign key, reopening, migration), [test_jobs.py](../../tests/test_jobs.py)
(`run_job`, failures, cancellation), [test_resume.py](../../tests/test_resume.py) (resuming a job), [test_log.py](../../tests/test_log.py), and the log rows in
[test_runner.py](../../tests/test_runner.py) and [test_subagents.py](../../tests/test_subagents.py).

The final status ([test_final_status.py](../../tests/test_final_status.py)): a write that fails once is retried and recorded; one that went through but raised is
not written twice nor reported lost; when every try fails, a job in this process is marked `FAILED`, and a worker puts it back; a read that fails before a job
starts fails it; a cancel, a shutdown and the heartbeat during the pauses.
