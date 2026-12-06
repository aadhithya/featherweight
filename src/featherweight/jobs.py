"""Jobs: a `Job` is a declared class, run in your process by `run_job` or on a worker by name, by the same code (`execute_job`).

A `Job` has a name, a version, an input model and an output model (Pydantic), and `async run(ctx, input)`. A plain agent can
be a job too (`as_job`). A job is what a client submits to a queue and a worker runs (see docs/specs/submitted-jobs.md).
"""

import asyncio
import inspect
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, ClassVar, Generic, TypeVar, get_type_hints, overload

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, PrivateAttr

from featherweight.context import CURRENT_JOB_EXECUTION, IN_BACKGROUND_JOB
from featherweight.db import FINAL, JobLost, JobOwner, MetadataStore, is_run_log_error, new_id, run_log_call
from featherweight.fingerprint import agent_hash, error_fields, input_hash, job_hash
from featherweight.models import AgentBase, AgentInput, AgentResult, Status
from featherweight.observers import Entered, JobEnd, JobStart
from featherweight.results import ResultKey, ResultStore
from featherweight.runner import AgentRunner
from featherweight.streaming import ChatInput, StreamingAgent, StreamingRun

logger = logging.getLogger(__name__)

T = TypeVar("T")
MAX_ERROR_CHARS = 2000
JOB_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*$")  # use `fullmatch`: `$` also matches before a trailing newline

DEFAULT_JOB_TIMEOUT = 600.0  # seconds: ten minutes

FINAL_WRITE_TRIES = 4  # the write of a job's final status: the first try, and three more
FINAL_WRITE_PAUSE = 2.0  # seconds between two tries


class UnknownJob(Exception):
    """A message or a schedule named a job that its reader was not given."""


class JobLookupError(Exception):
    """`jobs_lookup` raised, returned something that is not a job, returned a job with another name than the one asked for, or returned a
    job whose hash is not the one recorded when the job was submitted (it changed while the job waited). The job is not run."""


class JobTimeout(TimeoutError):
    """A job ran for longer than its `timeout`. It is the error type that the job fails with."""


def _check_timeout(label: str, timeout: Any) -> None:
    if timeout is None:
        return
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not timeout > 0:
        raise TypeError(f"{label}.timeout must be a positive number of seconds, or None for no limit")


