"""The scheduler and the schedule stores (docs/specs/scheduler.md). Both our stores run every rule, the Postgres one needs
FTW_TEST_POSTGRES_URL. The scheduler is given the time, so no clock is waited for, and no model is called."""

import asyncio
import contextlib
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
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


async def test_changing_only_start_at_moves_the_next_run(stores):
    store = await stores()
    first = await save(store, every=Every(days=2), start_at=datetime.now(UTC) + timedelta(days=5))
    same = await save(store, every=Every(days=2), start_at=first.start_at)
    assert same.next_due == first.next_due, "nothing of the timing changed"
    later = first.start_at + timedelta(days=3)
    moved = await save(store, every=Every(days=2), start_at=later)
    assert moved.start_at == later and moved.next_due == later, "only start_at changed, and the next run follows it"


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


async def test_an_input_that_no_longer_fits_the_client_is_tried_three_times_and_then_skipped(stores, db, queue, caplog):
    store = await stores(identity_type=Teacher)
    row = await save(store, identity=Teacher(user_id="u"))

    class Student(BaseModel):
        user_id: str

    scheduler = Scheduler(store, JobClient(db, queue, identity_type=Student))
    for _ in range(2):
        await scheduler.tick(now=row.next_due)
        assert (await store.get("s")).next_due == row.next_due, "it stays due for the first two tries"
    assert "schedule_broken" not in caplog.text
    await scheduler.tick(now=row.next_due)
    assert queue.sent == [] and (await store.get("s")).next_due == row.next_due + DAY
    assert "schedule_broken schedule_id=s error_type=TypeError" in caplog.text
    assert not (await store.get("s")).paused, "the schedule is not paused: the next run is tried"


async def test_a_value_error_of_the_queue_does_not_drop_the_run(stores, client, queue):
    store = await stores()
    row = await save(store)
    scheduler = Scheduler(store, client)
    refusals = [ValueError("the gateway answered with HTML"), ValueError("again")]
    send = queue.enqueue

    async def flaky(message):
        if refusals:
            raise refusals.pop(0)
        await send(message)

    queue.enqueue = flaky
    for _ in range(3):
        await scheduler.tick(now=row.next_due)
    assert len(queue.sent) == 1 and (await store.get("s")).next_due == row.next_due + DAY


async def test_the_three_tries_are_counted_for_each_run(stores, client, queue):
    store = await stores()
    row = await save(store)

    async def refuses(message):
        raise ValueError("always")

    queue.enqueue = refuses
    scheduler = Scheduler(store, client)
    for _ in range(3):
        await scheduler.tick(now=row.next_due)
    assert (await store.get("s")).next_due == row.next_due + DAY
    await scheduler.tick(now=row.next_due + DAY)
    assert (await store.get("s")).next_due == row.next_due + DAY, "the next run starts its own count: it is tried again"
    assert len(scheduler._failures) == 1


async def test_the_failures_that_are_counted_are_bounded(stores, client, queue, monkeypatch):
    from featherweight.scheduler import core

    monkeypatch.setattr(core, "REMEMBERED", 3)
    store = await stores()
    moment = now()
    for n in range(6):
        await save(store, f"s{n}")
        await stores.due_at(store, f"s{n}", moment)

    async def refuses(message):
        raise ValueError("always")

    queue.enqueue = refuses
    scheduler = Scheduler(store, client)
    await scheduler.tick(now=moment)
    assert len(scheduler._failures) <= 3


async def test_a_run_that_was_made_before_is_logged(stores, client, caplog):
    store = await stores()
    row = await save(store)
    made = await client.trigger(
        Shout, In(text="hi"), trigger=Trigger(source="schedule", id="s", scheduled_for=row.next_due)
    )
    caplog.set_level(logging.INFO)
    await Scheduler(store, client).tick(now=row.next_due)
    assert f"schedule_already_triggered schedule_id=s job_id={made}" in caplog.text
    assert (await store.get("s")).last_job_id == made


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
    ("statement", "paused", "moved"),
    [
        ("""UPDATE schedules SET input = '{"wrong": 1}'""", False, True),
        ("""UPDATE schedules SET identity = '{"user_id": "u"}', identity_kind = 'Nobody'""", False, True),
        ("UPDATE schedules SET job = 'not a name!'", False, True),
        ("UPDATE schedules SET timezone = 'Nowhere/Town'", False, False),  # this process cannot load it: it stays due
        ("UPDATE schedules SET cron = 'nonsense'", True, False),
        ("""UPDATE schedules SET every = '{"weeks": 1}'""", True, False),
    ],
)
async def test_a_spoiled_row_is_left_out_and_hides_no_other(stores, statement, paused, moved):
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
    assert (after.next_due > moment) is moved, (
        "a row that is moved on has its next time; the others are left as they were"
    )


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


