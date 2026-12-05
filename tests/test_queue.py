"""The job queue: the contract against both queues, and what is particular to sqlite. No model is called."""

import asyncio
import unicodedata

import pytest
from fakes import settings
from pydantic import ValidationError

from featherweight.db import JobOwner, Status
from featherweight.queue import DEAD_LETTERED, Delivery, JobMessage, JobQueue, SqliteQueue
from featherweight.sqlite import SqliteMetadataStore
from featherweight.testing import MemoryQueue, check_queue


def sqlite_queue(db, lease: float = 60.0, max_deliveries: int = 3, nack_delay: float = 0.05) -> SqliteQueue:
    """A `SqliteQueue` whose settings (`FTW_QUEUE_LEASE`, `FTW_QUEUE_MAX_DELIVERIES`, `FTW_QUEUE_NACK_DELAY`) are these while it is
    built."""
    with settings(queue_lease=lease, queue_max_deliveries=max_deliveries, queue_nack_delay=nack_delay):
        return SqliteQueue(db)


def memory_queue(lease: float) -> MemoryQueue:
    return MemoryQueue(lease, nack_delay=0.05)


def message(n: int) -> JobMessage:
    return JobMessage(job_id=f"job-{n}", job_name="shout", input={"n": n})


async def test_the_sqlite_queue_follows_the_contract(db):
    async def fresh(lease: float) -> SqliteQueue:
        await db.conn.execute("DELETE FROM job_queue")
        await db.conn.commit()
        return sqlite_queue(db, lease=lease)

    await check_queue(fresh)


async def test_the_memory_queue_follows_the_contract():
    await check_queue(memory_queue)


async def test_the_contract_waits_for_a_nacked_message_for_longer_than_its_short_leases():
    await check_queue(lambda lease: MemoryQueue(lease, nack_delay=1.0))


async def test_the_contract_catches_a_queue_whose_nack_removes_the_message():
    class Drops(MemoryQueue):
        dropped = False

        async def nack(self, delivery):
            self.dropped = True
            await self.ack(delivery)

        async def receive(self, timeout):  # not to wait out the 30 seconds that the kit gives a nacked message
            return await super().receive(0.1 if self.dropped else timeout)

    with pytest.raises(AssertionError, match="nacked message must be delivered again"):
        await check_queue(Drops)


async def test_the_contract_catches_a_queue_that_breaks_it():
    class Greedy(MemoryQueue):
        async def receive(self, timeout):  # hands the same message to everyone
            delivery = await super().receive(timeout)
            if delivery is not None:
                seq, _ = delivery.token.split(":")
                self._ready.insert(0, (int(seq), delivery.delivery_count - 1, delivery.message))
            return delivery

    with pytest.raises(AssertionError, match="invisible to other receivers"):
        await check_queue(lambda lease: Greedy(lease, nack_delay=0.05))


def _changed(value, change):
    """`value` with `change` made to every part of it."""
    if isinstance(value, dict):
        return {key: _changed(item, change) for key, item in value.items()}
    if isinstance(value, list):
        return change([_changed(item, change) for item in value])
    return change(value)


def _like_javascript(value):  # a whole number is a whole number: `2.0` comes back as `2`, which `==` takes for it
    return int(value) if isinstance(value, float) and value.is_integer() and abs(value) < 100 else value


def _as_doubles(value):  # an integer too large for a double loses digits
    return float(value) if type(value) is int and abs(value) > 2**53 else value


def _as_a_set(value):  # a list comes back without its order
    return sorted(value, key=repr) if isinstance(value, list) else value


def _normalised(value):  # unicode text is rewritten
    return unicodedata.normalize("NFC", value) if isinstance(value, str) else value


