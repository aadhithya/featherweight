<!-- nav:top -->
[Book](../README.md) › [Part 6: Bring your own storage](../README.md#part-6-bring-your-own-storage) › A job queue  [![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)
<!-- /nav:top -->

# A job queue

Write a job queue over the queue you run.

A submitted job travels through a `JobQueue`. The queues are `SqliteQueue` (ours, for one machine), `MemoryQueue` (for tests) and yours, over SQS, a Redis
stream or a table. The interface is five methods: `enqueue`, `receive`, `ack`, `nack` and `extend`.

The one rule that matters is the **lease**: a received message is yours for a while. If you do not `ack`, `nack` or `extend` it in time, it comes back
with a higher `delivery_count`. That is how a message from a dead worker is delivered again. `nack` says that a message was not handled: it comes back
too, after a pause and never at once. Only `ack` removes a message. How long the pause is, how many deliveries a message gets and where it goes after
that are your queue's settings; when your queue gives up on a message, `client.fail(job_id)` ends its job. Real brokers already have it:

| | SQS | Redis stream |
|---|---|---|
| `enqueue` | `send_message` | `XADD` |
| `receive` | `receive_message`, with the lease as the visibility timeout | `XREADGROUP` for new messages, `XAUTOCLAIM` for ones idle too long |
| `ack` | `delete_message` | `XACK` |
| `nack` | `change_message_visibility`, with a timeout above 0 | nothing: it is claimed again once idle |
| `extend` | `change_message_visibility` | `XCLAIM` your own entry, which resets its idle time |
| `delivery_count` | `ApproximateReceiveCount` | the delivery counter of `XPENDING` |

This is **a sketch**. It is not run or tested here, because there is no SQS or Redis in this book or in its tests:

<!-- code: code/6-3/sketch.py -->
```python
"""Chapter 6-3: a sketch of a job queue over SQS. It is not run or tested here: there is no SQS in this book's container.

Queues: SqliteQueue (ours, for one machine), MemoryQueue (for tests), or yours: SQS, a Redis stream, a table.
"""

from featherweight import Delivery, JobMessage, JobQueue


class SqsQueue(JobQueue):
    def __init__(self, client, url: str, lease: int = 60):
        self.client, self.url, self.lease = client, url, lease  # a boto3 SQS client, and the queue's URL

    async def enqueue(self, message: JobMessage) -> None:
        raise NotImplementedError  # send_message(MessageBody=message.model_dump_json())

    async def receive(self, timeout: float) -> Delivery | None:
        raise NotImplementedError  # receive_message(WaitTimeSeconds=..., VisibilityTimeout=self.lease): the lease is the visibility timeout
        # Delivery(message=..., token=<the receipt handle>, delivery_count=<ApproximateReceiveCount>)

    async def ack(self, delivery: Delivery) -> None:
        raise NotImplementedError  # delete_message(ReceiptHandle=delivery.token)

    async def nack(self, delivery: Delivery) -> None:
        raise NotImplementedError  # change_message_visibility(..., <a pause above 0>); a redrive policy dead-letters what keeps coming back

    async def extend(self, delivery: Delivery) -> None:
        raise NotImplementedError  # change_message_visibility(..., self.lease)
```

Check yours with the kit. It gives your factory a short lease, to see a message come back. For a `nack`ed message it waits up to the lease it asked
for (30 seconds), so give the queue under test a pause no longer than that. It also checks that the input comes back exactly as it was sent (`2.0` not as `2`):
a worker compares its hash for a job made by `trigger`, and drops a message that differs.

```python
await testing.check_queue(lambda lease: SqsQueue(client, url, lease=int(lease)))
```

> **Why** the lease is in the interface: a queue that loses a message when a worker dies would strand its job. See [the queue](../../specs/submitted-jobs.md#the-queue) and
> [your own queue](../../submitted-jobs.md#your-own-queue).

**Also possible**

- [A queue that signs its messages](../../recipes/a-queue-that-signs-its-messages.md), as a recipe.

<!-- nav:bottom -->
---

[← A result store](02-a-result-store.md) · [Part 6: Bring your own storage](../README.md#part-6-bring-your-own-storage) · [A metadata store →](04-a-database.md)
<!-- /nav:bottom -->