async def test_run_clears_the_stop_request_when_it_ends_so_that_it_can_run_again(client):
    store = Counting()
    scheduler = Scheduler(store, client)
    for _ in range(2):
        before = store.asked
        running = asyncio.create_task(scheduler.run())
        await asyncio.sleep(0.05)
        assert store.asked > before and not running.done(), "this run did not go on after the stop of the one before"
        await scheduler.stop()
        await asyncio.wait_for(running, 5)
    again = asyncio.create_task(scheduler.run())
    await asyncio.sleep(0.05)
    assert not again.done(), "a stop that was answered once must not end the next run at once"
    await scheduler.stop()
    await asyncio.wait_for(again, 5)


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


KIT_AT = datetime(2020, 1, 1, 8, tzinfo=UTC)


def kit_sample(schedule_id: str, **changes: Any) -> DueSchedule:
    values: dict[str, Any] = {
        "id": schedule_id,
        "job": Shout,
        "input": In(text=schedule_id),
        "timezone": "Europe/London",
        "cron": "0 8 * * *",
        "next_due": KIT_AT,
    }
    return DueSchedule(**{**values, **changes})


def kit_samples() -> list[DueSchedule]:
    """What an application with two users, an interval in hours, a limit and a time zone of its own would have."""
    return [
        kit_sample("a", identity=Teacher(user_id="alice")),
        kit_sample(
            "b",
            identity=Teacher(user_id="bob"),
            cron=None,
            every=Every(hours=2),
            start_at=KIT_AT,
            skip_if_running=False,
        ),
        kit_sample("c", identity=Teacher(user_id="alice"), max_late=timedelta(minutes=30)),
        kit_sample("d", cron="30 9 * * 1", timezone="Asia/Kolkata"),
    ]