@pytest.mark.parametrize("change", [_like_javascript, _as_doubles, _as_a_set, _normalised])
async def test_the_contract_catches_a_queue_that_changes_the_input_in_a_way_that_changes_its_hash(change):
    class Rewrites(MemoryQueue):
        async def enqueue(self, message):
            # the first checks of the kit use their own inputs, which `==` guards
            if message.job_id == "job-h":
                message = message.model_copy(update={"input": _changed(message.input, change)})
            await super().enqueue(message)

    with pytest.raises(AssertionError, match="input hash"):
        await check_queue(lambda lease: Rewrites(lease, nack_delay=0.05))


async def test_a_queue_that_carries_the_message_as_pydantic_json_passes():
    """As the sketch of the book does (`message.model_dump_json()`)."""

    class AsText(MemoryQueue):
        async def enqueue(self, message):
            await super().enqueue(JobMessage.model_validate_json(message.model_dump_json()))

    await check_queue(lambda lease: AsText(lease, nack_delay=0.05))


def test_a_queue_that_misses_a_method_cannot_be_built():
    class Half(JobQueue):
        async def enqueue(self, message): ...

    with pytest.raises(TypeError, match="abstract"):
        Half()  # ty: ignore[abstract-class-instantiation]


def test_messages_and_deliveries_are_frozen_models():
    msg = message(1)
    with pytest.raises(ValidationError):
        msg.job_id = "other"
    assert Delivery(message=msg, token="1").token == "1"
    assert Delivery(message=msg, token="1").delivery_count == 1
    with pytest.raises(ValidationError):
        JobMessage(job_id="j", job_name="n", input="not a dict")


# what is particular to sqlite


async def test_the_messages_survive_a_reopen_of_the_file(tmp_path):
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        queue = SqliteQueue(db)
        await queue.enqueue(message(1))
        await queue.enqueue(message(2))
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        queue = SqliteQueue(db)
        first = await queue.receive(0.5)
        assert first is not None and first.message == message(1)
        await queue.ack(first)
        second = await queue.receive(0.5)
        assert second is not None and second.message == message(2)


async def test_a_message_whose_receiver_went_away_is_delivered_again_after_its_lease(tmp_path):
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        await SqliteQueue(db).enqueue(message(1))
        claimed = await sqlite_queue(db, lease=0.3).receive(0.5)
        assert claimed is not None and claimed.delivery_count == 1
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        queue = sqlite_queue(db, lease=0.3)
        assert await queue.receive(0.05) is None  # nobody else is given it while the lease lasts
        again = await queue.receive(2.0)  # its receiver is gone: the lease ends, and it comes back
        assert again is not None and again.message == message(1) and again.delivery_count == 2
        await queue.ack(claimed)  # the first delivery is stale now, and cannot remove the new claim
        await queue.nack(claimed)
        await queue.extend(claimed)
        rows = [tuple(r) for r in await db.conn.execute_fetchall("SELECT state, delivery_count FROM job_queue")]
        assert rows == [("claimed", 2)]
        await queue.ack(again)
        assert await db.conn.execute_fetchall("SELECT 1 FROM job_queue") == []


async def test_extend_renews_the_lease_in_the_table(db):
    queue = sqlite_queue(db, lease=5)
    await queue.enqueue(message(1))
    delivery = await queue.receive(0.5)
    assert delivery is not None
    before = [tuple(r) for r in await db.conn.execute_fetchall("SELECT lease_expires_at FROM job_queue")][0][0]
    await asyncio.sleep(0.05)
    await queue.extend(delivery)
    after = [tuple(r) for r in await db.conn.execute_fetchall("SELECT lease_expires_at FROM job_queue")][0][0]
    assert after > before


