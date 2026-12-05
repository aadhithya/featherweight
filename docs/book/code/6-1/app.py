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