class JobContext(BaseModel):
    """What a job gets when it runs. `run`, `run_many` and `stream` run agents **in this job**, so that they share its trace
    and its resume. `metadata_store` and `results` are the runner's database and result store, and `cancel` and `background_message` are
    the runner's own. The runner is not given: a run made with it would be in no job (docs/specs/submitted-jobs.md#what-a-jobs-context-gives).

    **A context starts runs only from code that runs inside its job.** `run`, `run_many` and `stream` raise `RuntimeError`
    once the execution it was made for is over, and when the calling code does not run in that execution: in another job, or in
    none. So a context that is kept and used later cannot file a run under its old job, with that job's identity. The tasks that
    the job starts are inside it, and so is `asyncio.to_thread`. A context that you build yourself, in a test say, was made for
    no execution: it works, and is refused only inside a running job that is not its own."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str
    identity: Any = None  # who the job is for (docs/specs/identity.md); every run of this context has it

    _runner: AgentRunner = PrivateAttr()
    _execution: tuple[str, int] | None = PrivateAttr(default=None)  # the execution it was made for, while a job runs
    _over: bool = PrivateAttr(default=False)  # that execution has ended

    def __init__(self, *, runner: AgentRunner, **data: Any):
        if not isinstance(runner, AgentRunner):
            raise TypeError(f"runner must be an AgentRunner, got {type(runner).__name__}")
        super().__init__(**data)
        self._runner = runner

    @property
    def metadata_store(self) -> MetadataStore:
        return self._runner.metadata_store

    @property
    def results(self) -> ResultStore | None:
        return self._runner.results

    async def run(self, agent_cls: type[AgentBase], agent_input: AgentInput) -> AgentResult[Any]:
        self._check_usable()
        return await self._runner._run_call(
            agent_cls, agent_input, job_id=self.job_id, group_id=None, identity=self.identity
        )

    async def run_many(self, agent_cls: type[AgentBase], agent_inputs: Sequence[AgentInput]) -> list[AgentResult[Any]]:
        self._check_usable()
        return await self._runner._run_many_call(
            agent_cls, agent_inputs, job_id=self.job_id, group_id=None, identity=self.identity
        )

    def stream(self, agent_cls: type[StreamingAgent], chat_input: ChatInput) -> StreamingRun:
        """A streaming run in this job. Like any streaming run, a resume does not reuse it."""
        self._check_usable()
        return self._runner._new_stream(
            agent_cls,
            chat_input,
            job_id=self.job_id,
            group_id=None,
            identity=self.identity,
            on_start=self._check_usable,  # the loop may be run from somewhere else, or later
        )

    def cancel(self, run_id: str) -> bool:
        """`AgentRunner.cancel`: stops any streaming run of the runner with this id, of this job or not."""
        return self._runner.cancel(run_id)

    async def background_message(self, job_id: str) -> HumanMessage:
        """`AgentRunner.background_message`."""
        return await self._runner.background_message(job_id)

    def _check_usable(self) -> None:
        if self._over:
            raise RuntimeError(f"the execution of job {self.job_id} that this context was made for is over")
        current = CURRENT_JOB_EXECUTION.get()
        if self._execution is not None:
            outside = current != self._execution
        else:
            outside = current is not None and current[0] != self.job_id
        if outside:
            raise RuntimeError(f"the context of job {self.job_id} starts runs only from code that runs inside that job")


class Job(ABC):
    """A job, declared as a class, like an agent. Subclass it, set `name`, `version`, `input_model` and `output_model`, and write
    `run`. A worker is given the classes it can run, and runs one by its name.

    The checks are made when the class is defined: a missing or odd name or version, or a model that is not Pydantic, or a
    `timeout` that is not a positive number or `None`, is an error then, not when a job arrives. A class that has not written
    `run` cannot be built.

    `timeout` is how many seconds one execution of the job may run (default 600; `None` for no limit). A job that exceeds it is
    cancelled and fails with error type `JobTimeout`, in a worker and in `run_job` alike. It is not part of `job_hash`."""

    name: ClassVar[str]
    version: ClassVar[str]
    input_model: ClassVar[type[BaseModel]]
    output_model: ClassVar[type[BaseModel]]
    timeout: ClassVar[float | None] = DEFAULT_JOB_TIMEOUT  # seconds one execution may run; None for no limit

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if getattr(cls.run, "__isabstractmethod__", False):  # a base for other jobs, not a job
            return
        name, version = getattr(cls, "name", None), getattr(cls, "version", None)
        if not isinstance(name, str) or not JOB_NAME.fullmatch(name):
            raise TypeError(
                f"{cls.__name__}.name must be a string of letters, digits, '_', '.' or '-', starting with a letter"
            )
        if not isinstance(version, str) or not version:
            raise TypeError(f"{cls.__name__}.version must be a non-empty string")
        for attribute in ("input_model", "output_model"):
            model = getattr(cls, attribute, None)
            if not (isinstance(model, type) and issubclass(model, BaseModel)):
                raise TypeError(f"{cls.__name__}.{attribute} must be a Pydantic model class")
        _check_timeout(cls.__name__, cls.timeout)

    @classmethod
    def job_hash(cls) -> str:
        """SHA-256 of the declaration: it changes when the name, the version or either schema does."""
        return job_hash(cls.name, cls.version, cls.input_model, cls.output_model)

    @abstractmethod
    async def run(self, ctx: JobContext, input: Any) -> Any:
        """Do the job: run agents with `ctx.run`, and return an instance of `output_model`."""


def _build_job(
    fn: Callable[..., Awaitable[Any]], name: str | None, version: str, timeout: float | None = DEFAULT_JOB_TIMEOUT
) -> type[Job]:
    """The `Job` class of a function `async def f(ctx: JobContext, input: In) -> Out`."""
    label = getattr(fn, "__name__", repr(fn))
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"@job needs an async function, and {label} is not one")
    parameters = list(inspect.signature(fn).parameters.values())
    if len(parameters) != 2:
        raise TypeError(f"@job needs a function of two arguments (ctx, input), and {label} has {len(parameters)}")
    hints = get_type_hints(fn)
    input_model, output_model = hints.get(parameters[1].name), hints.get("return")
    for what, model in (("the input", input_model), ("the return value", output_model)):
        if not (isinstance(model, type) and issubclass(model, BaseModel)):
            raise TypeError(
                f"@job reads the models from the annotations: {what} of {label} must be annotated with a Pydantic model"
            )

    async def run(self: Job, ctx: JobContext, input: Any) -> Any:
        return await fn(ctx, input)

    run.__doc__ = fn.__doc__
    return type(
        label,
        (Job,),
        {
            "name": name or label,
            "version": version,
            "input_model": input_model,
            "output_model": output_model,
            "timeout": timeout,
            "run": run,
            "function": staticmethod(fn),
            "__doc__": fn.__doc__,
            "__module__": getattr(fn, "__module__", __name__),
        },
    )


@overload
def job(fn: Callable[..., Awaitable[Any]], /) -> type[Job]: ...
@overload
def job(
    *, name: str | None = None, version: str = "1", timeout: float | None = DEFAULT_JOB_TIMEOUT
) -> Callable[[Callable[..., Awaitable[Any]]], type[Job]]: ...
def job(
    fn: Callable[..., Awaitable[Any]] | None = None,
    /,
    *,
    name: str | None = None,
    version: str = "1",
    timeout: float | None = DEFAULT_JOB_TIMEOUT,
) -> Any:
    """Make a `Job` class from an async function: `async def summarise(ctx: JobContext, input: In) -> Out`. The name is the
    function's (or `name=`), the version `"1"` (or `version=`), and the input and output models are the annotations of `input` and
    the return value. `timeout=` is the seconds one execution may run (default 600, `None` for no limit). The function becomes the class, usable wherever a `Job` is; the function itself is `Summarise.function`.

        @job
        async def summarise(ctx: JobContext, input: SummariseInput) -> SummariseOutput: ...

        @job(name="summarise", version="2", timeout=120)
        async def summarise(ctx, input: SummariseInput) -> SummariseOutput: ...
    """
    if fn is not None:
        return _build_job(fn, name, version, timeout)
    return lambda function: _build_job(function, name, version, timeout)


class RunFailed(RuntimeError):
    """An agent that was run as a job failed (its attempts were used up). The message is the agent's error."""


