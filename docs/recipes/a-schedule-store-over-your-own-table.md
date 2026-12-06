# A schedule store over your own table

Your application has users, and a table of what each of them asked to be run. Make that table the [schedule store](../scheduler.md): there is one record for each schedule, with your columns and your rules, and
featherweight learns only what is due. The class writes `due` and `advance`, which the scheduler calls. Creating, listing and deleting are your application's, written as you like.

```python
import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import aiosqlite
from pydantic import BaseModel

from featherweight import (
    AgentRunner,
    JobClient,
    JobContext,
    JobWorker,
    SqliteMetadataStore,
    SqliteQueue,
    default_db_path,
    job,
)
from featherweight.scheduler import DueSchedule, Every, Scheduler, ScheduleStore, next_run

logger = logging.getLogger("app.schedules")


class User(BaseModel):  # your identity: who a run is for
    user_id: str


class Digest(BaseModel):
    topic: str


class Written(BaseModel):
    text: str


@job
async def write_digest(ctx: JobContext, input: Digest) -> Written:  # your pipeline: it needs no model here
    return Written(text=f"{input.topic} for {ctx.identity.user_id if ctx.identity else 'nobody'}")


TABLE = """
CREATE TABLE IF NOT EXISTS digests (
    id TEXT PRIMARY KEY,
    user_id TEXT,                 -- yours: who it is for, and who may change it
    title TEXT NOT NULL,          -- yours: what your screens show
    job TEXT NOT NULL, input TEXT NOT NULL,
    cron TEXT, every TEXT, start_at TEXT, timezone TEXT NOT NULL,
    next_due TEXT NOT NULL, last_job_id TEXT, paused INTEGER NOT NULL DEFAULT 0,
    skip_if_running INTEGER NOT NULL DEFAULT 1, max_late REAL,
    CHECK ((cron IS NULL) <> (every IS NULL))  -- a schedule has one of the two, never both and never neither
)
"""


def stamp(moment: datetime) -> str:  # UTC in one format, so that the texts compare as the times do
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


class DigestSchedules(ScheduleStore):
    def __init__(self, db: aiosqlite.Connection, jobs: dict):
        self.db, self.jobs = db, jobs

    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        self.db.row_factory = aiosqlite.Row
        async with self.db.execute(
            "SELECT * FROM digests WHERE paused = 0 AND next_due <= ? ORDER BY next_due, id", (stamp(now),)
        ) as cursor:
            rows = await cursor.fetchall()
        found: list[DueSchedule] = []
        for row in rows:
            try:
                found.append(self.schedule(row))
            except Exception:  # one bad row must not stop the others: leave it out, and move it out of the way
                logger.exception("bad schedule %s", row["id"])
                await self.set_aside(row, now)
            if len(found) == limit:
                break
        return found

    def schedule(self, row: aiosqlite.Row) -> DueSchedule:
        job_class = self.jobs[row["job"]]
        return DueSchedule(
            id=row["id"],
            job=job_class,
            input=job_class.input_model.model_validate_json(row["input"]),
            identity=User(user_id=row["user_id"]) if row["user_id"] else None,  # read it fresh, if you like
            cron=row["cron"],
            every=Every.model_validate_json(row["every"]) if row["every"] else None,
            start_at=row["start_at"],
            timezone=row["timezone"],
            next_due=row["next_due"],
            last_job_id=row["last_job_id"],
            skip_if_running=bool(row["skip_if_running"]),
            max_late=timedelta(seconds=row["max_late"]) if row["max_late"] else None,
        )

    async def set_aside(self, row: aiosqlite.Row, now: datetime) -> None:
        try:
            every = Every.model_validate_json(row["every"]) if row["every"] else None
            start_at = datetime.fromisoformat(row["start_at"]) if row["start_at"] else None
            following = next_run(every or row["cron"], row["timezone"], now, start_at=start_at)
        except (
            Exception
        ):  # its timing is what is wrong, or it cannot be read at all: there is no next time to move it to
            await self.db.execute("UPDATE digests SET paused = 1 WHERE id = ?", (row["id"],))
            await self.db.commit()
        else:
            await self.advance(row["id"], datetime.fromisoformat(row["next_due"]), following, None)

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        # one statement that checks and writes: two schedulers cannot both move it
        cursor = await self.db.execute(
            "UPDATE digests SET next_due = ?, last_job_id = COALESCE(?, last_job_id) WHERE id = ? AND next_due = ?",
            (stamp(next_due), job_id, schedule_id, stamp(expected)),
        )
        await self.db.commit()
        return cursor.rowcount == 1


async def subscribe(db: aiosqlite.Connection, schedule_id: str, user: User, topic: str) -> datetime:
    """Your write path, behind your own check of who is asking. `next_run` says when it is first due."""
    first = next_run("0 8 * * *", "Europe/London", datetime.now(UTC))
    await db.execute(
        "INSERT INTO digests (id, user_id, title, job, input, cron, timezone, next_due) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            schedule_id,
            user.user_id,
            f"Daily {topic}",
            write_digest.name,
            json.dumps({"topic": topic}),
            "0 8 * * *",
            "Europe/London",
            stamp(first),
        ),
    )
    await db.commit()
    return first


async def main() -> None:
    async with SqliteMetadataStore(default_db_path()) as metadata_store, aiosqlite.connect(":memory:") as db:
        await db.execute(TABLE)
        queue = SqliteQueue(metadata_store)
        schedules = DigestSchedules(db, {write_digest.name: write_digest})
        first = await subscribe(db, "d-1", User(user_id="u1"), "incidents")

        scheduler = Scheduler(schedules, JobClient(metadata_store, queue, identity_type=User))
        await scheduler.tick(now=first)  # as if it were due now. In real life: `await scheduler.run()`

        runner = AgentRunner(metadata_store, identity_type=User)
        worker = JobWorker(metadata_store, queue, runner, jobs=[write_digest], identity_type=User)
        running = asyncio.create_task(worker.run())
        async with db.execute("SELECT title, last_job_id FROM digests") as cursor:
            title, job_id = await cursor.fetchone()
        print(title, (await scheduler.client.wait(job_id, timeout=30)).status.value)
        print((await scheduler.client.result(write_digest, job_id)).text)
        await worker.stop()
        await running


if __name__ == "__main__":
    asyncio.run(main())
```