async def test_a_message_delivered_max_deliveries_times_is_marked_dead_and_not_delivered(db, caplog):
    queue = sqlite_queue(db, lease=0.1, max_deliveries=3)
    await queue.enqueue(message(1))
    counts = []
    for _ in range(3):  # the receiver of job-1 goes quiet every time
        delivery = await queue.receive(2.0)
        assert delivery is not None and delivery.message.job_id == "job-1"
        counts.append(delivery.delivery_count)
    assert counts == [1, 2, 3]
    await queue.enqueue(message(2))
    with caplog.at_level("WARNING"):
        other = await queue.receive(2.0)  # job-1's third lease ends: dead; job-2 is the next one
    assert other is not None and other.message.job_id == "job-2"
    await queue.ack(other)
    assert await queue.receive(0.3) is None
    rows = await db.conn.execute_fetchall("SELECT job_id, state, delivery_count FROM job_queue")
    assert [tuple(r) for r in rows] == [("job-1", "dead", 3)]  # kept for inspection
    assert "queue_message_dead job_id=job-1" in caplog.text


def paused_queue(kind: str, db) -> JobQueue:
    return MemoryQueue(nack_delay=0.4) if kind == "memory" else sqlite_queue(db, nack_delay=0.4)


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
async def test_a_nacked_message_comes_back_after_the_pause_and_not_before(db, kind):
    queue = paused_queue(kind, db)
    await queue.enqueue(message(1))
    first = await queue.receive(0.5)
    assert first is not None
    await queue.nack(first)
    await queue.extend(first)  # given back: a late extend, ack or nack of this delivery changes nothing
    await queue.ack(first)
    await queue.nack(first)
    assert await queue.receive(0.1) is None  # not at once
    await queue.enqueue(message(2))
    other = await queue.receive(0.1)
    assert other is not None and other.message == message(2)  # the pause holds nothing else back
    await queue.ack(other)
    again = await queue.receive(2.0)
    assert again is not None and again.message == message(1) and again.delivery_count == 2


async def test_the_pause_of_a_nack_is_30_seconds_unless_set_and_is_never_nothing(db):
    assert SqliteQueue(db).nack_delay == 30 and MemoryQueue().nack_delay == 30
    assert sqlite_queue(db, nack_delay=7).nack_delay == 7
    with pytest.raises(ValueError, match="FTW_QUEUE_NACK_DELAY"):
        sqlite_queue(db, nack_delay=0)
    with pytest.raises(ValueError, match="nack_delay"):
        MemoryQueue(nack_delay=0)


async def rows(db) -> list[tuple]:
    return [tuple(r) for r in await db.conn.execute_fetchall("SELECT state, delivery_count FROM job_queue")]


async def test_a_nack_of_the_last_allowed_delivery_marks_the_message_dead_and_fails_its_job(db, caplog):
    queue = sqlite_queue(db, max_deliveries=3)
    job_id = await db.create_job("p")
    await queue.enqueue(JobMessage(job_id=job_id, job_name="p", input={}))
    for count in (1, 2):  # every delivery counts, a nacked one too
        delivery = await queue.receive(2.0)
        assert delivery is not None and delivery.delivery_count == count
        await queue.nack(delivery)
        assert (await db.get_job(job_id)).status is Status.INIT
    last = await queue.receive(2.0)
    assert last is not None and last.delivery_count == 3
    with caplog.at_level("WARNING"):
        await queue.nack(last)

    row = await db.get_job(job_id)  # at once, with no further receive
    assert row.status is Status.FAILED and row.error_type == DEAD_LETTERED
    assert await rows(db) == [("dead", 3)]
    assert f"queue_message_dead job_id={job_id}" in caplog.text
    assert await queue.receive(0.2) is None


async def dead_while_running(db, queue: SqliteQueue, lease: float) -> str:
    """A job that is `RUNNING` with a live lease, whose message was nacked on its only delivery."""
    job_id = await db.create_job("p")
    await queue.enqueue(JobMessage(job_id=job_id, job_name="p", input={}))
    delivery = await queue.receive(1.0)
    assert delivery is not None
    assert await db.start_job(job_id, worker_id="w1", lease=lease) is True
    await queue.nack(delivery)
    assert (await db.get_job(job_id)).status is Status.RUNNING, "its lease is live: it counts as running"
    assert await rows(db) == [("dead", 1)]
    return job_id