_AGENT_JOBS: dict[type[AgentBase], type[Job]] = {}


def as_job(job: type[Job] | type[AgentBase]) -> type[Job]:
    """A `Job` class as it is, or a plain agent class as a job: its name, its input model, its output model, and `agent_hash`
    as the job hash. A streaming agent cannot be a job (it streams to a person)."""
    if isinstance(job, type) and issubclass(job, Job):
        return job
    if not (isinstance(job, type) and issubclass(job, AgentBase)):
        raise TypeError(f"{job!r} is neither a Job nor an agent class")
    if job.streaming:
        raise TypeError(f"{job.__name__} is a streaming agent: it streams to a person and cannot be a job")
    if job not in _AGENT_JOBS:
        agent = job()  # ty: ignore[missing-argument]  # a subclass supplies the defaults

        class AgentJob(Job):
            name = agent.name
            version = agent.version
            input_model = job.input_model
            output_model = job.output_model

            @classmethod
            def job_hash(cls) -> str:
                return agent_hash(job())  # ty: ignore[missing-argument]

            async def run(self, ctx: JobContext, input: Any) -> Any:
                result = await ctx.run(job, input)
                if result.status is not Status.SUCCESS or result.output is None:
                    raise RunFailed(result.error or "the agent failed")
                return result.output

        AgentJob.__name__ = AgentJob.__qualname__ = f"{job.__name__}Job"
        _AGENT_JOBS[job] = AgentJob
    return _AGENT_JOBS[job]


