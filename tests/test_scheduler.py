"""The scheduler and the schedule stores (docs/specs/scheduler.md). Both our stores run every rule, the Postgres one needs
FTW_TEST_POSTGRES_URL. The scheduler is given the time, so no clock is waited for, and no model is called."""

import asyncio
import contextlib
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite
import psycopg
import pytest
from psycopg.sql import SQL, Identifier
from pydantic import BaseModel, Field, ValidationError

from featherweight import JobClient, Trigger
from featherweight.jobs import Job, JobContext
from featherweight.models import Status
from featherweight.postgres import PostgresMetadataStore
from featherweight.scheduler import (
    DueSchedule,
    Every,
    PostgresScheduleStore,
    Scheduler,
    ScheduleRow,
    ScheduleStore,
    SqliteScheduleStore,
    next_run,
)
from featherweight.scheduler.core import BATCH
from featherweight.sqlite import SqliteMetadataStore
from featherweight.testing import MemoryQueue, check_schedule_store

URL = os.environ.get("FTW_TEST_POSTGRES_URL")
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


class In(BaseModel):
    text: str
    secret: str | None = Field(None, exclude=True)


class Out(BaseModel):
    text: str


class Shout(Job):
    name = "shout"
    version = "1"
    input_model = In
    output_model = Out

    async def run(self, ctx: JobContext, input: In) -> Out:
        return Out(text=input.text.upper())


class Whisper(Shout):
    name = "whisper"


class Teacher(BaseModel):
    user_id: str


class Queue(MemoryQueue):
    def __init__(self) -> None:
        super().__init__()
        self.refuse = False
        self.sent: list[Any] = []

    async def enqueue(self, message):
        if self.refuse:
            raise ConnectionError("the queue is away")
        self.sent.append(message)
        await super().enqueue(message)


class Stores:
    """Opens stores of one kind on one place, and spoils their rows."""

    def __init__(self, kind: str, path: Any, schema: str):
        self.kind, self.path, self.schema = kind, path, schema
        self.open: list[Any] = []

    async def __call__(self, jobs: Any = (Shout,), **options: Any) -> Any:
        if self.kind == "sqlite":
            store = SqliteScheduleStore(self.path, jobs=jobs, **options)
        else:
            store = PostgresScheduleStore(URL, self.schema, jobs=jobs, **options)
        await store.connect()
        self.open.append(store)
        return store

    async def sql(self, statement: str) -> None:
        if self.kind == "sqlite":
            async with aiosqlite.connect(self.path) as conn:
                await conn.execute(statement)
                await conn.commit()
        else:
            async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
                await conn.execute(SQL("SET search_path TO {}").format(Identifier(self.schema)))
                await conn.execute(statement.encode())

    async def due_at(self, store: Any, schedule_id: str, moment: datetime) -> None:
        """Set `next_due` as a store that was left alone would have it."""
        row = await store.get(schedule_id)
        assert await store.advance(schedule_id, row.next_due, moment, None)

    async def end(self) -> None:
        for store in self.open:
            await store.close()
        if self.kind == "postgres":
            async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
                await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(self.schema)))


@pytest.fixture(params=["sqlite", "postgres"])
async def stores(request, tmp_path):
    if request.param == "postgres" and not URL:
        pytest.skip("needs FTW_TEST_POSTGRES_URL (docker compose up -d postgres)")
    made = Stores(request.param, tmp_path / "schedules.db", f"ftw_test_{uuid.uuid4().hex[:12]}")
    try:
        yield made
    finally:
        await made.end()


@pytest.fixture
def queue():
    return Queue()


@pytest.fixture
def client(db, queue):
    return JobClient(db, queue)


def now() -> datetime:
    return datetime.now(UTC)


async def save(store: Any, schedule_id: str = "s", job: type[Job] = Shout, text: str = "hi", **options: Any) -> Any:
    options.setdefault("timezone", "UTC")
    if "every" not in options:
        options.setdefault("cron", "0 8 * * *")
    await store.save(schedule_id, job, In(text=text), **options)
    return await store.get(schedule_id)


async def finish(db: Any, job_id: str) -> None:
    await db.set_job_status(job_id, Status.SUCCESS)


