"""The worker: the process that runs submitted jobs.

It receives messages from a queue, runs the job each one names, writes the output through the user's result store, and records
the outcome in the run log. It holds no state of its own beyond the tasks it is running: everything else is the database, the
queue and the user's store. The message of a job that is running, here or elsewhere, is not acknowledged: it comes back, and takes
the job over if the job's lease has expired by then. A failed job is never retried here (the user resumes it). An error that the worker
did not expect, one of the run log while a job runs included, is not an outcome of the job: the job goes back to `INIT` and its message
is nacked. The write of a job's final status is retried before that. A call of the queue that fails is logged, and the worker goes
on. A job made for a trigger can have more than one message: only one whose input is the job's is run, and any other changes nothing.
See docs/specs/submitted-jobs.md.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from featherweight import config
from featherweight.db import (
    FINAL,
    JobLost,
    JobOwner,
    JobRow,
    MetadataStore,
    cancel_unfinished_attempts,
    new_id,
)
from featherweight.fingerprint import error_fields, json_input_hash
from featherweight.identity import IdentitySpec
from featherweight.jobs import JOB_NAME, Job, as_job, execute_job, write_final_status
from featherweight.models import AgentBase, Status
from featherweight.queue import Delivery, JobQueue
from featherweight.results import ResultStore, SqliteResultStore
from featherweight.runner import AgentRunner
from featherweight.sqlite import SqliteMetadataStore

logger = logging.getLogger(__name__)


class UnknownJob(Exception):
    """A message named a job that this worker was not given."""


class InvalidJobInput(Exception):
    """The input of a message does not fit the input model of its job."""


class JobLookupError(Exception):
    """`jobs_lookup` raised, returned something that is not a job, returned a job with another name than the one asked for, or returned a
    job whose hash is not the one recorded when the job was submitted (it changed while the job waited). The job is not run."""


class InvalidJobIdentity(Exception):
    """The identity of a message is missing and the worker's `identity_type` requires one, or does not fit that type, or the worker
    declares no type. The job is not run."""


# `async def jobs_lookup(name, job_hash, identity) -> Job class | agent class | None`: see `JobWorker`.
JobsLookup = Callable[[str, "str | None", Any], Awaitable["type[Job] | type[AgentBase] | None"]]


class JobWorker:
    """`JobWorker(metadata_store, queue, runner, jobs, results)`: `jobs` are the `Job` classes (or plain agent classes) it can run, by name.

    `results` is where the output of a job is written (a `ResultStore`; the default is a sqlite store in the run log's file
    for a `SqliteMetadataStore`, and none for another database; `None` keeps nothing). `concurrency` is how many jobs run at once
    (`FTW_WORKER_CONCURRENCY`, else 10).

    The job's lease is how long, in seconds, the worker's claim on a job lasts without being renewed (`FTW_JOB_LEASE`, 60 by default).
    While it runs jobs, the worker renews the lease of each, and `extend`s the queue's lease of its message, every `FTW_HEARTBEAT`
    seconds (a third of the lease by default). A worker that lost a job (another one took it over) stops it and writes nothing more
    to it. How long it waits for a message and how often it asks about cancellations are `FTW_WORKER_RECEIVE_TIMEOUT` and
    `FTW_WORKER_CANCEL_POLL` (docs/specs/configuration.md): the settings that are not `concurrency` have no argument.
    `worker_id` names the worker in `jobs.worker_id` (a new id by default).

    For a job made for a trigger, the worker runs a message only if the hash of its input is the job's `input_hash`: it acknowledges any
    other and changes nothing. The step that takes or fails the job for a message checks that again and sets `queued_at`
    (docs/specs/submitted-jobs.md#a-second-message).

    `identity_type` is the type of the identity of a run (docs/specs/identity.md): the worker rebuilds the identity of a message with it and
    gives it to the run. A type that does not allow `None` makes a message without an identity fail its job (`InvalidJobIdentity`), and so
    does an identity that does not fit the type, or one when no type is declared. The job is not run, and not retried.

    `jobs_lookup` is a fallback for jobs that are not declared in code (an agent that a platform's user defined, kept in the platform's own
    storage): `async def jobs_lookup(name, job_hash, identity)` returns the job class (or a plain agent class) for the name, or `None`.
    `jobs` are tried first; the lookup is called only for a name `jobs` does not have, with the `job_hash` recorded when the job was
    submitted (None for a job that has none) and the rebuilt identity (None if there is none). The worker checks that what it returns has the
    name that was asked for and the recorded hash, and caches nothing. `None` is `UnknownJob`; a lookup that raises, a result that is
    not a job, another name and another hash fail the job with `JobLookupError`. `jobs` may be empty. See docs/specs/submitted-jobs.md.

        worker = JobWorker(metadata_store, queue, runner, jobs=[Summarise])
        await worker.run()           # until `await worker.stop()` is called, from another task
    """

    def __init__(
        self,
        metadata_store: MetadataStore,
        queue: JobQueue,
        runner: AgentRunner,
        jobs: Sequence[type[Job] | type[AgentBase]],
        results: ResultStore | None | Literal["default"] = "default",
        *,
        concurrency: int | None = None,
        worker_id: str | None = None,
        identity_type: Any = None,
        jobs_lookup: JobsLookup | None = None,
    ):
        self.metadata_store = metadata_store
        self.queue = queue
        self.runner = runner
        self.results: ResultStore | None = (
            results
            if not isinstance(results, str)
            else (SqliteResultStore(metadata_store) if isinstance(metadata_store, SqliteMetadataStore) else None)
        )
        self.concurrency = int(config.WORKER_CONCURRENCY.read(concurrency) or 0)
        self.receive_timeout = float(config.WORKER_RECEIVE_TIMEOUT.read() or 0)
        self.cancel_poll = float(config.WORKER_CANCEL_POLL.read() or 0)
        self.lease = float(config.JOB_LEASE.read() or 0)
        heartbeat = config.HEARTBEAT.read()
        self.heartbeat = float(heartbeat) if heartbeat is not None else self.lease / 3
        self.jobs_lookup_timeout = float(config.JOBS_LOOKUP_TIMEOUT.read() or 0)
        self.worker_id = worker_id or f"worker-{new_id()}"
        self._identity = IdentitySpec(identity_type)  # what a message's identity is rebuilt as (docs/specs/identity.md)
        self._jobs_lookup = jobs_lookup
        self._jobs: dict[str, type[Job]] = {}
        for job in jobs:
            declared = as_job(job)
            if declared.name in self._jobs and self._jobs[declared.name] is not declared:
                raise ValueError(f"Two jobs are called {declared.name!r}: a worker runs a job by its name")
            self._jobs[declared.name] = declared
        self._tasks: dict[str, asyncio.Task[None]] = {}  # the jobs running now, by job id
        self._deliveries: dict[str, Delivery] = {}
        self._owners: dict[str, JobOwner] = {}  # who owns each job running here: this worker, and the execution
        self._lost: set[str] = set()  # the jobs that were found taken from this worker
        self._requeue: set[str] = set()  # the jobs that are cancelled by a shutdown, to go back to the queue
        self._cancelled: set[str] = set()  # the jobs whose task is not to be cancelled (again): it writes its end
        self._taking = False  # whether the message that is being handled got as far as taking its job
        self._stop_asked = asyncio.Event()  # cuts the wait after a failed `receive` short
        self._wake = asyncio.Event()  # a job ended, or the worker was asked to stop
        self._stopping = False
        self._grace = 30.0
        self._running = False
        self._stopped = asyncio.Event()
        logger.info(
            "worker_configured worker_id=%s concurrency=%d receive_timeout=%s cancel_poll=%s lease=%s heartbeat=%s "
            "jobs_lookup_timeout=%s",
            self.worker_id,
            self.concurrency,
            self.receive_timeout,
            self.cancel_poll,
            self.lease,
            self.heartbeat,
            self.jobs_lookup_timeout,
        )
        if not runner.identity.accepts(
            self._identity
        ):  # every job that runs an agent would fail at its first `ctx.run`
            raise TypeError(
                f"this worker rebuilds identities as {self._identity.describe()}, which its runner ({runner.identity.describe()}) does "
                "not accept: declare on the runner every type the worker declares (and None, if the worker allows no identity)"
            )

    # running

    async def run(self) -> None:
        """Receive and run jobs until `stop()` is called. If the task that runs this is cancelled, the running jobs are
        cancelled and returned to the queue, and the cancellation is raised."""
        if self._running:
            raise RuntimeError("This worker is already running")
        self._running, self._stopping = True, False
        self._stopped.clear()
        self._stop_asked.clear()
        poller = asyncio.create_task(self._poll_cancels())
        heart = asyncio.create_task(self._heartbeat())
        try:
            await self._loop()
            await self._shutdown(self._grace)
        except asyncio.CancelledError:
            await self._shutdown(0)
            raise
        finally:
            poller.cancel()
            heart.cancel()
            self._running = False
            self._stopped.set()

    async def stop(self, grace: float = 30.0) -> None:
        """Take no new messages, wait up to `grace` seconds for the running jobs, then cancel the ones still running and
        give their messages back (`nack`): those jobs go back to `INIT`, and run again after the queue's pause."""
        if not self._running:
            return
        self._grace = grace
        self._stopping = True
        self._stop_asked.set()
        self._wake.set()
        await self._stopped.wait()

    def cancel(self, job_id: str) -> bool:
        """Cancel a job this worker is running, at once (in this process). False if it is not running here. A client in
        another process sets `cancel_requested` instead, and the worker finds it within `cancel_poll` seconds.

        A job's task is cancelled once: a second cancel would cut off the writes of its end. A job that is writing its final
        status is not cancelled any more."""
        task = self._tasks.get(job_id)
        if task is None:
            return False
        if job_id not in self._cancelled:
            self._cancelled.add(job_id)
            task.cancel()
        return True

    async def _loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            if len(self._tasks) >= self.concurrency:  # full: wait for a job to end
                await self._wake.wait()
                continue
            try:
                delivery = await self.queue.receive(self.receive_timeout)
            except Exception:
                logger.exception("worker_receive_failed")
                with contextlib.suppress(TimeoutError):  # wait, then ask again; `stop()` does not wait
                    await asyncio.wait_for(self._stop_asked.wait(), self.receive_timeout)
                continue
            if delivery is None:
                continue
            if self._stopping:  # arrived as it stopped: not ours to run
                await self._nack(delivery)
                break
            await self._handle(delivery)

    async def _handle(self, delivery: Delivery) -> None:
        """`_start`, and what happens after an error that was not expected: the job goes back to `INIT` if this worker took it,
        and the message is nacked. If the job cannot be put back, the message is left alone."""
        job_id = delivery.message.job_id
        self._taking = False
        try:
            await self._start(delivery)
        except Exception:
            logger.exception("worker_message_failed job_id=%s", job_id)
            if self._taking:  # the job may be this worker's, whether the step that takes it returned or raised
                try:
                    row = await self.metadata_store.get_job(job_id)
                except Exception:
                    logger.exception("job_not_put_back job_id=%s: the message is left alone", job_id)
                    return
                if row is not None and row.status is Status.RUNNING and row.worker_id == self.worker_id:
                    await self._give_back(
                        delivery, job_id, JobOwner(worker_id=self.worker_id, executions=row.executions)
                    )
                    return
            await self._nack(delivery)  # not handled: it comes back after the queue's pause

    # a call of the queue that fails does not stop the worker: the message comes back by the queue's lease

    async def _ack(self, delivery: Delivery) -> None:
        try:
            await self.queue.ack(delivery)
        except Exception:
            logger.exception("worker_ack_failed job_id=%s", delivery.message.job_id)

    async def _nack(self, delivery: Delivery) -> None:
        try:
            await self.queue.nack(delivery)
        except Exception:
            logger.exception("worker_nack_failed job_id=%s", delivery.message.job_id)

    async def _give_back(self, delivery: Delivery, job_id: str, owner: JobOwner) -> None:
        """Give up a job that did not finish, the one way (a shutdown and an unexpected error alike): back to `INIT`, close the
        attempts it left unfinished, then `nack`. Only if this worker owns the job. If it cannot be put back, the message is
        left alone: it comes back, and the job is taken over once its lease ends."""
        put_back = True
        try:
            await self.metadata_store.set_job_status(job_id, Status.INIT, owner=owner)
        except JobLost:
            self._log_lost(job_id, owner)
            return
        except Exception:
            logger.exception("job_not_put_back job_id=%s: the message is left alone", job_id)
            put_back = False  # or the write went through and its answer was lost: this execution is over either way
        await cancel_unfinished_attempts(self.metadata_store, job_id, owner.executions)
        if put_back:
            await self._nack(delivery)
            logger.warning("job_requeued job_id=%s", job_id)

    async def _start(self, delivery: Delivery) -> None:
        message = delivery.message
        row = await self.metadata_store.get_job(message.job_id)
        if row is None:
            logger.warning("worker_unknown_job_row job_id=%s: the message is dropped", message.job_id)
            await self._ack(delivery)
            return
        if row.status in FINAL:  # cancelled while it waited, or a redelivery of a job that ended
            logger.info("worker_skipped job_id=%s status=%s", row.job_id, row.status.value)
            await self._ack(delivery)
            return
        # A job made for a trigger can have more than one message (a retry sends again): only the one with the job's input is current.
        # Any other is acknowledged and changes nothing. This comes before anything that can fail the job, and the step that takes or
        # fails it checks again, with `sent_hash`, and sets `queued_at`. None for every other job: nothing is checked.
        sent_hash: str | None = None
        if row.trigger_source is not None:
            sent_hash = json_input_hash(message.input)  # the input as the message carries it, not parsed
            if sent_hash != row.input_hash:
                logger.warning(
                    "worker_outdated job_id=%s: the input of the message is not the job's: the message is dropped",
                    row.job_id,
                )
                await self._ack(delivery)
                return
        # This worker is running it: the message came back while it does. Its heartbeat keeps the job (renewing needs only the
        # ownership). The job is not over, so the message is neither acknowledged nor nacked.
        if row.job_id in self._tasks:
            logger.info("worker_duplicate job_id=%s: this worker is running it", row.job_id)
            return
        # A message for a job that is RUNNING came back after its lease ended. If the job's lease has not expired, that is a duplicate
        # delivery, a slow owner, or a dead one whose job lease ends a moment later: leave the job and the message alone, so that it
        # comes back. If it has expired, its worker was lost: take it over, as a new execution. The database decides, in one step, by
        # its own clock.
        taken: JobOwner | None = None  # set when this worker took the job over
        if row.status is Status.RUNNING:
            self._taking = True
            if not await self.metadata_store.take_over_job(
                row.job_id, self.worker_id, self.lease, input_hash=sent_hash
            ):
                logger.info("worker_duplicate job_id=%s: not taken over: another worker has it", row.job_id)
                await self._ack_if_nothing_left(row.job_id, delivery, sent_hash)
                return
            current = await self.metadata_store.get_job(row.job_id)
            if current is None:  # deleted under us: nothing to run
                await self._ack(delivery)
                return
            taken = JobOwner(worker_id=self.worker_id, executions=current.executions)
            before = taken.executions - 1  # the attempts of the executions before this one were never finished
            await cancel_unfinished_attempts(self.metadata_store, row.job_id, before)
            if current.cancel_requested:  # the lost worker never got to it: do not run it
                try:
                    await self.metadata_store.set_job_status(row.job_id, Status.CANCELLED, owner=taken)
                except JobLost:
                    await self._ack_if_nothing_left(row.job_id, delivery, sent_hash)
                    return
                logger.warning("job_cancelled job_id=%s: it was asked for before the takeover", row.job_id)
                await self._ack(delivery)
                return
        try:
            identity = self._identity.load(message.identity, message.identity_kind)
        except (
            ValidationError
        ) as exc:  # the text names the fields and the rules, never the values: they are the identity
            fields = ", ".join(
                f"{'.'.join(str(part) for part in e['loc']) or 'identity'}: {e['type']}"
                for e in exc.errors(include_input=False, include_url=False)
            )
            error = InvalidJobIdentity(f"the identity of the message does not fit the declared type ({fields})")
            await self._fail(row.job_id, error, delivery, sent_hash, taken)
            return
        except ValueError as exc:
            await self._fail(row.job_id, InvalidJobIdentity(str(exc)), delivery, sent_hash, taken)
            return
        if not JOB_NAME.fullmatch(
            message.job_name
        ):  # not from `submit`: the lookup is application code, and gets no string that is not a name
            error = UnknownJob(
                "The name of the job is not a job name: a letter, then letters, digits, '_', '.' and '-'"
            )
            await self._fail(row.job_id, error, delivery, sent_hash, taken)
            return
        job = self._jobs.get(message.job_name)
        if job is None and self._jobs_lookup is not None:  # a name `jobs` does not have: ask the application
            try:
                job = await self._lookup(message.job_name, row.job_hash, identity)
            except JobLookupError as exc:
                await self._fail(row.job_id, exc, delivery, sent_hash, taken)
                return
        if job is None:
            note = " (it is not in `jobs`, and `jobs_lookup` found nothing)" if self._jobs_lookup is not None else ""
            error = UnknownJob(f"This worker does not run a job called {message.job_name!r}{note}")
            await self._fail(row.job_id, error, delivery, sent_hash, taken)
            return
        try:
            job_input = job.input_model.model_validate(message.input)
        except ValidationError as exc:
            await self._fail(row.job_id, InvalidJobInput(str(exc)), delivery, sent_hash, taken)
            return
        # Take the job in one atomic step: it succeeds only if the job is still queued and nobody asked to cancel it. A client
        # that cancels at the same moment loses or wins cleanly, and a job is never both cancelled and run.
        self._taking = True
        if taken is None and not await self.metadata_store.start_job(
            row.job_id, worker_id=self.worker_id, lease=self.lease, input_hash=sent_hash
        ):
            current = await self.metadata_store.get_job(row.job_id)
            if (
                current is not None
                and current.status is Status.INIT
                and current.cancel_requested
                and sent_hash in (None, current.input_hash)  # an outdated message changes nothing
            ):
                await self.metadata_store.cancel_queued_job(row.job_id)  # asked to cancel before it started
            logger.info(
                "worker_skipped job_id=%s: it was cancelled, is not queued any more, or the message is outdated",
                row.job_id,
            )
            await self._ack_if_nothing_left(row.job_id, delivery, sent_hash)
            return
        started = await self.metadata_store.get_job(row.job_id)
        if started is None:  # deleted under us: nothing to run
            await self._ack(delivery)
            return
        owner = JobOwner(worker_id=self.worker_id, executions=started.executions)
        if taken is not None:
            logger.warning("worker_takeover job_id=%s execution=%d", row.job_id, owner.executions)
        task = asyncio.create_task(self._run_job(delivery, row, job, job_input, owner, identity))
        self._tasks[row.job_id] = task
        self._deliveries[row.job_id] = delivery
        self._owners[row.job_id] = owner
        task.add_done_callback(lambda _: self._ended(row.job_id))

    async def _lookup(self, name: str, job_hash: str | None, identity: Any) -> "type[Job] | None":
        """Ask `jobs_lookup` for a job it was given nothing about, and check the answer before anything runs."""
        assert self._jobs_lookup is not None
        limit = asyncio.timeout(self.jobs_lookup_timeout)
        try:
            async with limit:
                found = await self._jobs_lookup(name, job_hash, identity)
        except Exception as exc:
            if limit.expired():  # the lookup was cancelled by the timeout, not by an error of its own
                raise JobLookupError(f"jobs_lookup took longer than {self.jobs_lookup_timeout:g} seconds") from exc
            raise JobLookupError(f"jobs_lookup raised {type(exc).__name__}: {exc}") from exc
        if found is None:
            return None
        try:
            declared = as_job(found)
        except TypeError as exc:
            raise JobLookupError(f"jobs_lookup returned something that is not a job: {exc}") from exc
        if declared.name != name:
            raise JobLookupError(f"jobs_lookup was asked for {name!r} and returned a job called {declared.name!r}")
        if job_hash is not None and declared.job_hash() != job_hash:
            raise JobLookupError(
                f"the job {name!r} is not the one that was submitted: its hash is not the one recorded when it was"
            )
        return declared

    def _ended(self, job_id: str) -> None:
        self._tasks.pop(job_id, None)
        self._deliveries.pop(job_id, None)
        self._owners.pop(job_id, None)
        self._lost.discard(job_id)
        self._requeue.discard(job_id)
        self._cancelled.discard(job_id)
        self._wake.set()

    async def _fail(
        self, job_id: str, exc: BaseException, delivery: Delivery, sent_hash: str | None, owner: JobOwner | None
    ) -> None:
        """Fail a job that will not run, and acknowledge its message. For a job of a trigger (`sent_hash`) the step is conditional:
        the message is still the job's, and the job is still `INIT`, or is this worker's after a takeover (`owner`). A step that
        does not go through acknowledges the message only if it has nothing left to do."""
        error_type, error_hash = error_fields(exc)  # the text goes to the log, not the run log
        if sent_hash is None:
            await self.metadata_store.set_job_status(
                job_id, Status.FAILED, error_type=error_type, error_hash=error_hash
            )
        elif not await self.metadata_store.fail_job_from_message(
            job_id, sent_hash, error_type, error_hash, owner=owner
        ):
            logger.info(
                "worker_skipped job_id=%s: not failed (%s): the job changed, ended or is another worker's",
                job_id,
                error_type,
            )
            await self._ack_if_nothing_left(job_id, delivery, sent_hash)
            return
        logger.error("job_failed job_id=%s error=%s: %s", job_id, error_type, exc)
        await self._ack(delivery)

    async def _ack_if_nothing_left(self, job_id: str, delivery: Delivery, sent_hash: str | None) -> None:
        """After a step on the job that did not go through: acknowledge the message only if its job is over or unknown, or the
        message is outdated. Otherwise leave it alone (a job that is `RUNNING`, or back in `INIT`): it comes back by the queue's
        lease."""
        current = await self.metadata_store.get_job(job_id)
        if current is None or current.status in FINAL or sent_hash not in (None, current.input_hash):
            await self._ack(delivery)

    async def _run_job(
        self,
        delivery: Delivery,
        row: JobRow,
        job: type[Job],
        job_input: BaseModel,
        owner: JobOwner,
        identity: Any = None,
    ) -> None:
        job_id = row.job_id

        async def on_cancel() -> None:
            if job_id in self._lost:  # it is not ours any more: write nothing, and the message is not ours to settle
                return
            if job_id in self._requeue:  # a shutdown: back to the queue, to run again
                await self._give_back(delivery, job_id, owner)
                return
            try:  # a client asked, or `cancel()` was called
                await write_final_status(self.metadata_store, job_id, Status.CANCELLED, owner=owner)
            except JobLost:
                self._log_lost(job_id)
                return
            await self._ack(delivery)
            logger.warning("job_cancelled job_id=%s", job_id)

        try:  # the same code as `run_job` runs a job with: the worker only adds the queue
            await execute_job(
                self.runner,
                job,
                job_id,
                job_input,
                self.results,
                on_cancel=on_cancel,
                trace_context=delivery.message.trace_context,
                owner=owner,
                lost=lambda: job_id in self._lost,
                identity=identity,
                let_run_log_errors_out=True,
                ending=lambda: self._cancelled.add(job_id),  # its end is being written: nothing cancels it any more
            )
        except asyncio.CancelledError:
            return  # `on_cancel` has settled the message and the status, or the job was lost
        except JobLost:
            self._log_lost(job_id)
            return  # a write found the job taken: it is not ours, so nothing is written and the message is not acknowledged
        except Exception:  # not an outcome of the job: never FAILED for this
            if job_id in self._lost:
                return
            logger.exception("worker_job_error job_id=%s", job_id)
            self._cancelled.add(job_id)  # its end is being written: nothing cancels it any more
            await self._give_back(delivery, job_id, owner)
            return
        await self._ack(delivery)

    # the lease

    def _log_lost(self, job_id: str, owner: JobOwner | None = None) -> None:
        owner = owner or self._owners.get(job_id)
        logger.warning("job_lost job_id=%s execution=%s", job_id, owner.executions if owner else "?")

    def _lose(self, job_id: str) -> None:
        """The job was taken from this worker: stop it at once, quietly (nothing is written to it)."""
        if job_id in self._lost:
            return
        self._lost.add(job_id)
        self._log_lost(job_id)
        self.cancel(job_id)

    async def _heartbeat(self) -> None:
        """Every `heartbeat` seconds: renew, in one update, the lease of every job running here, and extend the queue's lease of
        its message. A job whose lease could not be renewed was taken from this worker: it is stopped."""
        while True:
            await asyncio.sleep(self.heartbeat)
            held = {job_id: owner.executions for job_id, owner in self._owners.items() if job_id not in self._lost}
            if not held:
                continue
            try:
                owned = await self.metadata_store.renew_job_leases(self.worker_id, held, self.lease)
            except Exception:
                logger.exception("worker_heartbeat_failed")
                continue
            for job_id in held.keys() - owned:
                self._lose(job_id)
            for job_id in owned:
                delivery = self._deliveries.get(job_id)
                if delivery is None:
                    continue
                try:
                    await self.queue.extend(delivery)
                except Exception:
                    logger.exception("worker_extend_failed job_id=%s", job_id)

    # cancelling and stopping

    async def _poll_cancels(self) -> None:
        """Every `cancel_poll` seconds, one query for all the jobs running here: cancel the ones a client asked to cancel."""
        while True:
            await asyncio.sleep(self.cancel_poll)
            if not self._tasks:
                continue
            try:
                for job_id in await self.metadata_store.list_cancel_requested(list(self._tasks)):
                    self.cancel(job_id)
            except Exception:
                logger.exception("worker_cancel_poll_failed")

    async def _shutdown(self, grace: float) -> None:
        """Wait up to `grace` for the running jobs, then cancel what is left and return it to the queue. A job that is writing
        its end is not cancelled: it is waited for, with the retries of its final status."""
        tasks = dict(self._tasks)
        if not tasks:
            return
        pending = set(tasks.values())
        if grace > 0:
            _, pending = await asyncio.wait(pending, timeout=grace)
        for job_id, task in tasks.items():
            if task in pending and job_id not in self._cancelled:  # one that was cancelled is writing its end
                self._requeue.add(job_id)
                self.cancel(job_id)
        if pending:
            await asyncio.wait(pending)  # not `gather`: cancelling this wait must not cancel the tasks again