**Check it with the kit.** You give the kit **examples of your own schedules**, and what an example holds must come back: the kit makes no job, input or identity of its own, so it asks nothing
of how your table looks. It sets only `next_due` and `last_job_id`. `make_store(schedules)` returns a store of yours, open, that holds exactly these `DueSchedule`s; `pause(store, id)` pauses one;
`break_schedule(store, id)` spoils one stored row, so that the kit can see that it hides no other. Give at least four examples that differ in everything your application lets differ: here, two users
(the identity is checked), and a row whose limit and interval are the table's own. The kit checks only what the examples show.

```python
from featherweight.testing import check_schedule_store

KIT_TIME = datetime(2020, 1, 1, 8, 0, tzinfo=UTC)  # the kit sets next_due itself
SAMPLES = [
    DueSchedule(
        id=f"kit-{n}",
        job=write_digest,
        input=Digest(topic=f"topic {n}"),
        identity=User(user_id=user),
        timezone="Europe/London",
        cron="0 8 * * *",
        next_due=KIT_TIME,
    )
    for n, user in enumerate(["u1", "u2", "u1", "u3"])
]


async def make_store(schedules: list[DueSchedule]) -> ScheduleStore:
    db = await aiosqlite.connect(":memory:")
    await db.execute(TABLE)
    for item in schedules:
        await db.execute(
            "INSERT INTO digests (id, user_id, title, job, input, cron, every, start_at, timezone, next_due, last_job_id, "
            "skip_if_running, max_late) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item.id,
                item.identity.user_id if item.identity else None,
                "kit",
                item.job.name,
                item.input.model_dump_json(),
                item.cron,
                item.every.model_dump_json(exclude_none=True) if item.every else None,
                stamp(item.start_at) if item.start_at else None,
                item.timezone,
                stamp(item.next_due),
                item.last_job_id,
                int(item.skip_if_running),
                item.max_late.total_seconds() if item.max_late else None,
            ),
        )
    await db.commit()
    return KitSchedules(db, {item.job.name: item.job for item in schedules})


class KitSchedules(DigestSchedules):
    async def close(self) -> None:  # the kit closes what `make_store` opened
        await self.db.close()


async def pause(store: DigestSchedules, schedule_id: str) -> None:
    await store.db.execute("UPDATE digests SET paused = 1 WHERE id = ?", (schedule_id,))
    await store.db.commit()


async def break_schedule(store: DigestSchedules, schedule_id: str) -> None:
    await store.db.execute("UPDATE digests SET job = 'gone' WHERE id = ?", (schedule_id,))
    await store.db.commit()


async def test_my_schedules() -> None:
    await check_schedule_store(make_store, SAMPLES, pause=pause, break_schedule=break_schedule)
```

`pause` and `break_schedule` have no default, so that you cannot forget them; pass `None` for one that your table cannot do, and the kit skips that check.

- **One bad row must not stop the rest.** A job you renamed or an input that no longer fits is left out and moved to its next time, and a row whose timing cannot be read is paused. The table's `CHECK`
  keeps a row with neither `cron` nor `every` out in the first place.
- **`advance` is one conditional statement.** That is what lets several schedulers run, and what leaves a schedule that a user just changed alone.
- **You set `next_due`** when you create a schedule, change its timing or resume it, with `next_run`. For an interval, keep a `start_at` too.
- **Authorization is yours.** featherweight is given an identity and never asks whose a schedule is.
- This sketch reads every due row at once. With many, read a page at a time.