# the stores


async def test_a_saved_schedule_reads_back_and_its_first_run_is_the_next_time(stores):
    store = await stores()
    before = now()
    row = await save(store, cron="30 9 * * *", timezone="Asia/Kolkata", max_late=timedelta(minutes=10))
    assert (row.id, row.job, row.input, row.cron, row.every) == ("s", "shout", {"text": "hi"}, "30 9 * * *", None)
    assert (row.paused, row.last_job_id, row.skip_if_running, row.max_late) == (
        False,
        None,
        True,
        timedelta(minutes=10),
    )
    assert row.next_due == next_run("30 9 * * *", "Asia/Kolkata", before)
    assert await store.get("no-such") is None
    assert [r.id for r in await store.list()] == ["s"]


async def test_a_field_that_is_excluded_is_not_kept(stores):
    store = await stores()
    await store.save("s", Shout, In(text="hi", secret="token"), cron="0 8 * * *", timezone="UTC")
    assert (await store.get("s")).input == {"text": "hi"}


async def test_a_new_interval_first_runs_one_interval_after_it_is_saved(stores):
    store = await stores()
    before = now()
    row = await save(store, every=Every(hours=3))
    assert before + 3 * HOUR <= row.next_due <= now() + 3 * HOUR
    assert row.start_at == row.next_due - 3 * HOUR and row.every == Every(hours=3)


async def test_saving_again_without_start_at_keeps_the_next_run(stores):
    store = await stores()
    first = await save(store, every=Every(days=2))
    again = await save(store, every=Every(days=2), text="changed")
    assert (again.next_due, again.start_at, again.input) == (first.next_due, first.start_at, {"text": "changed"})
    other = await save(store, every=Every(hours=1))
    assert other.start_at == first.start_at and other.next_due != first.next_due
    assert other.next_due == next_run(Every(hours=1), "UTC", now(), start_at=first.start_at)


async def test_start_at_is_the_first_run_when_it_is_to_come(stores):
    store = await stores()
    start = (now() + 5 * DAY).replace(microsecond=0)
    row = await save(store, every=Every(days=1), start_at=start)
    assert row.next_due == start and row.start_at == start


async def test_saving_again_keeps_pause_last_job_and_next_due_unless_the_timing_changes(stores):
    store = await stores()
    first = await save(store)
    moved = first.next_due + 3 * DAY
    assert await store.advance("s", first.next_due, moved, "job-1")
    await store.pause("s")
    again = await save(store, text="other", job=Shout, skip_if_running=False)
    assert (again.next_due, again.paused, again.last_job_id, again.skip_if_running) == (moved, True, "job-1", False)
    for options in ({"cron": "0 9 * * *"}, {"cron": "0 9 * * *", "timezone": "Asia/Kolkata"}):
        changed = await save(store, **options)
        assert changed.next_due == next_run(options["cron"], options.get("timezone", "UTC"), now())
        assert changed.paused and changed.last_job_id == "job-1"


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"cron": "0 8 * * *", "every": Every(days=1)}, ValueError),
        ({}, ValueError),
        ({"cron": "0 0 8 * * *"}, ValueError),
        ({"cron": "nonsense"}, ValueError),
        ({"cron": "0 8 * * *", "timezone": "Nowhere/Town"}, ValueError),
        ({"cron": "0 8 * * *", "start_at": datetime(2030, 1, 1, tzinfo=UTC)}, ValueError),
        ({"every": Every(days=1), "start_at": datetime(2030, 1, 1)}, ValueError),
        ({"every": timedelta(days=1)}, TypeError),
        ({"cron": "0 8 * * *", "max_late": timedelta(minutes=4)}, ValueError),
        ({"cron": "0 8 * * *", "identity": Teacher(user_id="u")}, TypeError),
    ],
)
async def test_save_checks_everything_before_it_writes(stores, options, error):
    store = await stores()
    options.setdefault("timezone", "UTC")
    with pytest.raises(error):
        await store.save("s", Shout, In(text="hi"), **options)
    assert await store.list() == []