async def our_store(stores: Stores, schedules: list[DueSchedule]) -> Any:
    store = await stores(jobs=tuple({s.job for s in schedules}), identity_type=Teacher | None)
    await stores.sql("DELETE FROM schedules")
    for item in schedules:
        data, kind = store._identity.dump(item.identity)
        row = ScheduleRow(
            id=item.id,
            job=item.job.name,
            input=item.input.model_dump(mode="json"),
            identity=data,
            identity_kind=kind,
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

    await check_schedule_store(
        lambda schedules: our_store(stores, schedules),
        kit_samples(),
        pause=lambda store, schedule_id: store.pause(schedule_id),
        break_schedule=break_schedule,
    )


class MemorySchedules(ScheduleStore):
    """The smallest store of one's own, and ways to get it wrong."""

    def __init__(self, schedules: list[DueSchedule], fault: str = ""):
        self.rows = {item.id: item for item in schedules}
        self.broken: set[str] = set()
        self.paused: set[str] = set()
        self.fault = fault

    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        if self.broken and self.fault == "raises":
            raise ValueError("a broken row")
        left_out = set() if self.fault in ("hides", "stays at front") else self.broken
        found = sorted(
            (
                s
                for s in self.rows.values()
                if s.id not in left_out
                and (s.id not in self.paused or self.fault == "ignores pause")
                and (s.next_due <= now or self.fault == "future")
            ),
            key=lambda s: s.next_due,
            reverse=self.fault == "order",
        )
        if self.fault == "stays at front":  # reads one row more than it was asked for, and filters after
            found = [s for s in found[: limit + 1] if s.id not in self.broken]
        found = found[:limit]
        if self.fault == "hides":  # cuts at the limit first, and leaves the broken one out afterwards
            found = [s for s in found if s.id not in self.broken]
        if self.fault == "forgets":
            found = [s.model_copy(update={"max_late": None}) for s in found]
        if self.fault == "drops identity":
            found = [s.model_copy(update={"identity": None}) for s in found]
        if self.fault == "wrong identity":
            found = [s.model_copy(update={"identity": Teacher(user_id="alice") if s.identity else None}) for s in found]
        if self.fault == "unit lost":
            found = [
                s.model_copy(update={"every": Every(days=s.every.hours)}) if s.every and s.every.hours else s
                for s in found
            ]
        return found

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        if self.fault == "advance ignores id":  # finds the row by its time
            hit = [row for row in self.rows.values() if row.next_due == expected]
            schedule_id = hit[0].id if hit else schedule_id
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


def stop(store: MemorySchedules, schedule_id: str) -> None:
    store.paused.add(schedule_id)


async def test_a_store_of_ones_own_passes_the_kit():
    await check_schedule_store(MemorySchedules, kit_samples(), pause=stop, break_schedule=spoil)
    await check_schedule_store(MemorySchedules, kit_samples(), pause=None, break_schedule=None)


@pytest.mark.parametrize(
    "fault",
    [
        "order",
        "future",
        "forgets",
        "unconditional",
        "not atomic",
        "clears",
        "raises",
        "hides",
        "ignores pause",
        "advance ignores id",
        "drops identity",
        "wrong identity",
        "unit lost",
        "stays at front",
    ],
)
async def test_the_kit_finds_a_broken_rule(fault):
    with pytest.raises(AssertionError):
        await check_schedule_store(
            lambda schedules: MemorySchedules(schedules, fault), kit_samples(), pause=stop, break_schedule=spoil
        )


async def test_the_kit_checks_only_what_the_samples_show():
    plain = [kit_sample(name, next_due=KIT_AT) for name in "abcd"]  # no identity, no interval, no limit
    for fault in ("drops identity", "unit lost", "forgets"):
        await check_schedule_store(
            lambda schedules, fault=fault: MemorySchedules(schedules, fault), plain, pause=stop, break_schedule=spoil
        )


async def test_the_kit_names_what_came_back_different():
    with pytest.raises(AssertionError, match="a different identity"):
        await check_schedule_store(
            lambda schedules: MemorySchedules(schedules, "drops identity"),
            kit_samples(),
            pause=stop,
            break_schedule=spoil,
        )


async def test_the_kit_skips_a_check_only_when_it_is_told_to():
    with pytest.raises(AssertionError, match="paused"):
        await check_schedule_store(
            lambda schedules: MemorySchedules(schedules, "ignores pause"),
            kit_samples(),
            pause=stop,
            break_schedule=None,
        )
    await check_schedule_store(  # a store that cannot pause says so
        lambda schedules: MemorySchedules(schedules, "ignores pause"), kit_samples(), pause=None, break_schedule=spoil
    )
    with pytest.raises(TypeError):
        await check_schedule_store(MemorySchedules, kit_samples())  # ty: ignore[missing-argument]


@pytest.mark.parametrize("samples", [kit_samples()[:3], [kit_sample("a")] * 4])
async def test_the_kit_needs_four_samples_with_different_ids(samples):
    with pytest.raises(ValueError, match="at least four samples"):
        await check_schedule_store(MemorySchedules, samples, pause=None, break_schedule=None)


class Narrow(ScheduleStore):
    """A table of an application: integer ids, whole seconds, and no column for the job, the timing or any limit: those are fixed in
    its code."""

    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def due(self, now: datetime, limit: int) -> list[DueSchedule]:
        sql = "SELECT id, owner, topic, next_due, last_job FROM t WHERE off = 0 AND next_due <= ? ORDER BY next_due"
        async with self.db.execute(sql, (int(now.timestamp()),)) as cursor:
            rows = await cursor.fetchall()
        found = [
            kit_sample(
                str(row[0]),
                input=In(text=row[2]),
                identity=Teacher(user_id=row[1]),
                timezone="UTC",
                next_due=datetime.fromtimestamp(row[3], UTC),
                last_job_id=row[4],
            )
            for row in rows
            if row[2] is not None  # a row that was spoiled is left out
        ]
        return found[:limit]

    async def advance(self, schedule_id: str, expected: datetime, next_due: datetime, job_id: str | None) -> bool:
        cursor = await self.db.execute(
            "UPDATE t SET next_due = ?, last_job = COALESCE(?, last_job) WHERE id = ? AND next_due = ?",
            (int(next_due.timestamp()), job_id, int(schedule_id), int(expected.timestamp())),
        )
        await self.db.commit()
        return cursor.rowcount == 1

    async def close(self) -> None:
        await self.db.close()


async def narrow_store(schedules: list[DueSchedule]) -> Narrow:
    db = await aiosqlite.connect(":memory:")
    await db.execute(
        "CREATE TABLE t (id INTEGER PRIMARY KEY, owner TEXT, topic TEXT, next_due INTEGER, off INTEGER DEFAULT 0, last_job TEXT)"
    )
    for item in schedules:
        await db.execute(
            "INSERT INTO t (id, owner, topic, next_due, last_job) VALUES (?, ?, ?, ?, ?)",
            (int(item.id), item.identity.user_id, item.input.text, int(item.next_due.timestamp()), item.last_job_id),
        )
    await db.commit()
    return Narrow(db)


async def test_the_scheduler_works_with_a_store_that_keeps_times_to_the_second(client, queue):
    due = KIT_AT + timedelta(microseconds=123456)  # the table drops the fraction
    store = await narrow_store([kit_sample("1", timezone="UTC", identity=Teacher(user_id="u"), next_due=due)])
    try:
        scheduler = Scheduler(store, client)
        await scheduler.tick(now=KIT_AT + HOUR)
        assert len(queue.sent) == 1 and queue.sent[0].identity == {"user_id": "u"}
        await scheduler.tick(now=KIT_AT + HOUR)
        assert len(queue.sent) == 1, "it moved on: the same run is not made twice"
        assert [item.next_due for item in await store.due(KIT_AT + 2 * DAY, 10)] == [KIT_AT + DAY]
    finally:
        await store.close()


async def test_a_table_with_integer_ids_and_fixed_limits_passes_the_kit():
    make = narrow_store

    async def sql(store: Narrow, statement: str, schedule_id: str) -> None:
        await store.db.execute(statement, (int(schedule_id),))
        await store.db.commit()

    samples = [
        kit_sample(str(n + 1), timezone="UTC", input=In(text=f"t{n}"), identity=Teacher(user_id=user))
        for n, user in enumerate(["alice", "bob", "alice", "carol"])
    ]
    await check_schedule_store(
        make,
        samples,
        pause=lambda store, schedule_id: sql(store, "UPDATE t SET off = 1 WHERE id = ?", schedule_id),
        break_schedule=lambda store, schedule_id: sql(store, "UPDATE t SET topic = NULL WHERE id = ?", schedule_id),
    )


# the audit of the scheduler: what each fix says


async def test_a_time_zone_that_cannot_be_loaded_keeps_the_schedule_due_and_a_bad_timing_pauses_it(stores, caplog):
    store = await stores()
    moment = now()
    for schedule_id in ("zone", "cron"):
        await save(store, schedule_id)
        await stores.due_at(store, schedule_id, moment - HOUR)
    await stores.sql("UPDATE schedules SET timezone = 'Nowhere/Town' WHERE id = 'zone'")
    await stores.sql("UPDATE schedules SET cron = 'nonsense' WHERE id = 'cron'")
    assert await store.due(moment, 10) == []
    assert "schedule_zone_unavailable schedule_id=zone" in caplog.text
    assert "schedule_paused schedule_id=cron" in caplog.text
    zone, cron = await store.get("zone"), await store.get("cron")
    assert (zone.paused, cron.paused) == (False, True)
    await stores.sql("UPDATE schedules SET timezone = 'UTC' WHERE id = 'zone'")
    assert [s.id for s in await store.due(moment, 10)] == ["zone"], "it runs again once the time zone can be loaded"


async def test_a_row_that_cannot_be_read_is_paused_and_logged_as_a_pause(stores, caplog):
    store = await stores()
    row = await save(store)
    await stores.sql("""UPDATE schedules SET every = '{"weeks": 1}'""")
    assert await store.due(row.next_due, 10) == []
    assert "schedule_paused schedule_id=s" in caplog.text


async def test_a_row_that_cannot_be_read_is_replaced_by_save_and_left_out_by_list(stores, caplog):
    store = await stores()
    await save(store, "good")
    await save(store, "bad")
    await stores.sql("""UPDATE schedules SET every = '{"weeks": 1}' WHERE id = 'bad'""")
    assert [row.id for row in await store.list()] == ["good"]
    assert "schedule_unreadable schedule_id=bad" in caplog.text
    with pytest.raises(ValueError, match="'bad' cannot be read"):
        await store.get("bad")
    with pytest.raises(ValueError, match="'bad' cannot be read"):
        await store.resume("bad")
    await save(store, "bad", text="again")
    assert [row.id for row in await store.list()] == ["bad", "good"]
    assert (await store.get("bad")).input == {"text": "again"}


async def test_several_schedulers_over_more_than_a_batch_queue_every_run(stores, client, queue):
    stores_of = [await stores() for _ in range(3)]
    moment = now()
    total = 3 * BATCH
    for n in range(total):
        await save(stores_of[0], f"s{n:03}")
        await stores.due_at(stores_of[0], f"s{n:03}", moment)
    await asyncio.gather(*(Scheduler(store, client).tick(now=moment) for store in stores_of))
    assert len({message.job_id for message in queue.sent}) == total


async def test_a_schedule_that_always_fails_with_a_queue_error_keeps_its_place_in_front(stores, client, queue):
    store = await stores()
    moment = now()
    for n in range(BATCH + 1):
        await save(store, f"s{n:03}")
        await stores.due_at(store, f"s{n:03}", moment)
    queue.refuse = True  # a ConnectionError is not one of the two that are skipped after three tries
    scheduler = Scheduler(store, client)
    for _ in range(5):
        await scheduler.tick(now=moment)
    assert queue.sent == [] and (await store.get("s000")).next_due == moment


# a store that is saved, or cancelled, while it writes


async def test_a_save_without_an_input_that_loads_again_is_refused_and_says_which_field(stores):
    class Needs(BaseModel):
        text: str
        secret: str = Field(exclude=True)

    class NeedsJob(Job):
        name = "needs"
        version = "1"
        input_model = Needs
        output_model = Out

        async def run(self, ctx: JobContext, input: Needs) -> Out:
            return Out(text=input.text)

    store = await stores(jobs=(NeedsJob,))
    with pytest.raises(ValueError, match="secret: missing") as caught:
        await store.save("n", NeedsJob, Needs(text="t", secret="hunter2"), timezone="UTC", cron="0 8 * * *")
    assert "hunter2" not in str(caught.value), "a value of the input is never in an error"
    assert await store.get("n") is None


async def test_a_cancel_that_lands_while_the_write_waits_for_the_lock_leaves_the_store_usable(tmp_path):
    path = tmp_path / "schedules.db"
    store = SqliteScheduleStore(path, jobs=(Shout,))
    await store.connect()
    try:
        async with aiosqlite.connect(path) as other:
            await other.execute("BEGIN IMMEDIATE")  # the file's write lock is held by someone else
            waiting = asyncio.create_task(store.save("a", Shout, In(text="x"), timezone="UTC", cron="0 8 * * *"))
            await asyncio.sleep(0.2)  # its `BEGIN IMMEDIATE` is waiting
            waiting.cancel()
            await asyncio.sleep(0.1)
            assert not waiting.done(), (
                "the cancel ends when the wait ends: the connection must not be left inside a transaction"
            )
            await other.rollback()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, 5)
        assert not store._open.in_transaction, "the store was left inside a transaction"
        await asyncio.wait_for(store.save("b", Shout, In(text="y"), timezone="UTC", cron="0 8 * * *"), 5)
        assert [row.id for row in await store.list()] == ["b"]
    finally:
        await store.close()


