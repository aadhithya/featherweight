# One job for one event

An email arrives twice, a webhook is retried, a scheduler runs the same tick again. `client.trigger` makes one job for each, and calling it again is safe.

```python
import asyncio
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from featherweight import (
    AgentRunner,
    JobAlreadyExists,
    JobClient,
    JobContext,
    JobWorker,
    SqliteMetadataStore,
    SqliteQueue,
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


async def once(client: JobClient, input: Report, trigger: Trigger) -> str:
    try:
        return await client.trigger(file_report, input, trigger=trigger)
    except JobAlreadyExists as exists:  # nothing was sent
        return exists.job_id


async def on_email(client: JobClient, mailbox_id: str, message_id: str, text: str) -> str:
    # the mailbox is in `source`: two mailboxes can have a message with the same id
    return await once(client, Report(text=text), Trigger(source=f"gmail:{mailbox_id}", id=message_id))


async def on_schedule(client: JobClient, user_id: str, due: datetime) -> str:
    # `due` is the time the run was meant for, not the time now: it is the same when the same run is tried again
    trigger = Trigger(source=f"schedule:{user_id}", id="weekly-report", scheduled_for=due)
    return await once(client, Report(text="the week"), trigger)


async def main() -> None:
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        queue = SqliteQueue(metadata_store)
        client = JobClient(metadata_store, queue)
        worker = JobWorker(metadata_store, queue, AgentRunner(metadata_store), jobs=[file_report])
        running = asyncio.create_task(worker.run())  # in real life a process of its own

        first = await on_email(client, "u1", "msg-7", "the numbers")
        again = await on_email(client, "u1", "msg-7", "the numbers")  # reported twice
        print("same email, same job:", first == again)

        due = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # a time zone is required
        week = await on_schedule(client, "u1", due)
        print("same run, same job:", week == await on_schedule(client, "u1", due))
        later = await on_schedule(client, "u1", due + timedelta(weeks=1))
        print("next week, same job:", week == later)

        for job_id in (first, week, later):
            print((await client.wait(job_id, timeout=30)).status.value)

        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
```

If `trigger` raises anything but `JobAlreadyExists`, let the sender of the event try again (an error status for a webhook): the next call finishes what is left. Nothing
retries it for you, and it is yours to receive events. For what comes due, [the scheduler](../scheduler.md) calls `trigger`. Read [the guide](../submitted-jobs.md#one-job-for-one-event-trigger) for the rules
and the known limits.
