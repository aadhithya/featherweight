<!-- Copied from docs/production-stack.md by scripts/build_skill.py. Edit the original, not this file. -->

# A production stack

[![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)

featherweight is the harness. The infrastructure is yours. This page is one coherent, production-shaped way to put the pieces together,
and what to reach for in each place.

> **This is a suggestion, and one way of many.** Every component here can be swapped for whatever you want or already run, and your own
> stack always wins over this page. featherweight requires none of these choices: it asks only that what you plug in implements its interface
> (a `MetadataStore`, a `JobQueue`, a `ResultStore`, an `Observer`). Use Redis where it says Postgres, keep results in object storage, run workers on a
> platform of your choice: it is all your call.

```mermaid
flowchart LR
    user([your users]) --> api["your API<br/>JobClient"]
    api -->|enqueue| queue[("job queue<br/>yours")]
    queue -->|receive| w["workers (as many as you need)<br/>JobWorker + AgentRunner"]
    api -->|status, events| metadata_store[("metadata store<br/>PostgresMetadataStore")]
    w -->|status, events, leases| metadata_store
    w -->|results| store[("result store<br/>yours")]
    api -->|results| store
    w -->|model calls| models["model providers"]
    w -.->|spans| otel["OpenTelemetry collector"]
    otel -.-> backend["your observability<br/>or evaluation platform"]
```

## What to use where

| Piece | What featherweight ships | A good choice (swap it freely) |
|---|---|---|
| **Metadata store** (jobs, events, the run log, leases) | `SqliteMetadataStore` and `PostgresMetadataStore` | **Postgres**, in anything that is not a toy. The API and every worker point at the same one, and each process holds up to 5 server connections ([the connection pool](persistence.md#the-connection-pool-of-postgres)): count them against the server's limit. sqlite is for local work: one machine, one file. |
| **Job queue** | `SqliteQueue` (one machine) and `MemoryQueue` (tests) | **Implement `JobQueue`** over what your environment already runs. Good choices: Postgres (a table with `SELECT ... FOR UPDATE SKIP LOCKED`, and `LISTEN/NOTIFY` to wake a worker), Redis streams, or a cloud queue (SQS, Pub/Sub). We do not ship these: they are thin and specific to where you run. The interface asks for a lease, `extend` and a delivery count, which these already have: see [your own queue](submitted-jobs.md#your-own-queue). |
| **Result store** | `SqliteResultStore` | **You own the schema.** Keep only what you need for resume, audit and your product. A table in Postgres is the usual start. For large outputs, keep the output in object storage (S3, GCS) and store a reference. See [persistence](persistence.md). |
| **The API** | none: featherweight runs no server | Your web framework (FastAPI, for example). It submits with `JobClient` and streams a job's events to the browser over SSE (`sse.encode`). |
| **Workers** | `JobWorker` | The same image as the API, a different command. Run as many as you need: a worker that dies loses its lease and another takes the job over. Give long jobs a `timeout`. |
| **Observability** | `OTelObserver` | Send spans to an OpenTelemetry collector, and from there to the backend or evaluation platform you already use. Content stays off unless you turn it on. See [observability](observability.md). |
| **Models** | Gemini, Gemma, Claude, OpenAI, or your own provider class | Provider keys from your secrets manager, as environment variables. |

## The wiring

A sketch. `MyQueue` and `MyResultStore` are the two classes you write.

```python
import os

from featherweight import AgentRunner, JobClient, JobWorker, OTelObserver, PostgresMetadataStore

# the same in every process
queue = MyQueue(...)  # your JobQueue
results = MyResultStore(...)  # your ResultStore

# the API process
async with PostgresMetadataStore(os.environ["DATABASE_URL"]) as metadata_store:
    client = JobClient(metadata_store, queue, results, observers=[OTelObserver()])
    job_id = await client.submit(summarise, Report(text=text))  # then follow it: client.events(job_id)

# a worker process
async with PostgresMetadataStore(os.environ["DATABASE_URL"]) as metadata_store:
    runner = AgentRunner(metadata_store, results=results, observers=[OTelObserver()])
    await JobWorker(metadata_store, queue, runner, jobs=[summarise], results=results).run()
```

If your tools act for a user, declare the `identity_type` on the runner and on the worker (the runner's must accept the worker's; the client's is optional), and pass `identity=` to `submit`: the identity travels in the queue message, so keep it small and keep
secrets out of it, and secure the queue as you secure the input ([who is asking](agents.md#who-is-asking-the-identity-of-a-run)). If users define their own agents, a worker finds them with `jobs_lookup`
([jobs that are not declared in code](submitted-jobs.md#jobs-that-are-not-declared-in-code)).

If a webhook, an inbox or a schedule starts the job, call `client.trigger` in place of `submit`, so that one event makes one job ([`trigger`](submitted-jobs.md#one-job-for-one-event-trigger)). For schedules, run [the scheduler](scheduler.md) as a process of its own with a `PostgresScheduleStore` or a store over your own table,
or keep the clock you have ([other schedulers](scheduler.md#other-schedulers)).

## Before you rely on it

- **Check what you wrote.** Each piece you implement has a conformance kit in `featherweight.testing`: `check_queue`, `check_result_store`
  (and `check_metadata_store` and `check_observer`). Run them in your own tests.
- **Sweep for stuck jobs.** A job whose message was never sent, or whose dead worker's message never came back, stays unfinished until you fail it: run [`list_stuck` and `fail_stuck`](submitted-jobs.md#stuck-jobs) on a schedule.
- **A job must be safe to run twice.** A queue delivers at least once, and a worker can be lost mid-job: see
  [several workers](submitted-jobs.md#several-workers).
- **Where your data lives is your decision.** featherweight stores metadata and nothing else: status, tokens, timing, hashes. Inputs, outputs
  and results are in the queue, the result store and the schedule store you chose, under your own retention and access rules.

To see the same shape run on one machine, the finished project of [the book](book/README.md) submits jobs to two workers over a sqlite queue.
