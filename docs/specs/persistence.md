# Run log and persistence

Status: implemented (epic #58 is done: #59 the agent hash, #60 resumable jobs and the result store, #61 the `MetadataStore` abstract class and the metadata-only schema, #62 `PostgresMetadataStore`, #63 the guide and the example). It is tracked in [epic #58](https://github.com/aadhithya/featherweight/issues/58), and each part has
its own issue (listed [at the end](#the-work)). When a part is built, this page says so, and the guide `docs/persistence.md`
shows how to use it.
Since then: [upgrading without stopping](#migrations) and the [trigger columns and operations](#the-schema) are built
([#286](https://github.com/aadhithya/featherweight/issues/286)), and so are the [connection pool](#the-connection-pool) of
`PostgresMetadataStore` and [calls made at the same time](#the-metadata-store) in the kit
([#296](https://github.com/aadhithya/featherweight/issues/296)).

It changes [jobs](jobs.md) (the database, the schema, the migrations, resumable jobs), [the
runner](runner.md) (resuming reads through a result store), [agents](agents.md) (what `agent_hash` covers, resuming a job) and
[streaming agents](streaming.md) (the run log of a streaming run).

- [Goal](#goal)
- [The rule](#the-rule)
- [Hashes](#hashes)
- [Errors](#errors)
- [The metadata store](#the-metadata-store)
- [The name `MetadataStore`](#the-name-metadatastore)
- [Groups](#groups)
- [Migrations](#migrations)
- [The schema](#the-schema)
- [The result store](#the-result-store)
- [Resuming a job](#resuming-a-job)
- [Postgres](#postgres)
- [Tenants](#tenants)
- [Decisions](#decisions)
- [Not supported](#not-supported)
- [Tests](#tests)
- [The work](#the-work)

## Goal

featherweight is a harness, not a data store. It keeps **the state of the orchestration**: what ran, in what order, which agent
launched which, with what outcome, at what cost, and which hashes identify the declaration and the input. It does **not** keep
**the data that flowed through it**: inputs, outputs, messages, results. Where data has to be kept for a feature (resuming a
job), the user provides the place.

This keeps the framework small and neutral. A deployment decides where its data lives, who can read it and how long it stays, and
the metadata can be shared and read freely because it holds nothing of a client's.

## The rule

| featherweight keeps | featherweight never keeps |
|---|---|
| Jobs: status, timing, whether a retry points to an earlier job | The input of an agent |
| Every attempt: agent, model, status, tokens, timing | The output of an agent, or the result of a job |
| The launch tree (parent, depth) | The messages of a conversation |
| Hashes of what was declared, given and produced | The words of a prompt or of a tool result |
| The type of an error, and a hash of its message | The text of an error |
| What a run matched (which row it reused), and the thread of a chat | The names of tools |

There is **one exception, and it is the user's to place**: a [result store](#the-result-store) holds the outputs that resuming a
job reads back, only for a job that opted in, in a store that the user implements. We ship one for sqlite, which is a local
development database.

The stores that the [scheduler](scheduler.md) ships keep the input and the identity of a schedule, a second
exception, [placed the same way](scheduler.md#what-is-kept).

## Hashes

A hash says that something changed without saying what it was, so it can stand where content or client information could show.

| Column | What it identifies | Why it is separate |
|---|---|---|
| `agent_hash` | The whole declaration: prompt, version, limits, model settings, tools, sub-agents, skills, MCP servers, the assembled system prompt, and the **input and output schemas** | Same hash, same agent |
| `system_prompt_hash` | The assembled system prompt | When a step reruns after a resume, this says *the prompt* changed |
| `tools_hash` | The tools bound to the model (names, descriptions, argument schemas) | Replaces `tool_names`: a tool's name can be client-specific. It says *the tools* changed |
| `input_hash` | The input, as canonical JSON | Matches the same input again |
| `output_hash` | The output, as canonical JSON (every agent, and a streaming run's text) | Compares two runs without keeping either |
| `identity_hash` | The SHA-256 of the identity of the run (its kind, the name of its class, and its fields as canonical JSON, without its excluded fields); `NULL` when there is none | A resume reuses only a step of the same identity, and no identity is stored ([identity](identity.md#resuming-a-job)) |

**`agent_hash` and the schemas.** (Done in #59.) Before it, `agent_hash` left out `input_model` and `output_model`, which are class attributes and
not instance fields, so a changed output model does not change the hash. That is an oversight: the declaration includes them. Their
JSON schemas are added, and every hash changed (this was before the first release). `check_output` is code and cannot be hashed: `version`
is its signal, and a reused output is checked against it again.

## Errors

A failed run keeps `error_type` (the class name, such as `ValidationError` or `RateLimitError`) and `error_hash` (SHA-256 of the
message), not the text. Messages come from places we do not write: Pydantic quotes the offending value, `check_output` is the
user's code (the README's own example puts names in it), tools and providers say what they like. No formatting of ours can
promise that a message holds no data.

- Recurring errors still group (same type, same hash), and a failure can be told from another without the words.
- The full text is in the **logs** (a deployment keeps them if it wants to) and in the **`RUN_ERROR` event** of a streaming run,
  which the client sees.
- A job that fails keeps the same two columns.

## The metadata store

`MetadataStore` is an **abstract class**: what the runner and `run_job` need, and nothing about sqlite. An implementation that does
not write every abstract method cannot be built.

| Method | |
|---|---|
| `connect()`, `close()`, `async with` | Open and close; `connect()` runs the [migrations](#migrations) |
| `create_job(...)`, `insert_job(JobRecord)`, `get_job(job_id)`, `set_job_status(...)` | Create, read and change a job. A change of status writes its [event](submitted-jobs.md#job-events) in the same transaction |
| `start_job(job_id, ..., input_hash=)`, `cancel_queued_job(job_id)`, `fail_queued_job(job_id, error_type, error_hash)`, `request_job_cancel(job_id)`, `list_cancel_requested(job_ids)` | The compare-and-set steps that take or cancel a job, so that exactly one of a worker and a client wins ([cancelling](submitted-jobs.md#cancelling)) |
| `list_stuck_jobs(older_than, limit)`, `fail_stuck_job(job_id, reason, stuck_before, error_type, error_hash)` | Finding [stuck jobs](submitted-jobs.md#stuck-jobs), and failing one only if it is still stuck, in one atomic step |
| `list_job_events(job_id, after, limit)`, `poll_job_events(job_ids, after)` | The events of one job, or of many in one query |
| `renew_job_leases(worker_id, jobs, lease)`, `owns_job(job_id, owner)` | A worker's heartbeat (one in-place update for all of its jobs, returning the ones it still owns), and a cheap read of whether it still owns one ([several workers](submitted-jobs.md#several-workers)). `set_job_status(..., owner=)` and the lease renewal are conditional on the owner, in the statement, and raise `JobLost` when it is not |
| `take_over_job(job_id, worker_id, lease, input_hash=)` | Taking a job whose lease expired: one transaction, a `lost` event and then a `running` event, `executions` + 1, a new lease; False if the lease is live. Where the database has a clock, it decides ([several workers](submitted-jobs.md#several-workers)) |
| `create_or_find_job(...)` (which calls `insert_or_find_job(JobRecord)`) | The one job of a [trigger](submitted-jobs.md#triggers): creates it with its `queued` event, or returns the one that exists, and says which. The unique index decides, so two calls at once make one job |
| `update_unqueued_job(...)` (which calls `rewrite_unqueued_job`) | Replacing `input_hash`, `job_version`, `job_hash`, `resumable` and `resumed_from`, only while the job is `INIT` with no `queued_at` |
| `mark_job_queued(job_id, input_hash)` | Setting `queued_at`, only if it is empty and the job's `input_hash` is this one |
| `fail_job_from_message(job_id, input_hash, error_type, error_hash, owner=)` | A worker failing a job for the message it received: only if the hash matches, and the job is `INIT` (without `owner`) or `RUNNING` with that owner |
| `create_attempt(AttemptRecord)`, `start_attempt(...)`, `finish_attempt(AttemptFinish)`, `get_attempt(...)`, `list_attempts(job_id=, run_id=, group_id=)` | Attempts |
| `list_jobs(group_id=)` | [The jobs of a group](#groups) |
| `job_has_other_identity(job_id, identity_hash)` | Whether the job has a run whose identity hash differs from this one (`None` differs from any hash, and the reverse): the check that a job is for one identity ([identity](identity.md#declaring-and-passing-it)) |
| `find_reusable_attempt(job_id, agent_hash, input_hash, identity_hash, before_execution=None)` | The attempt of a job that succeeded, at depth 1 (a step), with this agent, input and identity (`NULL`, no identity, matches only `NULL`): metadata only. With `before_execution`, only attempts of an earlier execution of the job (a takeover looks in its own job) |

**A worker's steps check the message.** With `input_hash=` (the hash of the input of the message that a worker received), `start_job` and
`take_over_job` happen only if it is the job's, and set `queued_at` if it is empty, in the same statement; `fail_job_from_message` does the same
for a failure. `fail_queued_job` (what `client.fail` calls) sets `queued_at` too. Why a worker needs them is in
[a second message](submitted-jobs.md#a-second-message).

**Typed in, typed out.** `create_attempt`, `finish_attempt`, `insert_job` and `insert_or_find_job` take frozen Pydantic records (`AttemptRecord`, `AttemptFinish`, `JobRecord`), and the methods return
Pydantic rows (`JobRow`, `AttemptRow`). Statuses, hash formats and non-negative numbers are checked once, in the model, whichever
database sits behind it; a wrong type from an implementation fails when the row is built. Timestamps are `datetime` objects: each
implementation converts what its database stores.

**Two implementations, and a third is possible.** `SqliteMetadataStore(path)` is for local development, and
`PostgresMetadataStore(dsn)` is for deployment. Choosing is one line, and the runner does not change:

```python
metadata_store = SqliteMetadataStore("featherweight.db")  # local
metadata_store = PostgresMetadataStore("postgresql://...")  # deployed
runner = AgentRunner(metadata_store)
```

**In memory.** `SqliteMetadataStore(":memory:")` keeps everything (the jobs, the events, the run log and the default result store) in
memory: no file and no service, and it is gone when the database closes. It is the same code and the same migrations. It is for
trying a job and for tests .

Another metadata store is an implementation of the class. To make that safe, the [schema](#the-schema) is documented (every column, its
type, nullability and constraint), the rows and records are models, and a **conformance kit** (`featherweight.testing`) runs the
contract against any implementation. Our two pass it.

**Calls can be concurrent** (built, [#296](https://github.com/aadhithya/featherweight/issues/296)): a worker that runs several jobs calls its
`MetadataStore` at the same time, as it does the queue and the result store. `check_metadata_store` always tests it, with calls made together: many jobs
created at once; jobs started while they are asked to cancel; and a call that fails beside two that write, which must stay written. So a
`MetadataStore` of your own that passed before can start to fail. How an implementation keeps its calls apart is its own business.

## The name `MetadataStore`

Decided on 2026-12-05, built in [#328](https://github.com/aadhithya/featherweight/issues/328). A breaking change, made before the [scheduler](scheduler.md).

**The problem.** `Database` reads as the application's database. It is the store of featherweight's own metadata, and featherweight has no
interface for the application's data. The new name says what may go in it, and sits beside `ResultStore` and `ScheduleStore`.

| Before | Now |
|---|---|
| `Database` | `MetadataStore` |
| `SqliteDatabase`, `PostgresDatabase` | `SqliteMetadataStore`, `PostgresMetadataStore` |
| `check_database(make_db)` | `check_metadata_store(make_metadata_store)` |
| The `db` argument of `AgentRunner`, `JobClient`, `JobWorker`, `SqliteQueue`, the sqlite result store, `job_events` and `wait_for_job` | `metadata_store` |
| The `db` attribute of those objects, and `ctx.db` | `metadata_store` |

- **No aliases for the old names,** before 1.0. The migration guide lists them.
- **Unchanged:** the module `featherweight.db`, `default_db_path`, `FTW_DB_PATH` and its default file `featherweight.db`, the `db_...` log
  lines, and every table and column. Nothing stored changes, and there is no migration.
- **`SqliteQueue` and the sqlite result store still share the object and its file.** They take a `metadata_store`, and keep their own
  tables in its file: that a result or a message is in that file does not make it metadata. The guide says so.

## Groups

Decided on 2026-12-05, built in [#322](https://github.com/aadhithya/featherweight/issues/322). What a group is: [the runner](runner.md#groups). A `MetadataStore` you wrote before it has to change.

- **`attempts.group_id`** (`text`, null), with an index. `AttemptRecord` and `AttemptRow` have `group_id`.
- **`list_attempts(group_id=...)`**: the attempts that carry the group, in the order they were made.
- **`list_jobs(group_id=...)`**: the `JobRow`s of [the jobs of a group](background-jobs.md#the-jobs-of-a-group), all of them, oldest first. No paging: a limit can be added later. It needs an index on `jobs.parent_attempt_id`.
- **`insert_job` and `insert_or_find_job` take one `JobRecord`**, a frozen model, as `create_attempt` takes an `AttemptRecord`, in place of separate arguments. It holds what the two take now
  (`job_id`, `name`, `resumed_from`, `resumable`, `job_version`, `job_hash`, `input_hash`, `parent_attempt_id`, `trigger_source`, `trigger_id`, `scheduled_for`; those that do not apply are `None`).
  `create_job` and `create_or_find_job`, which callers use, do not change. The reason: a field added later changes no signature of a database someone wrote.
- **Migration 9, `groups`,** and the conformance kit checks all of the above. Nothing is filled in for old rows: an attempt made with a `job_id` keeps it and has no group.

## Migrations

The schema is made by **hand-rolled, numbered, dialect-aware migrations**: a list of `Migration(version, name, sqlite, postgres)`,
applied in order by `connect()`, each in a transaction, and recorded in `schema_migrations` (`version`, `name`, `applied_at`). The
sqlite-only patching of added columns is gone. A later change is a new migration with the SQL of each dialect, and a migration is
never edited once released. Migration 2, `identity_hash`, adds `attempts.identity_hash` (`NULL` for every run from before it). Migration 3, `queue_identity`, adds `job_queue.identity`; migration 5, `queue_identity_kind`, adds `job_queue.identity_kind`. Migration 6, `attempt_constraints`, renames the Postgres constraints of `attempts` from `agent_runs_...` to `attempts_...` (`ALTER TABLE ... RENAME` does not), and does nothing on sqlite. Migration 7, `triggers`, adds `jobs.trigger_source`, `trigger_id`, `scheduled_for` and `queued_at`, and the unique index of a [trigger](submitted-jobs.md#triggers). Migration 8, `unfinished_jobs`, adds the index of the jobs that are not final, for [stuck jobs](submitted-jobs.md#stuck-jobs). Migration 9, `groups`, adds `attempts.group_id` and the indexes of it and of `jobs.parent_attempt_id`, for [groups](#groups). The migrations are not squashed into one baseline: each says what changed, and when.

**The baseline migration** creates the schema of the first release, and is never edited. It carried nothing over from the database that came before
migrations existed, which was never released: that one is **not read**. A database that has `attempts` but no `schema_migrations` raises `SetupError`
("this database is from before migrations: delete it and run again").

**Concurrent first connects.** Processes that connect to a fresh database at the same moment (an API and workers started together) must not
race on the schema and the tables. On Postgres, `connect()` takes a session advisory lock, keyed on the schema (`pg_advisory_lock` on a hash of
`featherweight:<schema>`), around creating the schema and applying the migrations, and releases it after: one connection makes the tables, and
the others wait and then find them applied. Different schemas do not block each other. **sqlite takes the write lock for each migration** (`BEGIN IMMEDIATE`), reads what is applied inside it, and skips a migration that another process
applied while it waited: its file locking alone is not enough, because each process reads the applied versions first, and with several migrations a late process would run an old one on a schema that another had already
changed (found with eight processes on one fresh file, five trials: `no such table: agent_runs`). A database that is up to date takes no lock. A connection waits for another's lock up to 30 seconds.

**Upgrading without stopping** (built, [#286](https://github.com/aadhithya/featherweight/issues/286)). A process that is still running reads a
database that a newer version has migrated, so a later migration needs no stop:

- **The models that read database rows ignore columns they do not know** (`JobRow`, `AttemptRow`, `JobEvent`). The models of what a caller writes
  (`AttemptRecord`, `AttemptFinish`, `JobOwner`) stay strict.
- **A migration only adds what older code can safely ignore,** such as a nullable column. A rename or a removal is done in stages, over several releases.
- **On Postgres, a database names the columns that it reads.** `psycopg` prepares a query that it repeats, and Postgres refuses a prepared `SELECT *`
  once its table has a new column (`cached plan must not change result type`): a running process would fail on every read. A `MetadataStore` of a user's own
  that can prepare statements must do the same.
- **The release that brings the first of these needs one stop of every process that uses the database:** the versions released before it are strict. Nobody runs featherweight in production yet.

Before this, `connect()` of an older version accepted a database with newer migrations, but its row models refused a column they did not know, so a
worker still running read a job, failed, and dropped the message.

This is about the database, not behaviour. A feature that needs new workers (as `trigger` does) says in its release notes to upgrade every worker before using it. A release that lets old and new code run side by side from the
start (first one that only ignores unknown columns, then the feature) was not taken: there is no one it would help today.

## The schema

Types are given as *Postgres / sqlite*. A `CHECK` is in both.

**`attempts`**, one row per attempt:

| Column | Type | |
|---|---|---|
| `seq` | `bigint` identity / `integer` autoincrement | Monotonic, for ordering (sqlite's `rowid` has no equal everywhere) |
| `attempt_id` | `text` primary key (sqlite: unique, `seq` is the key) | The attempt |
| `run_id` | `text` not null | Attempts of one call share it |
| `attempt` | `integer` not null, `>= 1` | |
| `job_id` | `text` null, foreign key `jobs` | |
| `parent_attempt_id` | `text` null | The launch tree |
| `depth` | `integer` not null, `>= 1` | 1 at the top |
| `agent_name`, `agent_version` | `text` not null | The agent, readable |
| `agent_hash`, `system_prompt_hash`, `tools_hash` | `text` not null, 64 hex | See [hashes](#hashes) |
| `provider`, `model_name` | `text` not null | What was asked for |
| `reported_model_name` | `text` null | What the API reported |
| `reasoning` | `text` not null | The effort or thinking level, as a short label |
| `settings` | `jsonb` / `text` not null | All the model settings |
| `input_hash` | `text` not null, 64 hex | |
| `identity_hash` | `text` null, 64 hex | The hash of the run's identity (its kind and its fields), `NULL` when it had none ([identity](identity.md#resuming-a-job)); added by a migration |
| `output_hash` | `text` null, 64 hex | Set when the attempt produced one |
| `reused_from_attempt_id` | `text` null | For an attempt answered from an earlier one |
| `job_execution` | `integer` null | The execution of the job that made the attempt ([several workers](submitted-jobs.md#several-workers)): given by the task that runs the job, or else the job's `executions` when the attempt is created. `NULL` without a job |
| `thread_id` | `text` null | For a streaming run: the conversation the client named |
| `group_id` | `text` null | The [group](runner.md#groups) the application put the run in. `NULL` for a run in a job |
| `status` | `text` not null, one of `INIT`, `RUNNING`, `SUCCESS`, `FAILED`, `CANCELLED` | |
| `error_type`, `error_hash` | `text` null | Set for `FAILED` |
| `input_tokens`, `output_tokens` | `integer` null, `>= 0` | |
| `latency_ms` | `double precision` / `real` null | |
| `created_at`, `started_at`, `completed_at` | `timestamptz` / `text` (ISO 8601, UTC) | Created (waiting for a slot), holds a slot, ended |

Indexes: `job_id`, `run_id`, `parent_attempt_id`, `group_id` (of the rows that have one), and `(job_id, agent_hash, input_hash)` for the lookup of a step to reuse.

**Gone from today's table:** `input`, `output` (data), `tool_names` (names can be client-specific; `tools_hash` replaces it), and
`error` (replaced by `error_type` and `error_hash`). **New:** `seq`, `tools_hash`, `started_at`, `error_type`, `error_hash`, and
`output_hash` for every agent. The placeholders a streaming run used for `input` and `output` are gone. The column count is
about the same: the change is in what the table holds. **Audited and kept:** `agent_version` (a hash is not readable),
`system_prompt_hash` (says *what* changed), `reasoning` and `settings`, `reported_model_name`, `latency_ms`.

**`jobs`**, one row per job:

| Column | Type | |
|---|---|---|
| `job_id` | `text` primary key | |
| `name` | `text` not null | |
| `status` | `text` not null, as for `attempts` | See [statuses](jobs.md#statuses) |
| `resumable` | `boolean` / `integer` not null, default false | Decided when the job is created: it keeps the results of its steps |
| `resumed_from` | `text` null, foreign key `jobs` | The job this one resumes |
| `job_hash`, `input_hash` | `text` null | A submitted job: the hash of its declaration and of its input. `NULL` for a job made without a job class |
| `cancel_requested` | `boolean` / `integer` not null, default false | A running job that was asked to stop |
| `parent_attempt_id` | `text` null | The attempt that started this job as a [background job](background-jobs.md#the-tool). `NULL` for any other job |
| `worker_id`, `lease_expires_at` | `text` null, `timestamptz` / `text` null | The worker that runs the job (the last one, once it ended), and when its lease ends (`NULL` while queued, when final, and for a job run in your process). Renewed in place; Postgres uses its own clock |
| `executions` | `integer` not null, default 0, `>= 0` | How many times a worker started the job; 1 for the first, one more each time it is started again |
| `error_type`, `error_hash` | `text` null | Set for `FAILED` |
| `created_at`, `started_at`, `completed_at` | `timestamptz` / `text` | `started_at` is cleared when the job goes back to the queue |
| `trigger_source`, `trigger_id` | `text` null | A job made for a [trigger](submitted-jobs.md#triggers): the application's own words for what caused it, stored as given. `NULL` for any other job |
| `scheduled_for` | `timestamptz` / `text` null | The time a scheduled run was meant for, in UTC. `NULL` when the trigger is not a scheduled run |
| `queued_at` | `timestamptz` / `text` null | When the job was first confirmed to be [queued](submitted-jobs.md#calling-it-again). `NULL`: not confirmed |

Unique index: `(name, trigger_source, trigger_id, COALESCE(scheduled_for, <a fixed value>))`, where the fixed value is `''` on sqlite and
`'-infinity'` on Postgres, so that two triggers without a `scheduled_for` are the same one. A job without a trigger has `NULL` in `trigger_source`
and `trigger_id`, and the index does not hold it.

Index: `parent_attempt_id`, of the jobs that have one, for [the jobs of a group](#groups).

Index: `(status)` of the jobs that are `INIT` or `RUNNING` only, for finding [stuck jobs](submitted-jobs.md#stuck-jobs): the table keeps every job. `lease_expires_at` is
not indexed, so that a heartbeat stays an in-place update.

**`job_events`**, one row for every change of a job's status, written in the same transaction as the change: `seq` (monotonic, across all
jobs), `job_id` (foreign key `jobs`), `type` (`queued`, `running`, `succeeded`, `failed`, `cancelled`, `cancel_requested`, `lost`), `status` (the status
after the change), `error_type`, `error_hash`, `at`. Index: `(job_id, seq)`. Metadata only; [submitted jobs](submitted-jobs.md#job-events) says how they are read and streamed.

**`job_queue`** (sqlite only: the queue we ship, see [the queue](submitted-jobs.md#the-queue)): `seq`, `job_id`, `job_name`, `input` (JSON: this is the one table that
holds a job's input, until the message is acknowledged), `trace_context` (JSON: the submitter's trace context, if an observer gave one;
the one place it is kept, and gone with the message), `identity` (JSON) and `identity_kind` (the class name): who the run is for, kept with the input until the message is acknowledged and nowhere else, `state` (`ready`, `claimed` or `dead`), `enqueued_at`, `claimed_at`, `lease_expires_at` (when the claim's lease ends; on a `ready` row that was `nack`ed, when its pause ends; on a `dead` row, when to try again to fail its job, empty once there is nothing to do; it waits, though due, while another message of the job is not `dead`) and `delivery_count` (how many times it has been delivered).

**`results`** (the sqlite result store only): `job_id`, `agent_hash`, `input_hash` (together the primary key), `output` (`text`, JSON),
`created_at`. **`schema_migrations`:** `version` (primary key), `name`, `applied_at`.

## The result store

The outputs that resuming a job reads back go through an **abstract class** that the user implements:

```python
class ResultStore(ABC):
    @abstractmethod
    async def put(self, key: ResultKey, output: dict[str, Any]) -> None: ...
    @abstractmethod
    async def get(self, key: ResultKey) -> dict[str, Any] | None: ...
    @abstractmethod
    async def delete_job(self, job_id: str) -> None: ...


class ResultKey(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: str
    agent_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
```

`ResultKey` is a frozen Pydantic model, like every typed class here (records, rows, settings): no dataclasses. A malformed hash is
refused when the key is built, for every store; the conformance kit uses real hashes.

**The contract.** An output is JSON (a `dict`). `get` returns what `put` stored for the key, equal as JSON, or `None`. `put` on a key
that exists replaces it. Calls can be concurrent. `delete_job` removes every result of a job and does not fail when there are none.
A **conformance kit** (`featherweight.testing.check_result_store`) runs these rules against any store, so that an implementation is
checked, not trusted; it is how a tenant-scoped store, a bucket or Redis is verified.

**What we ship.** `SqliteResultStore` (a `results` table in the file of the run log) is the default with a `SqliteMetadataStore`, and
`MemoryResultStore` (a dict, in `featherweight.testing`) is for tests and is the smallest example of the class. There is **no
Postgres store**: how results are kept in a deployment (a database per tenant, a table per tenant, something else) is for the user to
decide. With a `PostgresMetadataStore` the default is no store: pass `results=`, or resume is unavailable.

**Opt-in, per job.** Results are stored only for a job created `resumable=True`, decided before the pipeline runs (`run_job(runner, job, input,
resumable=True)`, `db.create_job(name, resumable=True)`). A job that does not need to be resumed holds nothing. A job
created with `resume_from` is resumable too, so that a third attempt is possible.

**What is stored.** The output of a top-level run (depth 1) that succeeds inside a resumable job. Not a run with no job, a launched
agent (reusing launched agents is [parked](https://github.com/aadhithya/featherweight/issues/11)), a streaming run, or a failure.

## Resuming a job

Which steps of a failed job are reused, and the checks on them, are the runner's ([resuming](runner.md#resuming)); what a resumed job
means for a pipeline is the job's ([resuming a job](jobs.md#resuming-a-job)). What is persistence's is where the pieces
are kept:

1. **The old job must have been resumable.** If it was not, `create_job` raises, before any model call, saying that nothing was kept (a
   full rerun is a run without `resume_from`).
2. **The log answers the metadata question:** `find_reusable_attempt(old_job, agent_hash, input_hash, identity_hash)` is a `SUCCESS` run of the old job at
   depth 1, with the same identity.
3. **The store answers the data question:** `get(ResultKey(old_job, agent_hash, input_hash))`. A runner with no store, for a job that
   resumes another, is a `SetupError`.
4. **A reused step's result is copied forward** under the new job's key (a takeover has no new job, so nothing is copied: [several workers](submitted-jobs.md#several-workers)). Each job then holds its own results, deleting an old job never
   affects a newer one, and a chain of attempts works. The duplication is only the output; the trace is complete and the cost is counted once.

## Postgres

`PostgresMetadataStore(dsn, schema="featherweight")` implements `MetadataStore` with `psycopg` (version 3, async), behind the extra
`featherweight[postgres]` (a `SetupError` with the install line when it is missing; importing `featherweight` never imports it).
It runs the same migrations with the `postgres` SQL of each, with **native types** (`timestamptz`, `jsonb`, `boolean`, an identity
column), because Postgres is the deployment choice. The tables live in their own schema (a lowercase identifier, created when
it does not exist), so they never collide with an application's tables. The session is UTC and each statement commits (a
migration runs in one transaction).

### The connection pool

Built ([#296](https://github.com/aadhithya/featherweight/issues/296)). A `PostgresMetadataStore` keeps a pool of connections, `psycopg_pool` (3.3.2 or
later, which the `postgres` extra brings: earlier versions let the check swallow a cancellation), and each call takes a connection of its own. Before
this it had one connection that calls made at the same time shared: their transactions overlapped, and writes that reported success could be lost.

- **Size:** at most 5 connections a process, 1 kept when idle. `PostgresMetadataStore(dsn, schema=..., pool_size=...)`, else `FTW_PG_POOL_SIZE`, else 5
  ([the settings](configuration.md#the-settings)). The default was settled with a loaded worker on fake models (2026-12-04): with 50 jobs running at once,
  and a database a few milliseconds away, a call waited 29 ms for a connection at the median and 74 ms at most, and the heartbeat's was never
  longer than that, against a lease of 60 s. A larger pool gave more throughput, which a worker bound by its models does not need.
- **Each connection is checked before use** (`check_connection`), so that one that died (a restart of Postgres, a dropped idle connection) is replaced
  and not handed out. It costs one small query for each use. The library does not check by default; Postgres job queues that use it switch it on.
- **The rest is the library's own:** a call waits up to 30 seconds for a connection, idle connections above the 1 are closed after 10 minutes, and
  `close()` behaves as the pool's does. A pool that stays full for most of a job's lease can delay a heartbeat, and the job is then taken over.
- **A network that goes silent** is for the settings of the connection string (keepalives and timeouts), which are the developer's.
- **A long wait for a connection logs a warning** (`db_pool_wait`, with the schema, the seconds and the pool size): 1 second or more, also when
  no connection came. A call holds one for milliseconds, so a second means that the pool is too small or Postgres is slow. It is not a setting.
- **Every connection of the pool is set up alike** (its own schema, UTC, each statement committing), also one that replaces a dead one.
- **`connect()`** makes the schema and applies the migrations on a connection of its own, and then opens the pool, so that a wrong connection string raises
  its own error and the migration lock never stays in the pool. It returns once the pool has its one connection.
- **`PostgresMetadataStore.conn` is removed** (breaking; it was `db.conn` of `PostgresDatabase`, before the rename): there is no one connection to give. For queries of its own an application opens its own connection.

A process now uses up to 5 server connections, not 1: count them against the server's limit.

There is **no `results` table and no Postgres result store**: with a `PostgresMetadataStore` the runner has no default store, so pass
`results=` (or resume is unavailable).

**Testing:** the `MetadataStore` conformance kit, the migration tests and the type checks run against Postgres. A `postgres` service in
`compose.yaml` (a healthy dependency of the `featherweight` service, and on `127.0.0.1:5432`) makes the Docker unit tests run them
with `FTW_TEST_POSTGRES_URL` set; without it those tests are skipped, so a plain `pytest` still runs. Each test gets a schema of
its own and drops it.

## Tenants

There is **no tenant column and no tenant label**: the metadata holds nothing of a client's, so one database can be shared. A user
who needs to attribute runs to a tenant keeps its own record of which job is whose, or says it in the job name. For a job made with `create_job` or `run_job` it can also choose the job id (`create_job(name, job_id="acme-...")`).
`JobClient.submit` takes no id ([why](submitted-jobs.md#job_id-and-resume)): the application makes its own reference before it submits, saves what it needs under it, and passes it in the job's input or identity, where a tool reads it.
A job id is known only when `submit` returns, and a worker may run the job before that. An [identity](identity.md) is carried to the tools and never stored by the run log: only its hash is recorded (a schedule store keeps the identity of a schedule: [the scheduler](scheduler.md)). A result store gets only its key, so it can route
by tenant from the job id only for jobs whose id you chose; otherwise it is one per tenant.

## Decisions

- **Metadata only, for every agent.** The rule is the framework's, not a streaming special case.
- **Hashes where names or content could show:** `tools_hash` instead of `tool_names`, `error_type` and `error_hash` instead of the text.
- **Pydantic for every typed class** (records, rows, keys, settings), not dataclasses: one way to define a typed object, with
  validation for free. (The three dataclasses that exist today are internal runtime objects, left as they are.)
- **Abstract classes** (`MetadataStore`, `ResultStore`), not protocols: an implementation that misses a method cannot be built. A conformance
  kit checks behaviour, which neither a protocol nor an abstract class can.
- **A result store only for sqlite, opt-in per job,** keyed by `(job, agent hash, input hash)`, with the result copied forward.
- **A retry is a new job** that points to the old one; resuming from a job that was not resumable is an error.
- **One baseline migration, no carry-over from before it:** the database that came before migrations was never released.
- **Native types on Postgres,** text on sqlite; the conversion is each implementation's job, and the rows are `datetime`s.
- **`psycopg` 3, own schema, hand-rolled migrations.**
- **Logs and the streaming `RUN_ERROR` keep the full error text:** a deployment keeps logs only if it wants to, and the client deals
  with what it is sent.
- **Job ids and thread ids are the user's:** we do not hash them.
- **No tenant label.**
- **Content leaves only through an observer,** one that asks for it ([observers and OpenTelemetry](observability.md)); it is never stored by us.

## Not supported

- **Reading an old database.** Delete it.
- **Content in the run log**, for any agent, even by option.
- **A Postgres result store.** The user writes one.
- **Results for a run with no job,** a launched agent, a streaming run or a job that is not resumable.
- **A TTL, size limit or encryption in the store contract:** the implementation's business.
- **Jobs across processes** (queue, workers, leases): the jobs epic, which builds on this one.

## Tests

No live model call. Fake models, and the dict store.

- **Conformance kits:** the `MetadataStore` contract against sqlite and, when a URL is set, Postgres; the `ResultStore` contract against
  the sqlite store and the dict store.
- **A newer schema:** with a column added to `jobs`, `job_events` and `attempts` while a connection is open, it still reads and writes, on
  sqlite and Postgres.
- **Migrations:** applied once, in order, recorded; a second `connect()` does nothing; an old database is refused; several processes
  connecting to a fresh Postgres schema at the same moment all connect, and the migration is applied once.
- **Metadata only:** after runs of every kind (success, failure, retry, reused, launched, streaming, stopped), no table holds an
  input, an output, a message or an error text, and no column named `input`, `output`, `tool_names` or `error` exists.
- **Typed models:** a wrong status, a malformed hash or a negative token count is refused when the record or row is built.
- **Resume:** success, a rejected `check_output`, a missing result, a failing `put`, a chain of three attempts with the first job's
  results deleted, no store, a non-resumable old job, nothing stored for the cases listed above.
- **The agent hash:** a change to either schema changes it.
- **The rest of the suite** moves to the new records and rows.
- **Calls made together:** `check_metadata_store` makes them, and each of those checks fails on one shared connection.
- **The pool,** on Postgres: what is written is read from a second connection; every connection is set up alike; a terminated connection is replaced;
  a call cancelled once and twice leaves nothing written and the pool usable; a full pool makes a call wait, warn and in the end fail; the pool never
  has more than its size; a wrong connection string raises its own error; and a migration that fails releases its lock.

## The work

| Issue | |
|---|---|
| [#58](https://github.com/aadhithya/featherweight/issues/58) | The epic |
| [#59](https://github.com/aadhithya/featherweight/issues/59) | The agent hash includes the input and output schemas |
| [#60](https://github.com/aadhithya/featherweight/issues/60) | Resumable jobs and the `ResultStore`; resume through it |
| [#61](https://github.com/aadhithya/featherweight/issues/61) | The `MetadataStore` abstract class, typed records and rows, `SqliteMetadataStore`, migrations, the metadata-only schema |
| [#62](https://github.com/aadhithya/featherweight/issues/62) | `PostgresMetadataStore` |
| [#63](https://github.com/aadhithya/featherweight/issues/63) | The guide, an example and the skill reference |
| [#286](https://github.com/aadhithya/featherweight/issues/286) | Older code reads newer rows; the trigger columns and operations (of the epic [#285](https://github.com/aadhithya/featherweight/issues/285)) |
| [#296](https://github.com/aadhithya/featherweight/issues/296) | The connection pool of `PostgresMetadataStore`, and calls made at the same time in the kit |
