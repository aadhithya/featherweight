# Dead letters of your own queue

Your queue gives up on a message after its limit of deliveries. The job does not know, and stays as it was. Your dead-letter handler ends it with `client.fail(job_id)`.
`SqliteQueue` does this itself, so this is for a [queue of your own](../submitted-jobs.md#your-own-queue).

`on_dead_letter` is the part to copy. Here `MemoryQueue` stands in for your queue, and `main` hands the handler the messages that your broker would.

```python
import asyncio

from pydantic import BaseModel

from featherweight import (
    AgentRunner,
    JobClient,
    JobContext,
    JobWorker,
    SqliteMetadataStore,
    Status,
    default_db_path,
    job,
)
from featherweight.testing import MemoryQueue


async def on_dead_letter(client: JobClient, job_id: str) -> bool:
    """True: done with this dead letter. False: keep it, and call again after the job's lease (FTW_JOB_LEASE)."""
    if await client.fail(job_id):
        return True  # the job is FAILED, with error type DeadLettered
    try:
        row = await client.status(job_id)
    except LookupError:
        return True  # no such job
    return row.status in (Status.SUCCESS, Status.FAILED, Status.CANCELLED)  # final: nothing to end


class Report(BaseModel):
    text: str


class Filed(BaseModel):
    characters: int


started, release = asyncio.Event(), asyncio.Event()  # only to hold a job in the middle of its run


@job
async def file_report(ctx: JobContext, input: Report) -> Filed:  # your pipeline: it needs no model here
    started.set()
    await release.wait()
    return Filed(characters=len(input.text))


async def main() -> None:
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        queue = MemoryQueue()
        client = JobClient(metadata_store, queue)

        # the queue gives up on a message before any worker has run its job
        lost = await client.submit(file_report, Report(text="the numbers"), resumable=True)
        delivery = await queue.receive(1.0)
        await queue.ack(delivery)  # your broker moves it to its dead-letter queue
        print("done with it:", await on_dead_letter(client, delivery.message.job_id))
        row = await client.status(lost)
        print(row.status.value, row.error_type)

        # a dead letter for a job that a worker is running
        worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[file_report])
        running = asyncio.create_task(worker.run())  # in real life a process of its own
        busy = await client.submit(file_report, Report(text="the week"))
        await started.wait()
        print("done with it:", await on_dead_letter(client, busy))  # its lease is alive
        release.set()
        print((await client.wait(busy, timeout=30)).status.value)
        print("done with it:", await on_dead_letter(client, busy))  # it is final, and stays as it is

        # later, the user decides to run the lost job: resume it if it was resumable, or submit it again
        resume_from = lost if row.resumable else None
        again = await client.submit(file_report, Report(text="the numbers"), resume_from=resume_from)
        print((await client.wait(again, timeout=30)).status.value)

        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
```

- **Keep the dead letter while the handler returns `False`**, and have your queue hand it over again after the job's lease (`FTW_JOB_LEASE`, 60 seconds by default).
  A worker that is alive renews the lease, so this can take several calls. If the handler raises (the database is down, say), keep the dead letter too.
- **The failed job is not retried.** Running it again is a new job. featherweight keeps no inputs, so you pass the input again, and the [identity](../submitted-jobs.md#who-the-job-is-for-the-identity) if it has one.
- **A known limit:** `client.fail` gets only a `job_id`. If a job has two messages and your queue gives up on one, it can fail the job while the other is still queued,
  and a worker then skips that one. `SqliteQueue` does not have this limit. [When it happens](../specs/submitted-jobs.md#a-second-message).

The [spec](../specs/submitted-jobs.md#several-workers) says which jobs `client.fail` ends.