# `async def jobs_lookup(name, job_hash, identity) -> Job class | agent class | None`: see `JobWorker`.
JobsLookup = Callable[[str, "str | None", Any], Awaitable["type[Job] | type[AgentBase] | None"]]


def jobs_by_name(jobs: Sequence[type[Job] | type[AgentBase]], reader: str) -> dict[str, type[Job]]:
    """The jobs that `reader` (a worker, a schedule store) was given, by name."""
    named: dict[str, type[Job]] = {}
    for given in jobs:
        declared = as_job(given)
        if declared.name in named and named[declared.name] is not declared:
            raise ValueError(f"Two jobs are called {declared.name!r}: {reader} runs a job by its name")
        named[declared.name] = declared
    return named


async def look_up(
    jobs_lookup: JobsLookup, name: str, job_hash: str | None, identity: Any, timeout: float
) -> type[Job] | None:
    """Ask `jobs_lookup` for a job, and check the answer: `None` if it knows none, `JobLookupError` if it raises, takes longer
    than `timeout` seconds or answers with the wrong thing. `job_hash=None` takes the definition as it is now."""
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            found = await jobs_lookup(name, job_hash, identity)
    except Exception as exc:
        if limit.expired():  # the lookup was cancelled by the timeout, not by an error of its own
            raise JobLookupError(f"jobs_lookup took longer than {timeout:g} seconds") from exc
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


class JobOutcome(BaseModel, Generic[T]):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    job_id: str
    status: Status  # SUCCESS or FAILED (CANCELLED or INIT when the job was not started: see `run_job`)
    result: T | None = None  # the job's output model, on SUCCESS
    error: str | None = None  # `ExceptionType: message`, on FAILED


class InvalidJobOutput(Exception):
    """A job returned something that is not an instance of its output model."""


async def _not_cut_off(write: Awaitable[None]) -> None:
    """Await a write of a job's end, which a cancellation does not cut off: the cancellation is raised once the write is over. If
    the write itself failed, its error is raised, and not the cancellation."""
    task = asyncio.ensure_future(write)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])  # which does not cancel the task when this one is cancelled
        except asyncio.CancelledError as exc:
            cancelled = exc
    task.result()
    if cancelled is not None:
        raise cancelled


async def write_final_status(
    metadata_store: MetadataStore,
    job_id: str,
    status: Status,
    *,
    owner: JobOwner | None,
    error_type: str | None = None,
    error_hash: str | None = None,
) -> None:
    """Write the final status of a job that ran, trying `FINAL_WRITE_TRIES` times, `FINAL_WRITE_PAUSE` seconds apart. Before
    each new try the job is read: if an earlier write went through (and only its answer was lost), there is nothing more to do,
    where a second write would find the job not `RUNNING` and raise `JobLost`. A read that fails uses up the try. `LookupError`,
    `ValueError` and `JobLost` are answers of the `MetadataStore`, and are not tried again. The last error is raised, as it is.

    A cancellation during the tries or the pauses does not stop them: it is raised when they are over."""

    async def write() -> None:
        for attempt in range(1, FINAL_WRITE_TRIES + 1):
            try:
                if attempt > 1:
                    row = await metadata_store.get_job(job_id)
                    if (
                        row is not None
                        and row.status is status
                        and (owner is None or (row.worker_id, row.executions) == (owner.worker_id, owner.executions))
                    ):
                        return
                await metadata_store.set_job_status(
                    job_id, status, error_type=error_type, error_hash=error_hash, owner=owner
                )
                return
            except (LookupError, ValueError, JobLost):
                raise
            except Exception as exc:
                if attempt == FINAL_WRITE_TRIES:
                    raise
                logger.warning(
                    "job_status_not_written job_id=%s status=%s try=%d/%d error_type=%s",
                    job_id,
                    status.value,
                    attempt,
                    FINAL_WRITE_TRIES,
                    type(exc).__name__,
                )
                await asyncio.sleep(FINAL_WRITE_PAUSE)

    with run_log_call():
        await _not_cut_off(write())


