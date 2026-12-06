# Finding and failing stuck jobs

A job on a queue can be left unfinished with no worker working on it: its worker died and its message has not come back (or never will), or it was never put on the queue. A sweep that you run on a schedule of your
own lists those jobs, sends again the ones it can, fails the rest, and resumes what can be resumed. It is for jobs on a queue, with a client and workers, not for jobs that run in your own process.

```python
import asyncio
from datetime import timedelta

from pydantic import BaseModel

from featherweight import (
    AgentRunner,
    JobAlreadyExists,
    JobClient,
    JobContext,
    JobWorker,
    SqliteMetadataStore,
    SqliteQueue,
    StuckJob,
    Trigger,
    default_db_path,
    job,
)


class Report(BaseModel):
    text: str


class Filed(BaseModel):
    characters: int


@job
async def file_report(ctx: JobContext, input: Report) -> Filed:  # your pipeline: it needs no model here
    return Filed(characters=len(input.text))


# Yours: featherweight keeps no input of a job, so only you can send one again.
mails: dict[tuple[str, str], Report] = {}  # by the source and the id of a trigger: your inbox
submitted: dict[str, Report] = {}  # by job id: what you submitted


async def sweep(client: JobClient, older_than: timedelta) -> list[str]:
    queued: list[str] = []  # the jobs that this sweep put on the queue
    give_up: list[StuckJob] = []
    for found in await client.list_stuck(older_than=older_than):  # the oldest first, 100 at most
        if found.can_trigger_again and found.trigger is not None:
            if (
                found.trigger.source == "schedule"
            ):  # a schedule's: its scheduler sends it again, with the input it saved
                continue
            mail = mails.get((found.trigger.source, found.trigger.id)) if found.name == file_report.name else None
            if (
                mail is None
            ):  # not a job and an event that you know: failing it would end its trigger, so say so and leave it
                print("no input for:", found.job_id)
                continue
            try:  # the same job is queued: nothing new is made
                queued.append(await client.trigger(file_report, mail, trigger=found.trigger))
                print("sent again:", found.reason.value)
            except JobAlreadyExists:  # someone else queued it in the meantime
                pass
        else:
            give_up.append(found)

    failed = set(await client.fail_stuck(give_up))  # one that moved on since the list is left alone
    for found in give_up:
        if found.job_id not in failed:
            continue
        print("failed:", found.reason.value)
        if found.can_resume and found.job_id in submitted:  # a new job, which reuses the finished steps
            queued.append(await client.submit(file_report, submitted[found.job_id], resume_from=found.job_id))
            print("resumed")
    return queued


async def a_send_that_failed(client: JobClient, queue: SqliteQueue) -> None:
    """To have something to find: the queue refuses, so the job of a trigger is left `INIT`, never queued."""
    send = queue.enqueue

    async def refuse(message):
        raise ConnectionError("the queue is down")

    queue.enqueue = refuse
    mails["gmail:u1", "msg-7"] = Report(text="the numbers")
    try:
        await client.trigger(file_report, mails["gmail:u1", "msg-7"], trigger=Trigger(source="gmail:u1", id="msg-7"))
    except ConnectionError:
        pass
    queue.enqueue = send


async def a_worker_that_died(metadata_store: SqliteMetadataStore, client: JobClient, queue: SqliteQueue) -> None:
    """To have something to find: a job taken by a worker that is gone, and whose message is gone too."""
    report = Report(text="the week")
    job_id = await client.submit(file_report, report, resumable=True)
    submitted[job_id] = report
    delivery = await queue.receive(1.0)
    await queue.ack(delivery)
    await metadata_store.start_job(job_id, "a-worker-that-died", 0.01)  # `RUNNING`, with a lease that runs out at once


async def main() -> None:
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        queue = SqliteQueue(metadata_store)
        client = JobClient(metadata_store, queue)
        await a_worker_that_died(metadata_store, client, queue)
        await a_send_that_failed(client, queue)
        await asyncio.sleep(0.1)

        queued = await sweep(client, older_than=timedelta(milliseconds=50))  # in real life: minutes, not milliseconds

        worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[file_report])
        running = asyncio.create_task(worker.run())
        for job_id in queued:
            print((await client.wait(job_id, timeout=30)).status.value)
        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
```

Choose `older_than` well above the time that a send can take: a job that is being sent right now looks like one that never was. For `WORKER_LOST` it must also be well above the time that the queue takes to deliver an unacknowledged message again, or you fail a job that another worker was about to take over. A job of a schedule is left to its scheduler, which sends it again with the input it saved; once a newer run has replaced it, you may fail it. A job whose input you do not have is named and left alone, not failed. Nothing runs the sweep for you. Read [the guide](../submitted-jobs.md#stuck-jobs)
for what is listed and the known limits.
