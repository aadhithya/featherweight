"""The queue that connects a client to a worker, as an abstract class.

featherweight passes what the user gives to a job: the input travels in the message (as JSON, or as a reference inside it).
`SqliteQueue` is our only product implementation, for local development; how jobs travel in a deployment (Redis, SQS, a
database) is the user's decision, and `featherweight.testing.check_queue` checks an implementation against the contract.
See docs/specs/submitted-jobs.md.
"""

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict

from featherweight import config
from featherweight.db import FINAL, cancel_unfinished_attempts, now
from featherweight.fingerprint import text_hash
from featherweight.sqlite import SqliteMetadataStore

logger = logging.getLogger(__name__)

DEAD_LETTERED = "DeadLettered"  # the error type of a job whose message was dead-lettered


class JobMessage(BaseModel):
    """What goes on the queue: which job, which job class, and its input as JSON (or references inside it)."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    job_name: str
    input: dict[str, Any]
    trace_context: dict[
        str, str
    ] = {}  # the submitter's trace context (W3C `traceparent`, ...) if an observer gave one; stored nowhere else
    identity: dict[str, Any] | None = (
        None  # the identity of the run as JSON, if it has one (docs/specs/identity.md); never a secret
    )
    identity_kind: str | None = (
        None  # which model the identity is: the name of its class. Set whenever there is an identity
    )


class Delivery(BaseModel):
    """A message that was received, and the token that identifies the delivery to its queue (opaque: the queue's own)."""

    model_config = ConfigDict(frozen=True)

    message: JobMessage
    token: str
    delivery_count: int = 1  # how many times this message has been delivered, this delivery included


class JobQueue(ABC):
    """Subclass it and write the five methods; one that misses a method cannot be built.

    The contract (`featherweight.testing.check_queue` runs it against any queue):
    - delivery is at-least-once;
    - a message comes back as it was sent: the input exactly (`2.0` not as `2`), because a worker compares its hash;
    - a received message is invisible to other receivers for a **lease**: until it is acknowledged or nacked, or its lease
      ends. If the lease ends first (the receiver died, or stalled), the message becomes available again, and its next
      delivery has a higher `delivery_count`;
    - `extend` renews the lease of a received message. A stale delivery (one whose message was delivered again since) has no
      effect: not on the message, and not on the lease of the new delivery;
    - a message that is not acknowledged comes back, until the queue gives up on it. `nack` says that it was not handled:
      the queue delivers it again after a pause, never at once, and how long is set in the queue. `ack` is the only way a
      receiver removes a message;
    - messages come out in the order they went in, where the implementation can;
    - `receive` returns `None` after the timeout;
    - calls can be concurrent.

    These are what real brokers already have: SQS's visibility timeout (`ChangeMessageVisibility` is `extend`) and
    `ApproximateReceiveCount` (the delivery count), or a Redis stream's pending list (`XAUTOCLAIM`, and its delivery counter).
    How many redeliveries are allowed is the queue's business: a broker has its own policy and dead-letter queue. A queue should
    have a limit, and when it gives up on a message, `JobClient.fail(job_id)` ends the job.
    """

    @abstractmethod
    async def enqueue(self, message: JobMessage) -> None:
        """Put a message on the queue."""

    @abstractmethod
    async def receive(self, timeout: float) -> Delivery | None:
        """The next message, claimed for this receiver, or None when there is none within `timeout` seconds."""

    @abstractmethod
    async def ack(self, delivery: Delivery) -> None:
        """The message was handled: remove it."""

    @abstractmethod
    async def nack(self, delivery: Delivery) -> None:
        """The message was not handled: deliver it again, later (after a pause that is set in the queue)."""

    @abstractmethod
    async def extend(self, delivery: Delivery) -> None:
        """Renew the lease of a received message, so that it is not delivered again while its receiver is alive."""


class SqliteQueue(JobQueue):
    """A `job_queue` table in the run log's sqlite file, for local development. A message is claimed atomically for
    `FTW_QUEUE_LEASE` seconds (60 by default); if its receiver does not `ack`, `nack` or `extend` it in time, it is delivered again, with a higher
    `delivery_count`. `ack` deletes the row; `nack` gives the message back, to be delivered again in its place after `FTW_QUEUE_NACK_DELAY`
    seconds (30 by default). Every delivery counts: one that has been delivered `FTW_QUEUE_MAX_DELIVERIES` times (3 by default) and is
    `nack`ed, or whose lease ends again, is marked `dead`: it stays in the table, and is not delivered. Its job is failed (`DeadLettered`);
    one whose lease is still alive is failed once that lease ends, at a later `receive`. A job with another message that is not `dead` is not
    failed while that message is there.
    A delivery's token names its claim, so that a stale delivery cannot touch the message after it was delivered again. The
    input stays in the table until the message is acknowledged, on the same terms as the sqlite result store: sqlite is for
    local development."""

    POLL_START = 0.01
    POLL_MAX = 0.25

    def __init__(self, metadata_store: SqliteMetadataStore):
        self.metadata_store = metadata_store
        self.lease = float(config.QUEUE_LEASE.read() or 0)  # FTW_QUEUE_LEASE
        self.max_deliveries = int(config.QUEUE_MAX_DELIVERIES.read() or 0)  # FTW_QUEUE_MAX_DELIVERIES
        self.nack_delay = float(config.QUEUE_NACK_DELAY.read() or 0)  # FTW_QUEUE_NACK_DELAY

    async def enqueue(self, message: JobMessage) -> None:
        async with self.metadata_store.transaction() as conn:
            await conn.execute(
                "INSERT INTO job_queue (job_id, job_name, input, trace_context, identity, identity_kind, state, enqueued_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'ready', ?)",
                (
                    message.job_id,
                    message.job_name,
                    json.dumps(message.input),
                    json.dumps(message.trace_context),
                    json.dumps(message.identity) if message.identity is not None else None,
                    message.identity_kind,
                    _stamp(now()),
                ),
            )

    async def _claim(self) -> Delivery | None:
        # `lease_expires_at` is what a row waits for: a claimed one for the end of its lease, a ready one that was `nack`ed for the
        # end of its pause, and a dead one for the next try to end its job (NULL: nothing to wait for).
        async with self.metadata_store.transaction() as conn:
            moment = now()
            # A message whose lease ended after its last allowed delivery is dead: it is not delivered, and stays for inspection.
            async with conn.execute(
                """UPDATE job_queue SET state = 'dead', lease_expires_at = ?
                   WHERE state = 'claimed' AND lease_expires_at <= ? AND delivery_count >= ?
                   RETURNING job_id""",
                (_stamp(moment), _stamp(moment), self.max_deliveries),
            ) as cur:
                for dead in await cur.fetchall():
                    self._log_dead(dead["job_id"])
            async with conn.execute(
                """UPDATE job_queue SET state = 'claimed', claimed_at = ?, lease_expires_at = ?, delivery_count = delivery_count + 1
                   WHERE seq = (SELECT seq FROM job_queue
                                WHERE (state = 'ready' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                                   OR (state = 'claimed' AND lease_expires_at <= ?)
                                ORDER BY seq LIMIT 1)
                   RETURNING seq, job_id, job_name, input, trace_context, identity, identity_kind, delivery_count""",
                (_stamp(moment), _stamp(moment + timedelta(seconds=self.lease)), _stamp(moment), _stamp(moment)),
            ) as cur:
                row = await cur.fetchone()
        await self._fail_dead_jobs()  # once the table is free (the database lock is not reentrant)
        if row is None:
            return None
        message = JobMessage(
            job_id=row["job_id"],
            job_name=row["job_name"],
            input=json.loads(row["input"]),
            trace_context=json.loads(row["trace_context"]),
            identity=json.loads(row["identity"]) if row["identity"] is not None else None,
            identity_kind=row["identity_kind"],
        )
        return Delivery(
            message=message, token=f"{row['seq']}:{row['delivery_count']}", delivery_count=row["delivery_count"]
        )

    def _log_dead(self, job_id: str) -> None:
        logger.warning("queue_message_dead job_id=%s max_deliveries=%d", job_id, self.max_deliveries)

    async def _fail_dead_jobs(self) -> None:
        """End the job of every dead message that is due: it will never run. A job whose lease is still alive counts as running,
        so it is tried again when that lease ends. A dead message whose job has another message that is not dead waits, still due, until that one is
        acknowledged or dead: it may yet run the job. Only a send adds a message, and one made just as the job is failed is dropped
        like one made just after. The table keeps the time, so another process, or a restart, goes on with it.
        An error is logged, and the next call tries again."""
        async with self.metadata_store.transaction() as conn:
            async with conn.execute(
                """SELECT seq, job_id FROM job_queue AS dead WHERE state = 'dead' AND lease_expires_at <= ?
                   AND NOT EXISTS (SELECT 1 FROM job_queue AS other WHERE other.job_id = dead.job_id AND other.state != 'dead')""",
                (_stamp(now()),),
            ) as cur:
                due = await cur.fetchall()
        for row in due:
            try:
                again: str | None = None  # the job is over or unknown: nothing more to do
                if await self.metadata_store.fail_queued_job(row["job_id"], DEAD_LETTERED, text_hash(DEAD_LETTERED)):
                    await cancel_unfinished_attempts(self.metadata_store, row["job_id"])
                else:
                    job = await self.metadata_store.get_job(row["job_id"])
                    if job is not None and job.status not in FINAL:
                        ends = job.lease_expires_at  # None: it was put back a moment ago, so the next call ends it
                        again = _stamp(ends.astimezone(UTC) if ends is not None else now())
                async with self.metadata_store.transaction() as conn:
                    await conn.execute(
                        "UPDATE job_queue SET lease_expires_at = ? WHERE seq = ? AND state = 'dead'",
                        (again, row["seq"]),
                    )
            except Exception:
                logger.exception("queue_dead_job_not_failed job_id=%s", row["job_id"])

    async def receive(self, timeout: float) -> Delivery | None:
        deadline = time.monotonic() + timeout
        delay = self.POLL_START
        while True:
            delivery = await self._claim()
            if delivery is not None:
                return delivery
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, self.POLL_MAX)

    @staticmethod
    def _claim_of(delivery: Delivery) -> tuple[int, int]:
        seq, count = delivery.token.split(":")
        return int(seq), int(count)

    async def ack(self, delivery: Delivery) -> None:
        seq, count = self._claim_of(delivery)
        async with self.metadata_store.transaction() as conn:
            await conn.execute(
                "DELETE FROM job_queue WHERE seq = ? AND state = 'claimed' AND delivery_count = ?", (seq, count)
            )

    async def nack(self, delivery: Delivery) -> None:
        seq, count = self._claim_of(delivery)
        last = count >= self.max_deliveries  # every delivery counts, so there is no other one to wait for
        async with self.metadata_store.transaction() as conn:
            moment = now()
            due = moment if last else moment + timedelta(seconds=self.nack_delay)
            # a `ready` row keeps its sequence number, and so its place in the order
            async with conn.execute(
                "UPDATE job_queue SET state = ?, lease_expires_at = ? "
                "WHERE seq = ? AND state = 'claimed' AND delivery_count = ? RETURNING job_id",
                ("dead" if last else "ready", _stamp(due), seq, count),
            ) as cur:
                row = await cur.fetchone()
        if last and row is not None:  # None: a stale delivery, which changes nothing
            self._log_dead(row["job_id"])
            await self._fail_dead_jobs()

    async def extend(self, delivery: Delivery) -> None:
        seq, count = self._claim_of(delivery)
        async with self.metadata_store.transaction() as conn:
            await conn.execute(
                "UPDATE job_queue SET lease_expires_at = ? WHERE seq = ? AND state = 'claimed' AND delivery_count = ?",
                (_stamp(now() + timedelta(seconds=self.lease)), seq, count),
            )


def _stamp(moment: datetime) -> str:
    """A moment as the text that the table keeps: UTC, always with microseconds, so that the text sorts like the time."""
    return moment.isoformat(timespec="microseconds")