async def _fail_unfinished(
    metadata_store: MetadataStore, job_id: str, worker_id: str, owner: JobOwner | None, error: Exception
) -> None:
    """Mark `FAILED` a job in this process that `error` left unfinished. It is tried once: if that fails too, it is logged and
    the job stays as it is. `owner` is None when the error came before the execution was known: the job is then read first, and
    only one that this call started, or that nobody did (`INIT`), is failed. It never raises an error of its own."""
    error_type, error_hash = error_fields(error)

    async def write() -> None:
        try:
            current = owner
            if current is None:
                row = await metadata_store.get_job(job_id)
                if row is None or row.status in FINAL:
                    return
                if row.status is Status.INIT:  # it was never started
                    if await metadata_store.fail_queued_job(job_id, error_type, error_hash):
                        logger.error("job_failed job_id=%s error_type=%s: it was left unfinished", job_id, error_type)
                    return
                if row.worker_id != worker_id:
                    return
                current = JobOwner(worker_id=worker_id, executions=row.executions)
            await metadata_store.set_job_status(
                job_id, Status.FAILED, error_type=error_type, error_hash=error_hash, owner=current
            )
            logger.error("job_failed job_id=%s error_type=%s: it was left unfinished", job_id, error_type)
        except JobLost:
            logger.info("job_not_failed job_id=%s: it has ended, or is another's", job_id)
        except Exception:
            logger.exception("job_left_unfinished job_id=%s: it could not be marked FAILED", job_id)

    await _not_cut_off(write())


async def _cancel_unfinished(metadata_store: MetadataStore, job_id: str, worker_id: str) -> None:
    """Mark `CANCELLED` a job in this process whose task was cancelled before `execute_job` ended it: one that is still `INIT` (never
    started), or `RUNNING` and started by this call. A job that has ended, or that another worker has, is left alone. It is tried once;
    it never raises an error of its own."""

    async def write() -> None:
        try:
            row = await metadata_store.get_job(job_id)
            if row is None or row.status in FINAL:
                return
            if row.status is Status.INIT:  # it was never started
                if await metadata_store.cancel_queued_job(job_id):
                    logger.warning("job_cancelled job_id=%s: it was cancelled before it started", job_id)
                return
            if row.worker_id != worker_id:
                return
            await metadata_store.set_job_status(
                job_id, Status.CANCELLED, owner=JobOwner(worker_id=worker_id, executions=row.executions)
            )
            logger.warning("job_cancelled job_id=%s: it was cancelled as it started", job_id)
        except JobLost:
            logger.info("job_not_cancelled job_id=%s: it has ended, or is another's", job_id)
        except Exception:
            logger.exception("job_left_unfinished job_id=%s: it could not be marked CANCELLED", job_id)

    await _not_cut_off(write())