@pytest.mark.parametrize("delay", [0, 0.0001, 0.0003, 0.001, 0.003, 0.01])
async def test_a_cancel_at_any_step_of_a_write_leaves_the_store_usable(tmp_path, delay):
    store = SqliteScheduleStore(tmp_path / "schedules.db", jobs=(Shout,))
    await store.connect()
    try:
        for n in range(6):
            task = asyncio.create_task(store.save(f"s{n}", Shout, In(text="x"), timezone="UTC", cron="0 8 * * *"))
            await asyncio.sleep(delay * (n + 1))
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.05)
        assert not store._open.in_transaction
        await asyncio.wait_for(store.save("last", Shout, In(text="y"), timezone="UTC", cron="0 8 * * *"), 5)
        assert "last" in [row.id for row in await store.list()]
    finally:
        await store.close()


# lookups


def named(name: str) -> type[Job]:
    return type(name, (Shout,), {"name": name})


class Lookups:
    """A `jobs_lookup` that counts what it is asked and how many answers it gives at once."""

    def __init__(self, jobs: dict[str, type[Job]], pause: float = 0.0):
        self.jobs, self.pause = jobs, pause
        self.asked: list[tuple[str, Any]] = []
        self.running = self.most = 0

    async def __call__(self, name: str, job_hash: str | None, identity: Any) -> type[Job] | None:
        self.asked.append((name, identity))
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await asyncio.sleep(self.pause)
            return self.jobs.get(name)
        finally:
            self.running -= 1