async def test_a_job_whose_lease_is_live_when_the_queue_gives_up_is_failed_after_the_lease(db):
    job_id = await dead_while_running(db, sqlite_queue(db, max_deliveries=1), lease=0.4)
    other = sqlite_queue(db, max_deliveries=1)  # the table keeps the time: a restarted queue goes on with it
    assert await other.receive(0.05) is None
    assert (await db.get_job(job_id)).status is Status.RUNNING
    await asyncio.sleep(0.5)
    assert await other.receive(0.05) is None
    row = await db.get_job(job_id)
    assert row.status is Status.FAILED and row.error_type == DEAD_LETTERED


async def test_a_job_that_ends_after_the_queue_gave_up_on_its_message_stays_as_it_ended(db):
    queue = sqlite_queue(db, max_deliveries=1)
    job_id = await dead_while_running(db, queue, lease=0.2)
    await db.set_job_status(job_id, Status.SUCCESS)
    await asyncio.sleep(0.3)
    assert await queue.receive(0.05) is None
    assert (await db.get_job(job_id)).status is Status.SUCCESS
    left = await db.conn.execute_fetchall("SELECT lease_expires_at FROM job_queue")
    assert [tuple(r) for r in left] == [(None,)], "there is nothing left to try"


async def test_a_job_that_could_not_be_failed_is_tried_again_at_the_next_receive(db, monkeypatch, caplog):
    queue = sqlite_queue(db, max_deliveries=1)
    job_id = await db.create_job("p")
    await queue.enqueue(JobMessage(job_id=job_id, job_name="p", input={}))
    delivery = await queue.receive(1.0)
    assert delivery is not None
    fail = db.fail_queued_job

    async def down_once(*args):
        monkeypatch.setattr(db, "fail_queued_job", fail)
        raise OSError("the database is away")

    monkeypatch.setattr(db, "fail_queued_job", down_once)
    await queue.nack(delivery)  # does not raise: the message is dead and the job is still to be ended
    assert "queue_dead_job_not_failed" in caplog.text
    assert (await db.get_job(job_id)).status is Status.INIT
    assert await queue.receive(0.05) is None
    assert (await db.get_job(job_id)).status is Status.FAILED


async def duplicate_given_up_on(db, queue: SqliteQueue) -> tuple[str, Delivery]:
    """A job with two messages: one that runs it, and a duplicate that the queue gave up on while it ran. The job was then put
    back to `INIT`, and its lease, which the dead row waited for, is over. Returns the job and the delivery that ran it."""
    job_id = await db.create_job("p")
    for _ in range(2):
        await queue.enqueue(JobMessage(job_id=job_id, job_name="p", input={}))
    running = await queue.receive(1.0)
    assert running is not None
    assert await db.start_job(job_id, worker_id="w1", lease=0.2) is True
    for _ in range(2):  # the duplicate comes back until the queue gives up on it
        duplicate = await queue.receive(1.0)
        assert duplicate is not None and duplicate.token != running.token
        await queue.nack(duplicate)
    await db.set_job_status(job_id, Status.INIT, owner=JobOwner(worker_id="w1", executions=1))
    await asyncio.sleep(0.3)
    return job_id, running


async def test_a_job_with_another_message_on_the_queue_is_not_failed_for_a_dead_one(db):
    queue = sqlite_queue(db, max_deliveries=2, nack_delay=0.01)
    job_id, running = await duplicate_given_up_on(db, queue)
    queue.nack_delay = 0.2
    other = sqlite_queue(db, max_deliveries=2)  # another process on the same table

    claimed = await queue.receive(0.0)  # none: the first message is claimed, and the duplicate is dead
    assert claimed is None and (await db.get_job(job_id)).status is Status.INIT, "claimed"
    await queue.nack(running)  # the worker gives the job back
    assert await other.receive(0.0) is None
    assert (await db.get_job(job_id)).status is Status.INIT, "paused"
    again = await other.receive(2.0)  # the message that can still run the job is delivered
    assert again is not None and again.message.job_id == job_id
    assert await db.start_job(job_id, worker_id="w2", lease=30) is True