async def execute_job(
    runner: AgentRunner,
    job: type[Job],
    job_id: str,
    job_input: BaseModel,
    results: ResultStore | None,
    *,
    on_cancel: Callable[[], Awaitable[None]] | None = None,
    trace_context: Mapping[str, str] = {},
    owner: JobOwner | None = None,
    lost: Callable[[], bool] | None = None,
    identity: Any = None,
    let_run_log_errors_out: bool = False,
    ending: Callable[[], None] | None = None,
) -> JobOutcome[BaseModel]:
    """Run a job that has been started (its row is `RUNNING`), keep its result and set its final status. This is the one function
    that runs a job, for `run_job` (in your process) and for the worker, so that the two cannot differ: the same row, hashes,
    events, result, and the same calls to the runner's observers.

    A job that raises is a `FAILED` outcome, not an exception (the error type and hash go to the run log, the text to the log and
    the outcome). A cancelled task sets `CANCELLED` (or runs `on_cancel`, which the worker uses to put a job back on the queue)
    and re-raises the cancellation.

    The observers' `job` scope wraps the whole run, so that an observer can make its span the current one while the pipeline
    runs. `trace_context` is the carrier that came with the message (a worker), and is empty for `run_job`.

    `owner` (who started the job) makes every write to the job conditional on it still being the owner, in the statement itself.
    A write that finds the job taken from it raises `JobLost` and writes nothing: this function lets it through (the observers'
    scope ends with error type `JobLost`, for tracing only) and the caller drops the job. A task that is cancelled because the
    job was lost (`lost()` says so) writes nothing to the job either.

    `let_run_log_errors_out` is the worker's: an error of the run log while the job runs is then not an outcome of the job. It is
    raised (the observers' scope ends with its error type), and the worker gives the job back.

    The write of the final status is retried (`write_final_status`); an error that it still raises comes out of this function.
    `ending` is the worker's too: it is called before the `SUCCESS` or `FAILED` of the job is written, so that the worker stops
    cancelling its task."""
    observers = runner._observers
    scope: Entered | None = None
    with run_log_call():
        row = await runner.metadata_store.get_job(job_id)
    in_background = row is not None and row.parent_attempt_id is not None  # started as a background job
    if observers:
        scope = await observers.enter(
            "job",
            JobStart(
                job_id=job_id,
                name=job.name,
                version=job.version,
                job_hash=(row.job_hash if row else None) or job.job_hash(),
                input_hash=(row.input_hash if row else None) or input_hash(job_input),
                resumable=row.resumable if row else False,
                resumed_from=row.resumed_from if row else None,
                execution=owner.executions if owner is not None else None,
                trace_context=dict(trace_context),
                input=job_input.model_dump(mode="json") if observers.wants_content else None,
            ),
        )
    try:
        token = IN_BACKGROUND_JOB.set(True) if in_background else None  # what it runs cannot start background jobs
        try:
            outcome, error_type = await _execute(
                runner, job, job_id, job_input, results, on_cancel, owner, identity, let_run_log_errors_out, ending
            )
        finally:
            if token is not None:
                IN_BACKGROUND_JOB.reset(token)
    except asyncio.CancelledError:
        if scope is not None:
            if lost is not None and lost():  # for tracing only: nothing is written to the job
                await scope.leave(JobEnd(status=Status.FAILED, error_type="JobLost"))
            else:
                await scope.leave(JobEnd(status=Status.CANCELLED))
        raise
    except JobLost:
        if scope is not None:
            await scope.leave(JobEnd(status=Status.FAILED, error_type="JobLost"))
        raise
    except Exception as exc:  # not an outcome of the job (the run log failed): for tracing only
        if scope is not None:
            await scope.leave(JobEnd(status=Status.FAILED, error_type=type(exc).__name__))
        raise
    if scope is not None:
        await scope.leave(
            JobEnd(
                status=outcome.status,
                error_type=error_type,
                output=outcome.result.model_dump(mode="json") if observers.wants_content and outcome.result else None,
                error=outcome.error if observers.wants_content else None,
            )
        )
    return outcome


async def _run_limited(job: type[Job], ctx: JobContext, job_input: BaseModel) -> Any:
    """`job.run`, for at most `job.timeout` seconds. Past that the work is cancelled (a run in it ends `CANCELLED`, as for a
    cancel) and `JobTimeout` is raised, which makes the job `FAILED`. Only the limit's own expiry is a timeout: a `TimeoutError`
    that the job raises itself, and a cancellation from outside (the user's, a shutdown), are not."""
    try:
        async with asyncio.timeout(job.timeout) as limit:
            return await job().run(ctx, job_input)
    except TimeoutError as exc:
        if limit.expired():
            raise JobTimeout(f"{job.name} ran for more than {job.timeout:g} seconds") from exc
        raise