async def due_with_lookups(stores, kinds, lookup, per_kind=1):
    """Schedules of the given jobs, due now, and a store that was given no job and has to ask for all of them."""
    saving = await stores(jobs=tuple(kinds))
    moment = now()
    for index, kind in enumerate(kinds):
        for copy in range(per_kind):
            schedule_id = f"{index:02}-{copy:02}"
            await saving.save(schedule_id, kind, In(text="t"), timezone="UTC", cron="0 8 * * *")
            await stores.due_at(saving, schedule_id, moment)
    return await stores(jobs=(), jobs_lookup=lookup), moment


async def test_lookups_run_at_most_eight_at_once_and_once_for_each_job(stores):
    kinds = [named(f"job{n:02}") for n in range(20)]
    lookup = Lookups({kind.name: kind for kind in kinds}, pause=0.05)
    store, moment = await due_with_lookups(stores, kinds, lookup, per_kind=3)
    found = await store.due(moment, 100)
    assert len(found) == 60
    assert sorted(name for name, _ in lookup.asked) == sorted(kind.name for kind in kinds), "once for each job name"
    assert lookup.most == 8


async def test_a_lookup_is_asked_for_each_identity_with_its_own(stores):
    lookup = Lookups({"shout": Shout})
    first = await stores(jobs=(Shout,), identity_type=Teacher)
    moment = now()
    for user in ("u1", "u2", "u1"):
        await first.save(
            f"s-{user}-{len(lookup.asked)}-{uuid.uuid4().hex[:4]}",
            Shout,
            In(text="t"),
            timezone="UTC",
            cron="0 8 * * *",
            identity=Teacher(user_id=user),
        )
    for row in await first.list():
        await stores.due_at(first, row.id, moment)
    store = await stores(jobs=(), jobs_lookup=lookup, identity_type=Teacher)
    assert len(await store.due(moment, 10)) == 3
    assert sorted(identity.user_id for _, identity in lookup.asked) == ["u1", "u2"]