@pytest.mark.parametrize("fate", ["acked", "dead", "job over"])
async def test_a_dead_message_waits_for_the_other_one_and_then_ends_a_job_that_is_not_over(db, fate):
    queue = sqlite_queue(db, max_deliveries=2, nack_delay=0.01)
    job_id, running = await duplicate_given_up_on(db, queue)
    assert await queue.receive(0.05) is None
    assert (await db.get_job(job_id)).status is Status.INIT

    if fate == "dead":
        await queue.nack(running)
        last = await queue.receive(2.0)
        assert last is not None and last.delivery_count == 2
        await queue.nack(last)
    else:
        if fate == "job over":
            await db.set_job_status(job_id, Status.SUCCESS)
        await queue.ack(running)
    assert await queue.receive(0.05) is None

    row = await db.get_job(job_id)
    if fate == "job over":
        assert (row.status, row.error_type) == (Status.SUCCESS, None)
    else:
        assert (row.status, row.error_type) == (Status.FAILED, DEAD_LETTERED)
        assert [e.type for e in await db.list_job_events(job_id)].count("failed") == 1
    left = await db.conn.execute_fetchall("SELECT lease_expires_at FROM job_queue")
    assert {tuple(r) for r in left} == {(None,)}, "there is nothing left to try"


async def test_the_lease_and_the_limit_are_checked(db):
    with pytest.raises(ValueError, match="FTW_QUEUE_LEASE"):
        sqlite_queue(db, lease=0)
    with pytest.raises(ValueError, match="FTW_QUEUE_MAX_DELIVERIES"):
        sqlite_queue(db, max_deliveries=0)
    with pytest.raises(ValueError, match="lease"):
        MemoryQueue(lease=-1)


async def test_the_memory_queue_delivers_again_after_its_lease_with_a_higher_count():
    queue = MemoryQueue(lease=0.1)
    await queue.enqueue(message(1))
    first = await queue.receive(0.5)
    assert first is not None and first.delivery_count == 1
    again = await queue.receive(2.0)
    assert again is not None and again.delivery_count == 2
    await queue.ack(first)  # stale: no effect
    third = await queue.receive(2.0)
    assert third is not None and third.delivery_count == 3


async def test_a_nacked_message_keeps_its_place_across_a_reconnect(tmp_path):
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        queue = SqliteQueue(db)
        for n in (1, 2, 3):
            await queue.enqueue(message(n))
        first = await queue.receive(0.5)
        assert first is not None
        await sqlite_queue(db).nack(first)
    await asyncio.sleep(0.1)  # the pause
    async with SqliteMetadataStore(tmp_path / "q.db") as db:
        queue = SqliteQueue(db)
        ids = []
        while (delivery := await queue.receive(0.05)) is not None:
            ids.append(delivery.message.job_id)
            await queue.ack(delivery)
    assert ids == ["job-1", "job-2", "job-3"]


async def test_the_table_only_accepts_ready_claimed_and_dead(db):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        await db.conn.execute(
            "INSERT INTO job_queue (job_id, job_name, input, state, enqueued_at) VALUES ('j', 'n', '{}', 'bogus', 'now')"
        )


async def test_receive_waits_for_a_message_that_arrives_later(db):
    queue = SqliteQueue(db)

    async def later():
        await asyncio.sleep(0.1)
        await queue.enqueue(message(7))

    task = asyncio.create_task(later())
    delivery = await queue.receive(2.0)
    await task
    assert delivery is not None and delivery.message.job_id == "job-7"