async def _execute(
    runner: AgentRunner,
    job: type[Job],
    job_id: str,
    job_input: BaseModel,
    results: ResultStore | None,
    on_cancel: Callable[[], Awaitable[None]] | None,
    owner: JobOwner | None,
    identity: Any = None,
    let_run_log_errors_out: bool = False,
    ending: Callable[[], None] | None = None,
) -> tuple[JobOutcome[BaseModel], str | None]:
    """The run itself, and the type of the error if it failed."""
    logger.info("job_started job_id=%s job=%s", job_id, job.name)
    try:
        token = CURRENT_JOB_EXECUTION.set((job_id, owner.executions)) if owner is not None else None
        ctx = JobContext(runner=runner, job_id=job_id, identity=identity)
        ctx._execution = CURRENT_JOB_EXECUTION.get() if token is not None else None
        try:
            output = await _run_limited(job, ctx, job_input)
        finally:
            ctx._over = True  # however it ended: nothing starts a run through it any more
            if token is not None:
                CURRENT_JOB_EXECUTION.reset(token)
        if not isinstance(output, job.output_model):
            raise InvalidJobOutput(f"{job.name} returned {type(output).__name__}, not {job.output_model.__name__}")
        if results is not None:  # the output is the job's product: if it cannot be kept, the job fails
            with run_log_call():
                owned = owner is None or await runner.metadata_store.owns_job(job_id, owner)
            if not owned:
                # Not atomic with the write below (the store is the user's), so a very small window remains: for the same input
                # the later write wins. Better than writing a result for a job that another worker has taken.
                raise JobLost(f"Job {job_id} is not owned by {owner} any more")
            with run_log_call():
                row = await runner.metadata_store.get_job(job_id)
            if row is not None and row.job_hash and row.job_hash != job.job_hash():
                logger.warning(
                    "job_hash_differs job_id=%s: this process's %s is not the one that was submitted", job_id, job.name
                )
            key = ResultKey(
                job_id=job_id,
                agent_hash=(row.job_hash if row else None) or job.job_hash(),
                input_hash=(row.input_hash if row else None) or input_hash(job_input),
            )
            await results.put(key, output.model_dump(mode="json"))
    except asyncio.CancelledError:
        if on_cancel is not None:
            await on_cancel()
        else:
            await write_final_status(runner.metadata_store, job_id, Status.CANCELLED, owner=owner)
            logger.warning("job_cancelled job_id=%s job=%s", job_id, job.name)
        raise
    except JobLost:
        raise  # not an error of the job: it is not ours any more, and nothing is written to it
    except Exception as exc:
        if let_run_log_errors_out and is_run_log_error(exc):
            raise  # not an error of the job: the worker gives the job back
        error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
        error_type, error_hash = error_fields(exc)  # the text is returned and logged, not kept
        if ending is not None:
            ending()
        await write_final_status(
            runner.metadata_store, job_id, Status.FAILED, owner=owner, error_type=error_type, error_hash=error_hash
        )
        logger.error("job_failed job_id=%s job=%s error=%s", job_id, job.name, error, exc_info=exc)
        return JobOutcome[BaseModel](job_id=job_id, status=Status.FAILED, error=error), error_type
    if ending is not None:
        ending()
    await write_final_status(runner.metadata_store, job_id, Status.SUCCESS, owner=owner)
    logger.info("job_finished job_id=%s job=%s status=SUCCESS", job_id, job.name)
    return JobOutcome[BaseModel](job_id=job_id, status=Status.SUCCESS, result=output), None