async def test_save_checks_the_id_and_the_input(stores):
    store = await stores()
    for schedule_id in ("", "é" * 257):
        with pytest.raises(ValueError, match="id"):
            await save(store, schedule_id)
    with pytest.raises(TypeError, match="expects"):
        await store.save("s", Shout, Teacher(user_id="u"), cron="0 8 * * *", timezone="UTC")
    await save(store, "é" * 256)


async def test_pause_resume_and_delete(stores):
    store = await stores()
    row = await save(store)
    await stores.due_at(store, "s", now() - 30 * DAY)
    await store.pause("s")
    assert await store.due(now(), 10) == []
    await store.resume("s")
    resumed = await store.get("s")
    assert resumed.next_due == row.next_due and not resumed.paused, "nothing of the pause runs"
    await stores.due_at(store, "s", now() - DAY)
    await store.resume("s")  # not paused: left as it is
    assert [s.id for s in await store.due(now(), 10)] == ["s"]
    assert await store.delete("s") is True
    assert await store.delete("s") is False
    for action in (store.pause, store.resume):
        with pytest.raises(LookupError):
            await action("s")


async def test_an_interval_keeps_counting_from_start_at_after_a_pause(stores):
    store = await stores()
    start = (now() - 10 * DAY - HOUR).replace(microsecond=0)
    await save(store, every=Every(days=3), start_at=start)
    await store.pause("s")
    await store.resume("s")
    assert (await store.get("s")).next_due == start + 12 * DAY


async def test_two_saves_at_once_leave_one_schedule(stores):
    first, second = await stores(), await stores()
    await asyncio.gather(*(save(store, text=str(n)) for n, store in enumerate((first, second) * 4)))
    assert len(await first.list()) == 1


async def test_a_store_opened_again_keeps_its_schedules(stores):
    await save(await stores())
    assert [r.id for r in await (await stores()).list()] == ["s"]


async def test_a_store_that_is_not_connected_says_so(tmp_path):
    for store in (SqliteScheduleStore(tmp_path / "s.db"), PostgresScheduleStore("postgresql://nowhere/x")):
        with pytest.raises(RuntimeError, match="not connected"):
            await store.get("s")
    with pytest.raises(ValueError, match="schema"):
        PostgresScheduleStore("postgresql://nowhere/x", schema="Bad Name")
    with pytest.raises(ValueError, match="Two jobs"):
        SqliteScheduleStore(":memory:", jobs=[Shout, type("Other", (Shout,), {})])


async def test_a_database_in_memory():
    async with SqliteScheduleStore(":memory:", jobs=[Shout]) as store:
        await save(store)
        assert len(await store.list()) == 1


async def test_a_store_can_share_the_place_of_the_run_log(stores, queue):
    """The same sqlite file, or the same Postgres schema: each has tables and migrations of its own."""
    if stores.kind == "sqlite":
        run_log: Any = SqliteMetadataStore(stores.path)
    else:
        run_log = PostgresMetadataStore(URL, schema=stores.schema)
    async with run_log:
        store = await stores()
        row = await save(store)
        await Scheduler(store, JobClient(run_log, queue)).tick(now=row.next_due)
        assert (await run_log.get_job(queue.sent[0].job_id)).trigger_id == "s"


# the scheduler


async def test_a_schedule_that_is_due_makes_one_job_and_moves_on(stores, client, db, queue, caplog):
    store = await stores()
    row = await save(store, text="mail")
    scheduler = Scheduler(store, client)
    await scheduler.tick(now=row.next_due - timedelta(seconds=1))
    assert queue.sent == []
    at = row.next_due + timedelta(seconds=40)
    with caplog.at_level(logging.INFO, "featherweight"):
        await scheduler.tick(now=at)
        await scheduler.tick(now=at)
    [message] = queue.sent
    assert (message.job_name, message.input) == ("shout", {"text": "mail"})
    job = await db.get_job(message.job_id)
    assert (job.trigger_source, job.trigger_id, job.scheduled_for) == ("schedule", "s", row.next_due)
    after = await store.get("s")
    assert (after.next_due, after.last_job_id) == (row.next_due + DAY, message.job_id)
    assert f"schedule_triggered schedule_id=s name=shout job_id={message.job_id}" in caplog.text
    assert "mail" not in caplog.text


