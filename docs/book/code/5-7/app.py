"""Chapter 5-7: a job started by an event, and a job started by a schedule."""

import asyncio
from pathlib import Path

from digest import Reports, summarise_all
from once import once
from sweep import sweep

from featherweight import AgentRunner, JobClient, JobWorker, SqliteMetadataStore, SqliteQueue, Trigger, default_db_path
from featherweight.scheduler import Scheduler, SqliteScheduleStore


async def main() -> None:
    reports = Reports(paths=sorted(str(p) for p in Path("reports").glob("*.txt"))[:1])  # one is enough here
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        queue = SqliteQueue(metadata_store)
        client = JobClient(metadata_store, queue)
        worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[summarise_all])
        running = asyncio.create_task(worker.run())

        event = Trigger(source="mail:ops", id="msg-7")  # the mailbox, and the id that the message has
        first = await once(client, reports, event)
        print("same event, same job:", first == await once(client, reports, event))

        async with SqliteScheduleStore(default_db_path(), jobs=[summarise_all]) as store:
            await store.save("morning", summarise_all, reports, cron="0 8 * * *", timezone="Europe/London")
            row = await store.get("morning")
            assert row is not None
            await Scheduler(store, client).tick(now=row.next_due)  # as if it were 8:00. In real life: `run()`
            row = await store.get("morning")
            assert row is not None and row.last_job_id is not None

        print("event:", (await client.wait(first)).status.value)
        print("scheduled:", (await client.wait(row.last_job_id)).status.value)
        await sweep(client, {event.source: reports})  # what you kept, by the source of the event

        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