async def run_job(
    runner: AgentRunner,
    job: type[Job] | type[AgentBase],
    input: BaseModel,
    *,
    job_id: str | None = None,
    resume_from: str | None = None,
    resumable: bool = False,
    trace_context: Mapping[str, str] = {},
    identity: Any = None,
) -> JobOutcome[Any]:
    """Run a job in your process: create it (or use `job_id`), start it, run it with `execute_job` (the code a worker runs it
    with), and return the outcome. `job` is a `Job` class, or a plain (non-streaming) agent class; `input` must be an instance
    of its input model (`TypeError` otherwise). The output is the job's output model, in `outcome.result`, and it is also written
    to the runner's result store if the runner has one. A job that raises is a FAILED outcome, not an exception; a cancelled
    task is marked CANCELLED and the cancellation is re-raised.

    `resumable=True` keeps the outputs of the job's steps, so that a later job can resume it. It is decided here, before the job
    runs: a job that did not keep them cannot be resumed. `resume_from` is the id of an earlier, resumable job: the new job
    records it, and a step that the earlier job already finished, with the same agent and input, is answered from the kept result
    instead of calling the model. `resume_from` and `resumable` cannot be combined with `job_id`: create the job with
    `metadata_store.create_job(name, resume_from=...)` and pass that.

    To run in the background and give the caller the id first: create the job yourself with `metadata_store.create_job`, then
    `asyncio.create_task(run_job(runner, job, input, job_id=job_id))`. A job that was cancelled (or started) before it could
    start is not run: the outcome has the status it has and no result.

    `trace_context` is the carrier of the caller's trace (W3C `traceparent`), for a runner that starts a job as a background job:
    the job's span then joins that trace. It is empty otherwise.

    `identity` is who the job is for. It is checked against the runner's `identity_type` (a `TypeError` when it is missing, of the
    wrong type, or given when no type is declared), the job reads it as `ctx.identity`, and every agent it runs has it.
    """
    declared = as_job(job)
    if not isinstance(input, declared.input_model):
        raise TypeError(f"{declared.name} expects a {declared.input_model.__name__}, got {type(input).__name__}")
    runner.identity.check(identity)
    if job_id is not None and (resume_from is not None or resumable):
        raise ValueError(
            "Use either job_id or resume_from/resumable: create the job with metadata_store.create_job(name, resume_from=..., "
            "resumable=...)"
        )
    metadata_store = runner.metadata_store
    with run_log_call():  # for a job that runs this one: these are calls of ours too
        job_id = job_id or await metadata_store.create_job(
            declared.name,
            resume_from=resume_from,
            resumable=resumable,
            job_version=declared.version,
            job_hash=declared.job_hash(),
            input_hash=input_hash(input),
        )
    # The same compare-and-set step as the worker's. A job run in your process has an owner (this call) and no lease: nothing
    # renews one, and nobody else takes it over, so there is no lease to lose.
    worker_id = f"process-{new_id()}"
    owner: JobOwner | None = None
    try:
        with run_log_call():
            taken = await metadata_store.start_job(job_id, worker_id=worker_id)
        if taken:
            with run_log_call():
                started = await metadata_store.get_job(job_id)
            if started is not None:
                owner = JobOwner(worker_id=worker_id, executions=started.executions)
            return await execute_job(
                runner,
                declared,
                job_id,
                input,
                runner.results,
                owner=owner,
                trace_context=trace_context,
                identity=identity,
            )
    except JobLost:
        raise  # it is not ours any more: nothing is written to it
    except asyncio.CancelledError:
        # `execute_job` ends a job that it ran. A cancel that landed before it (while this call took the job) would leave the job
        # `RUNNING`, or `INIT`, with nothing that finishes it.
        await _cancel_unfinished(metadata_store, job_id, worker_id)
        raise
    except Exception as exc:  # nothing else will finish a job in this process
        await _fail_unfinished(metadata_store, job_id, worker_id, owner, exc)
        raise
    with run_log_call():
        row = await metadata_store.get_job(job_id)
    status = row.status if row is not None else Status.FAILED
    logger.info("job_not_started job_id=%s status=%s", job_id, status.value)
    return JobOutcome[Any](job_id=job_id, status=status, error=f"The job is {status.value}, so it did not run")
