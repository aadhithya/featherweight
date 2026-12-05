"""Chapter 5-1: the worker as a process of its own. It takes jobs from the queue until it is stopped."""

import asyncio

from digest import summarise_all

from featherweight import AgentRunner, JobWorker, SqliteMetadataStore, SqliteQueue, default_db_path


async def main() -> None:
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        # takes jobs from the queue until it is stopped
        await JobWorker(
            metadata_store, SqliteQueue(metadata_store), AgentRunner(metadata_store), jobs=[summarise_all]
        ).run()


if __name__ == "__main__":
    asyncio.run(main())