async def test_two_schedulers_on_one_store_make_one_job(stores, client, queue):
    first, second = await stores(), await stores()
    row = await save(first)
    at = row.next_due + timedelta(seconds=1)
    await asyncio.gather(Scheduler(first, client).tick(now=at), Scheduler(second, client).tick(now=at))
    assert len({message.job_id for message in queue.sent}) == 1
    assert (await first.get("s")).next_due == row.next_due + DAY


async def test_a_death_between_trigger_and_advance_makes_no_second_job(stores, client, queue):
    store = await stores()
    row = await save(store)
    at = row.next_due + timedelta(seconds=1)
    advance = store.advance

    async def dies(*args):
        raise ConnectionError("the process dies here")

    store.advance = dies
    await Scheduler(store, client).tick(now=at)
    assert len(queue.sent) == 1 and (await store.get("s")).next_due == row.next_due
    store.advance = advance
    await Scheduler(store, client).tick(now=at)
    after = await store.get("s")
    assert len(queue.sent) == 1
    assert (after.next_due, after.last_job_id) == (row.next_due + DAY, queue.sent[0].job_id)


async def test_a_queue_that_is_away_leaves_the_schedule_due(stores, client, queue, caplog):
    store = await stores()
    row = await save(store)
    at = row.next_due + timedelta(seconds=1)
    queue.refuse = True
    await Scheduler(store, client).tick(now=at)
    assert (await store.get("s")).next_due == row.next_due
    assert "schedule_not_queued schedule_id=s error_type=ConnectionError" in caplog.text
    queue.refuse = False
    await Scheduler(store, client).tick(now=at)
    assert len(queue.sent) == 1 and (await store.get("s")).next_due == row.next_due + DAY


async def test_nothing_is_queued_while_the_last_job_has_not_ended(stores, client, db, queue, caplog):
    store = await stores()
    row = await save(store)
    scheduler = Scheduler(store, client)
    await scheduler.tick(now=row.next_due)
    job_id = queue.sent[0].job_id
    await scheduler.tick(now=row.next_due + DAY)  # it still waits in the queue
    await db.set_job_status(job_id, Status.RUNNING)
    await scheduler.tick(now=row.next_due + 2 * DAY)
    skipped = await store.get("s")
    assert len(queue.sent) == 1
    assert (skipped.next_due, skipped.last_job_id) == (row.next_due + 3 * DAY, job_id)
    assert f"schedule_skipped schedule_id=s job_id={job_id}" in caplog.text
    await finish(db, job_id)
    await scheduler.tick(now=row.next_due + 3 * DAY)
    assert len(queue.sent) == 2


async def test_a_job_that_no_longer_exists_has_ended(stores, client, queue):
    store = await stores()
    row = await save(store)
    assert await store.advance("s", row.next_due, row.next_due, "job-that-was-deleted")
    await Scheduler(store, client).tick(now=row.next_due)
    assert len(queue.sent) == 1


async def test_without_skip_if_running_every_run_is_queued(stores, client, queue):
    store = await stores()
    row = await save(store, skip_if_running=False)
    scheduler = Scheduler(store, client)
    await scheduler.tick(now=row.next_due)
    await scheduler.tick(now=row.next_due + DAY)
    assert len(queue.sent) == 2


async def test_missed_runs_make_one_catch_up_run_the_latest(stores, client, db, queue):
    store = await stores()
    row = await save(store)
    await Scheduler(store, client).tick(now=row.next_due + 30 * DAY + HOUR)
    [message] = queue.sent
    assert (await db.get_job(message.job_id)).scheduled_for == row.next_due + 30 * DAY
    assert (await store.get("s")).next_due == row.next_due + 31 * DAY


@pytest.mark.parametrize(("late", "queued"), [(timedelta(minutes=10), 1), (timedelta(minutes=11), 0)])
async def test_a_run_later_than_max_late_is_not_triggered(stores, client, queue, caplog, late, queued):
    store = await stores()
    row = await save(store, max_late=timedelta(minutes=10))
    await Scheduler(store, client).tick(now=row.next_due + late)
    assert len(queue.sent) == queued
    assert (await store.get("s")).next_due == row.next_due + DAY
    assert ("schedule_late schedule_id=s scheduled_for=" in caplog.text) is (queued == 0)