async def test_an_answer_is_kept_for_a_minute_and_then_asked_again(stores, monkeypatch):
    from featherweight.scheduler import stored

    clock = [1000.0]
    monkeypatch.setattr(stored, "time", SimpleNamespace(monotonic=lambda: clock[0]))  # not the clock of asyncio
    lookup = Lookups({"shout": Shout})
    store, moment = await due_with_lookups(stores, [Shout], lookup)
    await store.due(moment, 10)
    await store.due(moment, 10)
    assert len(lookup.asked) == 1, "the second call used the answer of the first"
    clock[0] += 59
    await store.due(moment, 10)
    assert len(lookup.asked) == 1
    clock[0] += 2
    await store.due(moment, 10)
    assert len(lookup.asked) == 2, "after 60 seconds it asks again, so a changed definition shows"


async def test_at_most_256_answers_are_kept(stores):
    kinds = [named(f"job{n:03}") for n in range(260)]
    lookup = Lookups({kind.name: kind for kind in kinds})
    store, moment = await due_with_lookups(stores, kinds, lookup)
    await store.due(moment, 1000)
    assert len(store._kept) == 256


async def test_a_timeout_is_remembered_but_another_failure_and_a_miss_are_not(stores, monkeypatch):
    from featherweight.scheduler import stored

    clock = [1000.0]
    monkeypatch.setattr(stored, "time", SimpleNamespace(monotonic=lambda: clock[0]))  # not the clock of asyncio
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "0.05")
    lookup = Lookups({"shout": Shout}, pause=10)
    store, moment = await due_with_lookups(stores, [Shout], lookup)
    for _ in range(3):
        assert await store.due(moment, 10) == []
    assert len(lookup.asked) == 1, "a hanging lookup is paid for once a minute, not at every tick"
    clock[0] += 61
    await store.due(moment, 10)
    assert len(lookup.asked) == 2

    raising = Lookups({})

    async def fails(name, job_hash, identity):
        raising.asked.append((name, identity))
        raise ConnectionError("away")

    store, moment = await due_with_lookups(stores, [Shout], fails)
    await store.due(moment, 10)
    await store.due(moment, 10)
    assert len(raising.asked) == 2, "a failure is never kept"

    miss = Lookups({})
    store, moment = await due_with_lookups(stores, [Shout], miss)
    await store.due(moment, 10)
    assert len(miss.asked) == 1 and len(store._kept) == 0, "a job that the lookup does not know is not kept"


