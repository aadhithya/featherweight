<!-- nav:top -->
[Book](../README.md) › [Part 6: Bring your own storage](../README.md#part-6-bring-your-own-storage) › Postgres  [![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)
<!-- /nav:top -->

# Postgres

Switch the run log to Postgres.

The run log is a `MetadataStore`. `SqliteMetadataStore` is for local work and `PostgresMetadataStore` is for a deployment. They share one interface, so
one line changes. The runner, the jobs and the agents do not.

The book's container starts no database and does not install the Postgres driver, so run this chapter in a venv on your machine:

```text
pip install 'featherweight[postgres]'
docker run --rm -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16-alpine
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres python 6-1/app.py
```

<!-- code: code/6-1/app.py -->
```python
"""Chapter 6-1: the same run log, in Postgres. One line changes."""

import asyncio
import os

from featherweight import PostgresMetadataStore

DSN = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/postgres")


async def main() -> None:
    # Databases: SqliteMetadataStore (local), PostgresMetadataStore (a deployment), or your own (Chapter 6-4). The runner does not change.
    async with PostgresMetadataStore(
        DSN
    ) as metadata_store:  # it was SqliteMetadataStore(...): the tables are made in a schema of their own
        job_id = await metadata_store.create_job(
            "incident-report"
        )  # a job's row, written to Postgres: no model is needed
        job = await metadata_store.get_job(job_id)
        print(job.status.value if job else "no job")  # INIT


if __name__ == "__main__":
    asyncio.run(main())
```

```text
INIT
```

## What to notice

- The metadata stores are `SqliteMetadataStore` (local), `PostgresMetadataStore` (a deployment) and your own ([a metadata store](04-a-database.md)).
- The tables go in a schema of their own (`featherweight` by default), made by the same numbered migrations as in sqlite.
- Each process holds a pool of up to 5 connections (`pool_size=`, or `FTW_PG_POOL_SIZE`), and each call takes one of its own
  ([the connection pool](../../persistence.md#the-connection-pool-of-postgres)).
- Two things stay sqlite: `SqliteQueue` and the default result store need the sqlite database. With Postgres, bring a queue ([a job queue](03-a-job-queue.md))
  and pass a result store (`AgentRunner(metadata_store, results=...)`: [a result store](02-a-result-store.md)).

> **Why** there is no Postgres result store: where results live is your decision, so featherweight asks you for one. See [persistence](../../specs/persistence.md#postgres).

<!-- nav:bottom -->
---

[← Events and schedules](../05-in-production/07-events-and-schedules.md) · [Part 6: Bring your own storage](../README.md#part-6-bring-your-own-storage) · [A result store →](02-a-result-store.md)
<!-- /nav:bottom -->