async def test_a_late_interval_run_moves_no_later_one(stores, client, db, queue):
    store = await stores()
    row = await save(store, every=Every(hours=6))
    await Scheduler(store, client).tick(now=row.next_due + 5 * HOUR)
    assert (await store.get("s")).next_due == row.next_due + 6 * HOUR


async def test_an_input_that_no_longer_fits_the_client_is_broken_and_moved_on(stores, db, queue, caplog):
    store = await stores(identity_type=Teacher)
    row = await save(store, identity=Teacher(user_id="u"))

    class Student(BaseModel):
        user_id: str

    await Scheduler(store, JobClient(db, queue, identity_type=Student)).tick(now=row.next_due)
    assert queue.sent == [] and (await store.get("s")).next_due == row.next_due + DAY
    assert "schedule_broken schedule_id=s error_type=TypeError" in caplog.text


async def test_the_identity_travels_with_every_run(stores, client, queue):
    store = await stores(identity_type=Teacher)
    row = await save(store, identity=Teacher(user_id="u-1"))
    assert (row.identity, row.identity_kind) == ({"user_id": "u-1"}, "Teacher")
    await Scheduler(store, client).tick(now=row.next_due)
    assert (queue.sent[0].identity, queue.sent[0].identity_kind) == ({"user_id": "u-1"}, "Teacher")


async def test_an_id_in_use_by_another_trigger_source_is_not_the_schedules(stores, client, queue):
    store = await stores()
    row = await save(store)
    await client.trigger(Shout, In(text="hand"), trigger=Trigger(source="mail", id="s", scheduled_for=row.next_due))
    await Scheduler(store, client).tick(now=row.next_due)
    assert len(queue.sent) == 2


async def test_more_than_a_batch_is_dealt_with_in_one_tick(stores, client, queue):
    store = await stores()
    moment = now()
    for n in range(BATCH + 5):
        await save(store, f"s{n:03}")
        await stores.due_at(store, f"s{n:03}", moment)
    await Scheduler(store, client).tick(now=moment)
    assert len(queue.sent) == BATCH + 5


async def test_a_batch_that_cannot_move_is_asked_for_once(stores, client, queue):
    store = await stores()
    moment = now()
    for n in range(BATCH + 1):
        await save(store, f"s{n:03}")
        await stores.due_at(store, f"s{n:03}", moment)
    queue.refuse = True
    asked = []
    due = store.due

    async def counted(*args):
        asked.append(args)
        return await due(*args)

    store.due = counted
    await Scheduler(store, client).tick(now=moment)
    assert len(asked) == 1


# broken rows and the jobs of a store


async def test_a_job_that_nothing_knows_is_broken_and_works_again_when_it_is_known(stores, client, queue, caplog):
    first = await stores(jobs=(Shout, Whisper))
    broken = await save(first, "a", job=Whisper)
    good = await save(first, "b")
    store = await stores()  # a store that was not given `Whisper`
    at = max(broken.next_due, good.next_due)
    await Scheduler(store, client).tick(now=at)
    assert [m.job_name for m in queue.sent] == ["shout"]
    moved = await store.get("a")
    assert moved.next_due == broken.next_due + DAY and not moved.paused
    assert "schedule_broken schedule_id=a error_type=UnknownJob" in caplog.text
    await Scheduler(first, client).tick(now=moved.next_due)
    assert "whisper" in [m.job_name for m in queue.sent]