async def test_the_lookup_timeout_is_the_setting_and_a_right_answer_that_comes_too_late_is_not_used(
    stores, monkeypatch
):
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "0.05")
    late = Lookups({"shout": Shout}, pause=0.3)  # the right job, but after the timeout
    store, moment = await due_with_lookups(stores, [Shout], late)
    assert store.jobs_lookup_timeout == 0.05
    assert await store.due(moment, 10) == [], "the answer came after the timeout: it does not count"

    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "5")
    patient = Lookups({"shout": Shout}, pause=0.3)
    store, moment = await due_with_lookups(stores, [Shout], patient)
    assert store.jobs_lookup_timeout == 5.0
    assert [s.id for s in await store.due(moment, 10)] == ["00-00"], "within a longer timeout the same answer is used"


async def test_a_hanging_lookup_does_not_hold_up_the_healthy_schedules(stores, monkeypatch):
    monkeypatch.setenv("FTW_JOBS_LOOKUP_TIMEOUT", "0.3")
    hanging = [named(f"slow{n:02}") for n in range(16)]

    async def lookup(name, job_hash, identity):
        if name.startswith("slow"):
            await asyncio.sleep(10)
        return Shout

    store, moment = await due_with_lookups(stores, [Shout, *hanging], lookup)
    started = asyncio.get_running_loop().time()
    found = await store.due(moment, 100)
    took = asyncio.get_running_loop().time() - started
    assert [s.job.name for s in found] == ["shout"]
    assert took < 1.5, f"16 lookups that hang took {took:.1f} s: they run together (8 at once, 0.3 s each)"


# the Postgres store's pool


async def test_a_postgres_schedule_store_takes_pool_size_like_the_metadata_store(monkeypatch):
    monkeypatch.delenv("FTW_PG_POOL_SIZE", raising=False)
    assert PostgresScheduleStore("postgresql://x", "s", 3).pool_size == 3
    assert PostgresScheduleStore("postgresql://x", "s", pool_size=4).pool_size == 4
    assert PostgresScheduleStore("postgresql://x").pool_size == 5
    monkeypatch.setenv("FTW_PG_POOL_SIZE", "7")
    assert PostgresScheduleStore("postgresql://x").pool_size == 7
    assert PostgresScheduleStore("postgresql://x", pool_size=2).pool_size == 2, "the argument wins"
    with pytest.raises(ValueError, match="pool_size"):
        PostgresScheduleStore("postgresql://x", pool_size=0)


@pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL")
async def test_the_pool_of_a_postgres_schedule_store_takes_its_size_from_the_environment(monkeypatch):
    monkeypatch.setenv("FTW_PG_POOL_SIZE", "2")
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    store = PostgresScheduleStore(URL, schema, jobs=(Shout,))
    await store.connect()
    try:
        assert store._pool.max_size == 2
    finally:
        await store.close()
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


@pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL")
async def test_the_pool_of_a_postgres_schedule_store_has_its_size():
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    store = PostgresScheduleStore(URL, schema, 3, jobs=(Shout,))
    await store.connect()
    try:
        assert store._pool.max_size == 3
    finally:
        await store.close()
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


# starting on a fresh schema


async def test_a_sqlite_store_that_waited_for_the_write_lock_looks_again_before_it_migrates(tmp_path):
    path = tmp_path / "schedules.db"
    first, second = SqliteScheduleStore(path, jobs=(Shout,)), SqliteScheduleStore(path, jobs=(Shout,))
    first_is_done = asyncio.Event()
    transaction = second._transaction

    @contextlib.asynccontextmanager
    async def after_the_first_one():  # the second has found nothing applied, and waits for the lock
        await first_is_done.wait()
        async with transaction() as conn:
            yield conn

    second._transaction = after_the_first_one
    waiting = asyncio.create_task(second.connect())
    await asyncio.sleep(0.1)
    await first.connect()
    first_is_done.set()
    try:
        await asyncio.wait_for(waiting, 5)  # not "table schedules already exists"
        async with second._open.execute("SELECT version FROM schedule_migrations") as cur:
            assert [row[0] for row in await cur.fetchall()] == [1]
    finally:
        await first.close()
        await second.close()


