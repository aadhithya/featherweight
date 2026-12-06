<!-- Copied from docs/persistence.md by scripts/build_skill.py. Edit the original, not this file. -->

# Persistence: what is kept, and what is not

[![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)

featherweight keeps **the state of the orchestration**, and none of **the data** that flowed through it. The run log says what
ran, in what order, with what outcome, at what cost. It never holds an input, an output, a message or the text of an error. Where
data has to be kept for a feature ([resuming a job](jobs.md#resuming-a-job)), you provide the place.

> The design is in the [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md).

- [What the run log holds](#what-the-run-log-holds)
- [A result store of your own](#a-result-store-of-your-own)
- [Choosing a metadata store](#choosing-a-metadata-store)
- [The connection pool of Postgres](#the-connection-pool-of-postgres)
- [Migrations](#migrations)
- [Adding another metadata store](#adding-another-metadata-store)
- [Tenants](#tenants)

## What the run log holds

| Kept | Never kept |
|---|---|
| Jobs: status, timing, whether a retry points to an earlier job | The input of an agent |
| Every attempt: agent, model, status, tokens, timing | The output of an agent, or the result of a job |
| The launch tree (which agent launched which) | The messages of a conversation |
| Hashes of what was declared, given and produced | The words of a prompt or a tool result |
| The type of an error, and a hash of its message | The text of an error, and the names of tools |

A hash says that something changed without saying what it was: `agent_hash` (the whole declaration, input and output schemas
included), `system_prompt_hash` (so that you can see *the prompt* changed), `tools_hash`, `input_hash`, `output_hash` and `identity_hash` (the hash of who the run was for: the identity itself is not kept). A failed
attempt keeps `error_type` (the class, such as `ValidationError`) and `error_hash`, because a message can quote data. You still get
the error text in the `AgentResult` you are returned, in the logs, and (for a streaming run) in the `RUN_ERROR` event. The columns
are below.

Content leaves featherweight in two ways only: in what `AgentRunner.run` returns to you, and through an **observer** that asks for it
([observability](observability.md)): never into the run log. The two exceptions are the sqlite queue and the sqlite result store, for
local work: they hold a submitted job's input until a worker acknowledges it, and its result. For a deployment those are yours
([a production stack](production-stack.md)). A [schedule store](scheduler.md#what-is-kept) also keeps content, the input and the identity of each schedule, in tables of
its own that you choose and can replace.

### The tables

Two tables record everything. `jobs`: id, name, status, whether it is `resumable`, `resumed_from` (the job this one resumes, or
empty), for a submitted job its `job_hash` and `input_hash`, `cancel_requested`, the error's type and hash, and when it was created,
started and completed. `queued_at` is when a client's job was first confirmed to be on the queue (`submit` and `client.trigger` set it;
so do a worker that takes or fails the job of a trigger, and `client.fail`). The job of a [trigger](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#triggers) also
has `trigger_source`, `trigger_id` and `scheduled_for`, stored as you gave them. A job whose task is cancelled is `CANCELLED`. `attempts`: one row **per attempt**:

| Column | |
|---|---|
| `seq`, `attempt_id` | The order the rows were made in, and the attempt |
| `run_id`, `attempt` | The attempts of one run share a `run_id` |
| `job_id` | The job, if the run is in one |
| `group_id` | The label you gave a run that is in no job (`group_id=`, [running an agent](agents.md#running-an-agent)) |
| `parent_attempt_id`, `depth` | For an agent launched by another: the attempt that launched it, and its depth (1 for a top-level run) |
| `agent_name`, `agent_version` | The agent, readable |
| `agent_hash` | The hash of the whole agent: its prompt, version, limits, model settings (and the settings class), tools, sub-agents, skills and MCP servers, and the JSON schemas of its input and output models. Same hash, same agent |
| `system_prompt_hash`, `tools_hash` | The hash of the assembled system prompt, and of the tools bound to the model. They say *what* changed when `agent_hash` does (a tool's name can be client-specific, so tool names are not kept) |
| `provider`, `model_name`, `reasoning`, `settings`, `reported_model_name` | What was asked for (the provider, the model, the effort, all settings as JSON), and what the API reported |
| `status` | `INIT` (queued for a slot), `RUNNING`, `SUCCESS`, `FAILED` or `CANCELLED` (the task that awaited it was cancelled, or a [streaming](streaming.md) run was stopped) |
| `error_type`, `error_hash` | For a failed attempt: the class of the exception (`ValidationError`, `RateLimitError`) and the hash of its message. Recurring errors group; the text is in the logs and in the `AgentResult` you get back, not in the run log (a message can quote the data) |
| `input_hash`, `output_hash` | The SHA-256 of the input and of the output, as canonical JSON. A reused or repeated step is recognised by them, with no content kept |
| `identity_hash` | The SHA-256 of the run's identity (its kind, the name of its class, and its fields as canonical JSON without the excluded ones), `NULL` when it had none. A resume reuses only a step of the same identity; the identity itself is kept nowhere |
| `reused_from_attempt_id` | For a run that reused an earlier one ([resuming a job](jobs.md#resuming-a-job)): the row it took its output from |
| `thread_id` | For a [streaming](streaming.md) run: the conversation the client named |
| `input_tokens`, `output_tokens`, `latency_ms` | Of the attempt |
| `created_at`, `started_at`, `completed_at` | Created (queued for a slot), holds a slot and runs, ended. Times are `datetime`s |

```
sqlite3 featherweight.db "select agent_name, attempt, status, depth, error_type from attempts where job_id = '<job id>' order by seq"
```

`metadata_store.list_attempts` filters by `job_id`, `run_id` and `group_id`, and `metadata_store.list_jobs(group_id=...)` lists the [background jobs of a group](background-jobs.md#the-jobs-a-chat-or-a-pipeline-started).

A failed pipeline can be diagnosed from those rows (which step failed, and with what kind of error), and resumed from them
([resuming a job](jobs.md#resuming-a-job)). To see what went in and out of a step, use the logs, or keep the content yourself.

Log lines go to stdout through `setup_logging()` (`featherweight.log`), such as `attempt_started attempt_id=... attempt=1/3`.

**Why sqlite, and not OpenTelemetry or Langfuse?** To keep it as small and simple as possible: two tables, no
collector, no account. A real deployment will want a proper backend, and an observer sends traces to it
([observability](observability.md)).

## A result store of your own

Where results live (a folder, a bucket, a database per tenant) is your decision, so the store is an abstract class you implement:
`put(key, output)`, `get(key)` and `delete_job(job_id)`. The key is a `ResultKey` (the job and the hashes of the agent and the
input), and an output is a JSON `dict`. One that misses a method cannot be built, and **the conformance kit** checks the rest:

```python
class FileResultStore(ResultStore): ...  # three methods, see examples/results/store.py


await testing.check_result_store(lambda: FileResultStore(folder))  # raises AssertionError: which rule it breaks
```

[`examples/results`](https://github.com/aadhithya/featherweight/blob/main/examples/results) is a whole store, in about a dozen lines (`make example-results`, no model or key).
`testing.MemoryResultStore` is the smallest, for tests. There is no Postgres result store: how results are kept in a
deployment is for you to decide.

## Choosing a metadata store

`MetadataStore` is an abstract class, and choosing one is a line of code; the runner does not change:

```python
metadata_store = SqliteMetadataStore("featherweight.db")  # local development
metadata_store = PostgresMetadataStore("postgresql://...", schema="featherweight")  # deployment
runner = AgentRunner(metadata_store)
```

- **sqlite** is for local development. Its tables are made by numbered migrations when you connect, and a database from before
  migrations is refused: delete it.
- **Postgres** (`pip install 'featherweight[postgres]'`, `psycopg` 3) is the deployment choice. It uses native types
  (`timestamptz`, `jsonb`) and keeps its tables in their own schema, so they never collide with your application's. It has no
  default result store: pass `results=`. To try it, `docker compose up -d postgres` starts one (`postgresql://postgres:postgres@localhost:5432/postgres`),
  and `make test` runs the tests of `PostgresMetadataStore` against it.

Rows come back as Pydantic models (`JobRow`, `AttemptRow`) with timezone-aware `datetime`s, whichever database it is.

## The connection pool of Postgres

A `PostgresMetadataStore` keeps a pool of connections ([`psycopg_pool`](https://www.psycopg.org/psycopg3/docs/advanced/pool.html), which the
`postgres` extra installs), and each call takes one of its own, so that the calls of a worker that runs several jobs do not share a transaction.

```python
metadata_store = PostgresMetadataStore("postgresql://...", pool_size=10)  # else FTW_PG_POOL_SIZE, else 5
```

- **Up to 5 server connections a process,** 1 kept when idle. Count them against the server's limit: every process that uses the database
  (each API process and each worker) may hold that many.
- **Each connection is checked before use,** so that one that died (a restart of Postgres, a dropped idle connection) is replaced and not handed
  out. It costs one small query for each call.
- **A call waits up to 30 seconds for a connection,** and then raises `psycopg_pool.PoolTimeout` (a `psycopg.OperationalError`). A wait of 1 second or
  more logs the warning `db_pool_wait`: the pool is too small for the process, or Postgres is slow. A pool that stays full for most of a job's lease
  can delay a worker's heartbeat, and the job is then taken over.
- **A network that goes silent** is for the settings of your connection string (keepalives and timeouts).
- **There is no `metadata_store.conn`.** For queries of your own, open a connection of your own with `psycopg`.

## Migrations

The tables are made by **numbered migrations**, written by hand for each dialect (`featherweight/migrations.py`): a version, a name, and the SQL
for sqlite and for Postgres.

- **They run when you connect.** `async with SqliteMetadataStore(...)` or `async with PostgresMetadataStore(...)` applies every migration that is not
  applied yet, in order, in whichever process connects. There is no separate command and no CLI, and a connection cannot skip them.
- **They are recorded.** Each applied migration is a row in the `schema_migrations` table (`version`, `name`, `applied_at`), so a later connect
  skips it. Each one runs in a transaction: a failing migration leaves nothing behind.
- **A new featherweight version with a schema change brings a new migration.** It is applied the first time something connects with that
  version. A migration that has been released is never edited, and there are no down-migrations.
- **Postgres creates its schema.** The first connect runs `CREATE SCHEMA IF NOT EXISTS` for the schema you named (`featherweight` by default),
  so the database user needs permission to create a schema and tables, at least that once.
- **A running process keeps working** when a newer version adds a column: the rows it reads ignore what they do not know. This starts with this
  version, so upgrading to it needs one stop of every process that uses the metadata store.
- **An old database is refused.** One from before migrations existed raises `SetupError` ("delete it and run again"): nothing is carried over.
- **Processes can connect at the same moment.** On Postgres, creating the schema and applying the migrations happen under an advisory lock on the
  schema, so an API and several workers started together on a fresh database wait for each other: one makes the tables, and the rest find them done.

The rules and the reasons are in the [spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md#migrations).

## Adding another metadata store

Implement `MetadataStore` (write every abstract method) and run the conformance kit against it:

```python
await testing.check_metadata_store(lambda: MyMetadataStore(...))  # an unopened store; the kit opens and closes it
```

The methods include those of a [trigger](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#what-changes), and the worker needs them even if you never call `trigger`, the two
for [stuck jobs](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#what-the-metadata-store-does), and `list_jobs` for [groups](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md#groups).

**Calls can be concurrent:** a worker that runs several jobs calls its metadata store at the same time, and the kit makes calls together. Calls must not
share a transaction (a call that fails would undo what another wrote). How you keep them apart is up to you: a connection for each call, or a lock.

Records go in as frozen Pydantic models (`JobRecord`, `AttemptRecord`, `AttemptFinish`), so statuses, hash formats and non-negative numbers are checked
once, for every database. The rows that you build (`JobRow`, `AttemptRow`, `JobEvent`) ignore a column that they do not know; on Postgres, name
the columns that you select rather than `SELECT *`. The schema (every column, its type and constraint) is in the
[spec](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md#the-schema), and the migrations are in `featherweight/migrations.py`: a new database adds the SQL of
its dialect to each.

## Tenants

There is no tenant column: the run log holds nothing of a client's, so one database can be shared. To attribute runs to a tenant,
keep your own record of which job is whose, or say it in the job name. For a job you make with `create_job` or `run_job` you can
also choose the job id (`create_job(name, job_id="acme-...")`).

`JobClient.submit` takes no id. Make your own reference before you submit, save what you need under it, and pass it in the job's
input or identity, where a tool reads it. Do not key it by the job id: you know that only when `submit` returns, and a worker may
run the job before then.

A result store gets only its key. It can route by tenant from the job id only for jobs whose id you chose; otherwise use one store
for each tenant.