@pytest.mark.parametrize(
    ("statement", "paused"),
    [
        ("""UPDATE schedules SET input = '{"wrong": 1}'""", False),
        ("""UPDATE schedules SET identity = '{"user_id": "u"}', identity_kind = 'Nobody'""", False),
        ("UPDATE schedules SET job = 'not a name!'", False),
        ("UPDATE schedules SET timezone = 'Nowhere/Town'", True),
        ("UPDATE schedules SET cron = 'nonsense'", True),
        ("""UPDATE schedules SET every = '{"weeks": 1}'""", True),
    ],
)
async def test_a_spoiled_row_is_left_out_and_hides_no_other(stores, statement, paused):
    store = await stores()
    moment = now()
    for schedule_id in ("a", "b"):
        await save(store, schedule_id)
        await stores.due_at(store, schedule_id, moment - (HOUR if schedule_id == "a" else timedelta()))
    await stores.sql(f"{statement} WHERE id = 'a'")
    assert [s.id for s in await store.due(moment, 1)] == ["b"]
    assert [s.id for s in await store.due(moment, 10)] == ["b"]
    await stores.sql("UPDATE schedules SET timezone = 'UTC', cron = '0 8 * * *', every = NULL WHERE id = 'a'")
    after = await store.get("a")
    assert after.paused is paused
    assert (after.next_due > moment) is not paused, "a row that was not paused was moved to its next time"


async def test_the_lookup_is_asked_for_a_job_the_store_was_not_given(stores, client, queue):
    asked = []

    async def lookup(name, job_hash, identity):
        asked.append((name, job_hash, identity))
        return Whisper

    store = await stores(jobs=(), jobs_lookup=lookup, identity_type=Teacher)
    row = await save(store, job=Whisper, identity=Teacher(user_id="u"))
    await Scheduler(store, client).tick(now=row.next_due)
    assert asked == [("whisper", None, Teacher(user_id="u"))]
    assert [m.job_name for m in queue.sent] == ["whisper"]


@pytest.mark.parametrize("answer", ["raises", "slow", "another", "nonsense"])
async def test_a_lookup_that_fails_leaves_the_schedule_due(stores, client, queue, caplog, monkeypatch, answer):
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "0.05")

    async def lookup(name, job_hash, identity):
        if answer == "raises":
            raise ConnectionError("away")
        if answer == "slow":
            await asyncio.sleep(10)
        return Shout if answer == "another" else "not a job"

    store = await stores(jobs=(Shout,), jobs_lookup=lookup)
    first = await stores(jobs=(Shout, Whisper))
    broken = await save(first, "a", job=Whisper)
    good = await save(first, "b")
    at = max(broken.next_due, good.next_due)
    assert [s.id for s in await store.due(at, 1)] == ["b"]
    await Scheduler(store, client).tick(now=at)
    assert [m.job_name for m in queue.sent] == ["shout"]
    assert (await store.get("a")).next_due == broken.next_due
    assert "schedule_not_queued schedule_id=a error_type=JobLookupError" in caplog.text


async def test_a_lookup_that_knows_none_makes_the_schedule_broken(stores, caplog):
    async def lookup(name, job_hash, identity):
        return None

    first = await stores()
    row = await save(first)
    store = await stores(jobs=(), jobs_lookup=lookup)
    assert await store.due(row.next_due, 10) == []
    assert (await store.get("s")).next_due == row.next_due + DAY


# run and stop


class Counting(ScheduleStore):
    """A store of one's own, with nothing due, that fails its first question."""

    def __init__(self) -> None:
        self.asked = 0
        self.third = asyncio.Event()

    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        self.asked += 1
        if self.asked == 1:
            raise ConnectionError("the table is away")
        if self.asked == 3:
            self.third.set()
        return []

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        return False


async def test_tick_raises_what_due_raises(client):
    with pytest.raises(ConnectionError):
        await Scheduler(Counting(), client).tick()


async def test_run_goes_on_after_a_tick_that_failed_and_ends_when_stopped(client, caplog, monkeypatch):
    monkeypatch.setenv("FTW_SCHEDULER_INTERVAL", "0.01")
    async with Counting() as store:
        scheduler = Scheduler(store, client)
        running = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(store.third.wait(), 5)
        await scheduler.stop()
        await asyncio.wait_for(running, 5)
    assert "scheduler_tick_failed error_type=ConnectionError" in caplog.text


async def test_stop_does_not_wait_for_the_interval(client):
    store = Counting()
    scheduler = Scheduler(store, client)
    assert scheduler.interval == 60
    running = asyncio.create_task(scheduler.run())
    while not store.asked:
        await asyncio.sleep(0)
    await scheduler.stop()
    await asyncio.wait_for(running, 5)