class AtABarrier:
    """Holds the first `parties` connections that are opened until all of them are open, so that they start together."""

    def __init__(self, monkeypatch, parties: int):
        self.barrier, self.left = asyncio.Barrier(parties), parties
        real = psycopg.AsyncConnection.connect.__func__

        async def connect(cls, *args, **kwargs):
            conn = await real(cls, *args, **kwargs)
            if self.left > 0:
                self.left -= 1
                await self.barrier.wait()
            return conn

        monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(connect))


@pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL")
async def test_several_processes_that_start_on_a_fresh_schema_make_the_tables_once(monkeypatch):
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    stores = [PostgresScheduleStore(URL, schema, 2, jobs=(Shout,)) for _ in range(4)]
    AtABarrier(monkeypatch, 4)
    try:
        await asyncio.wait_for(asyncio.gather(*(store.connect() for store in stores)), 30)
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("SET search_path TO {}").format(Identifier(schema)))
            cur = await conn.execute("SELECT version FROM schedule_migrations")
            assert [row[0] for row in await cur.fetchall()] == [1]
    finally:
        for store in stores:
            await store.close()
        monkeypatch.undo()
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


@pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL")
async def test_the_run_log_and_a_schedule_store_may_start_together_on_a_fresh_schema(monkeypatch):
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    schedules = PostgresScheduleStore(URL, schema, 2, jobs=(Shout,))
    run_log = PostgresMetadataStore(URL, schema=schema)
    AtABarrier(monkeypatch, 2)
    try:
        await asyncio.wait_for(asyncio.gather(schedules.connect(), run_log.connect()), 30)
    finally:
        await schedules.close()
        await run_log.close()
        monkeypatch.undo()
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))


class Recording:
    """A connection that writes down what finished, and for whom, and stays a while after a `FOR UPDATE`, as a slow network would."""

    def __init__(self, conn: Any, caller: int, done: list[tuple[int, str]]):
        self.conn, self.caller, self.done = conn, caller, done

    def transaction(self) -> Any:
        return self.conn.transaction()

    async def execute(self, sql: Any, parameters: Any = ()) -> Any:
        cur = await self.conn.execute(sql, parameters)
        if "FOR UPDATE" in str(sql):
            await asyncio.sleep(0.2)
        self.done.append((self.caller, str(sql)))
        return cur


@pytest.mark.skipif(not URL, reason="needs FTW_TEST_POSTGRES_URL")
async def test_postgres_changes_of_one_schedule_wait_for_each_other_by_a_lock_and_for_update():
    schema = f"ftw_test_{uuid.uuid4().hex[:12]}"
    store = PostgresScheduleStore(URL, schema, 8, jobs=(Shout,))
    await store.connect()
    done: list[tuple[int, str]] = []
    real, callers = store._connection, iter(range(100))

    @contextlib.asynccontextmanager
    async def recording():
        async with real() as conn:
            yield Recording(conn, next(callers), done)

    try:
        await save(store)
        await store.pause("s")
        store._connection = recording
        changes = [store.save("s", Shout, In(text=text), timezone="UTC", cron="0 8 * * *") for text in "bc"]
        await asyncio.gather(store.resume("s"), *changes)  # three changes of one schedule, at once

        by_caller = {n: [sql for who, sql in done if who == n] for n in {who for who, _ in done}}
        changing = {n: sqls for n, sqls in by_caller.items() if any("FOR UPDATE" in sql for sql in sqls)}
        assert len(changing) == 3
        for statements in changing.values():  # each takes the lock for this id, then reads the row `FOR UPDATE`
            assert "pg_advisory_xact_lock" in statements[0] and "FOR UPDATE" in statements[1]
        order = [who for who, _ in done if who in changing]
        assert order == sorted(order, key=lambda who: order.index(who)), f"the changes overlapped: {order}"
        assert len(set(order)) == 3 and all(order.count(who) == len(changing[who]) for who in changing)
    finally:
        store._connection = real
        await store.close()
        async with await psycopg.AsyncConnection.connect(URL, autocommit=True) as conn:
            await conn.execute(SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(Identifier(schema)))