async def test_run_can_be_cancelled(client):
    store = Counting()
    running = asyncio.create_task(Scheduler(store, client).run())
    while not store.asked:
        await asyncio.sleep(0)
    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running
    assert running.cancelled()


def test_a_due_schedule_is_checked_when_it_is_made():
    values: dict[str, Any] = {
        "id": "s",
        "job": Shout,
        "input": In(text="x"),
        "timezone": "UTC",
        "next_due": datetime(2027, 1, 1, tzinfo=UTC),
        "cron": "0 8 * * *",
    }
    assert DueSchedule(**values).skip_if_running
    for changes in (
        {"cron": None},
        {"every": Every(days=1)},
        {"cron": None, "every": Every(days=1)},
        {"start_at": datetime(2027, 1, 1, tzinfo=UTC)},
        {"timezone": "x"},
        {"next_due": datetime(2027, 1, 1)},
        {"max_late": timedelta(minutes=1)},
        {"id": ""},
        {"owner": "someone"},
    ):
        with pytest.raises(ValidationError):
            DueSchedule(**{**values, **changes})


# the conformance kit


async def our_store(stores: Stores, schedules: list[DueSchedule]) -> Any:
    store = await stores(jobs=tuple({s.job for s in schedules}))
    await stores.sql("DELETE FROM schedules")
    for item in schedules:
        row = ScheduleRow(
            id=item.id,
            job=item.job.name,
            input=item.input.model_dump(mode="json"),
            cron=item.cron,
            every=item.every,
            start_at=item.start_at,
            timezone=item.timezone,
            next_due=item.next_due,
            last_job_id=item.last_job_id,
            skip_if_running=item.skip_if_running,
            max_late=item.max_late,
        )
        await store._modify(item.id, lambda old, row=row: row)
    return store


async def test_our_stores_pass_the_kit(stores):
    async def break_schedule(store: Any, schedule_id: str) -> None:
        await stores.sql(f"UPDATE schedules SET job = 'gone' WHERE id = '{schedule_id}'")

    await check_schedule_store(lambda schedules: our_store(stores, schedules), break_schedule)


class MemorySchedules(ScheduleStore):
    """The smallest store of one's own, and ways to get it wrong."""

    def __init__(self, schedules: list[DueSchedule], fault: str = ""):
        self.rows = {item.id: item for item in schedules}
        self.broken: set[str] = set()
        self.fault = fault

    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        if self.broken and self.fault == "raises":
            raise ValueError("a broken row")
        left_out = set() if self.fault == "hides" else self.broken
        found = sorted(
            (s for s in self.rows.values() if s.id not in left_out and (s.next_due <= now or self.fault == "future")),
            key=lambda s: s.next_due,
            reverse=self.fault == "order",
        )[:limit]
        if self.fault == "hides":  # cuts at the limit first, and leaves the broken one out afterwards
            found = [s for s in found if s.id not in self.broken]
        if self.fault == "forgets":
            found = [s.model_copy(update={"max_late": None}) for s in found]
        return found

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        row = self.rows.get(schedule_id)
        if row is None or (row.next_due != expected and self.fault != "unconditional"):
            return False
        if self.fault == "not atomic":
            await asyncio.sleep(0)
        update: dict[str, Any] = {"next_due": next_due}
        if job_id is not None or self.fault == "clears":
            update["last_job_id"] = job_id
        self.rows[schedule_id] = self.rows[schedule_id].model_copy(update=update)
        return True


def spoil(store: MemorySchedules, schedule_id: str) -> None:
    store.broken.add(schedule_id)


async def test_a_store_of_ones_own_passes_the_kit():
    await check_schedule_store(MemorySchedules, spoil)
    await check_schedule_store(MemorySchedules)


@pytest.mark.parametrize(
    "fault", ["order", "future", "forgets", "unconditional", "not atomic", "clears", "raises", "hides"]
)
async def test_the_kit_finds_a_broken_rule(fault):
    with pytest.raises(AssertionError):
        await check_schedule_store(lambda schedules: MemorySchedules(schedules, fault), spoil)
