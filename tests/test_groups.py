"""Groups: a label that the application puts on runs that are in no job (docs/specs/runner.md#groups). Fake models only."""

import asyncio
import json
import logging

import pytest
from fakes import Echo, EchoInput, FakeSettings, Scripted, Streams, runner_with, structured_reply, tool_reply, use_model
from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool
from pydantic import BaseModel
from test_background_jobs import (
    PARENT_INPUT,
    Child,
    Parent,
    child_done,
    finished,
    parent_done,
    start_child,
    tool_results,
)
from test_log_lines import lines, one
from test_streaming import Chat, collect, say
from test_subagents import PARENT_INPUT as LAUNCHER_INPUT
from test_subagents import Parent as Launcher
from test_subagents import child_done as launched_done
from test_subagents import launch_child
from test_subagents import parent_done as launcher_done

from featherweight.client import JobClient
from featherweight.context import RunContext
from featherweight.jobs import JobContext, job, run_job
from featherweight.model_settings import ModelSettings
from featherweight.models import AgentBase, Status
from featherweight.runner import AgentRunner
from featherweight.testing import MemoryQueue, MemoryResultStore
from featherweight.worker import JobWorker

ECHO = EchoInput(text="a")
LONGEST = "g" * 512
TWO_BYTES_EACH = "é" * 256  # 512 bytes, 256 characters


def echoed(text: str = "a"):
    return structured_reply("EchoOutput", {"echoed": text})


async def count_jobs(db) -> int:
    async with db.conn.execute("SELECT COUNT(*) FROM jobs") as cursor:
        row = await cursor.fetchone()
    return row[0]


# what a group is


async def test_a_grouped_run_records_its_group_on_every_attempt_and_is_in_no_job(db):
    runner = runner_with(db, Scripted(script=[RuntimeError("down"), echoed()]))

    result = await runner.run(Echo, ECHO, group_id="incident-42")

    assert result.status == Status.SUCCESS
    rows = await db.list_attempts(group_id="incident-42")
    assert [(r.attempt, r.group_id, r.job_id, r.run_id) for r in rows] == [
        (1, "incident-42", None, result.run_id),
        (2, "incident-42", None, result.run_id),
    ]
    assert await count_jobs(db) == 0  # nothing was created for the group


async def test_run_many_and_stream_take_the_group_too(db):
    runner = runner_with(db, Scripted(script=[echoed(), echoed()]))
    await runner.run_many(Echo, [ECHO, EchoInput(text="b")], group_id="many")
    use_model(Streams(turns=[["Hel", "lo"]]))
    await collect(runner.stream(Chat, say("hi"), group_id="support-17"))

    assert [r.agent_name for r in await db.list_attempts(group_id="many")] == ["echo", "echo"]
    (turn,) = await db.list_attempts(group_id="support-17")
    assert (turn.agent_name, turn.thread_id, turn.job_id) == ("chat", "t-1", None)


async def test_a_run_without_a_group_has_none_and_the_thread_id_is_not_used_for_it(db):
    runner = runner_with(db, Scripted(script=[echoed()]))
    await runner.run(Echo, ECHO)
    use_model(Streams(turns=[["Hi"]]))
    await collect(runner.stream(Chat, say("hi")))  # the client named the thread "t-1"

    assert [r.group_id for r in await db.list_attempts()] == [None, None]
    assert await db.list_attempts(group_id="t-1") == []


@pytest.mark.parametrize("group_id", ["g", LONGEST, TWO_BYTES_EACH], ids=["one byte", "512 bytes", "512 bytes of é"])
async def test_a_group_id_of_1_to_512_bytes_is_taken(db, group_id):
    runner = runner_with(db, Scripted(script=[echoed()]))

    await runner.run(Echo, ECHO, group_id=group_id)

    assert [r.group_id for r in await db.list_attempts(group_id=group_id)] == [group_id]


@pytest.mark.parametrize(
    ("group_id", "error"),
    [("", ValueError), ("x" * 513, ValueError), ("é" * 257, ValueError), (42, TypeError)],
    ids=["empty", "513 bytes", "514 bytes in 257 characters", "not a string"],
)
async def test_another_group_id_is_refused_by_all_three_before_anything_is_written(db, group_id, error):
    runner = runner_with(db, Scripted(script=[]))

    with pytest.raises(error, match="group_id") as raised:
        await runner.run(Echo, ECHO, group_id=group_id)
    with pytest.raises(error, match="group_id"):
        await runner.run_many(Echo, [ECHO], group_id=group_id)
    with pytest.raises(error, match="group_id"):
        runner.stream(Chat, say("hi"), group_id=group_id)

    assert "xxx" not in str(raised.value) and "ééé" not in str(raised.value)  # the value is not quoted
    assert await db.list_attempts() == []


async def test_run_run_many_and_stream_take_no_job_id(db):
    runner = runner_with(db, Scripted(script=[]))
    job_id = await db.create_job("p")

    with pytest.raises(TypeError, match="job_id"):
        await runner.run(Echo, ECHO, job_id=job_id)  # ty: ignore[unknown-argument]
    with pytest.raises(TypeError, match="job_id"):
        await runner.run_many(Echo, [ECHO], job_id=job_id)  # ty: ignore[unknown-argument]
    with pytest.raises(TypeError, match="job_id"):
        runner.stream(Chat, say("hi"), job_id=job_id)  # ty: ignore[unknown-argument]


# what a group does not give


async def test_nothing_of_a_group_is_reused_or_kept(db):
    model = Scripted(script=[echoed(), echoed()])
    results = MemoryResultStore()
    runner = runner_with(db, model, results=results)

    first = await runner.run(Echo, ECHO, group_id="again")
    second = await runner.run(Echo, ECHO, group_id="again")

    assert (first.reused, second.reused, model.calls) == (False, False, 2)
    assert results._results == {}


class Reader(BaseModel):
    user_id: str


async def test_the_runs_of_a_group_may_be_for_different_identities(db):
    runner = runner_with(db, Scripted(script=[echoed(), echoed()]), identity_type=Reader)

    one_ = await runner.run(Echo, ECHO, group_id="shared", identity=Reader(user_id="a"))
    two = await runner.run(Echo, ECHO, group_id="shared", identity=Reader(user_id="b"))

    assert (one_.status, two.status) == (Status.SUCCESS, Status.SUCCESS)
    assert len({r.identity_hash for r in await db.list_attempts(group_id="shared")}) == 2


# inheritance


async def test_a_launched_agent_has_its_parents_group(db):
    runner = runner_with(db, Scripted(script=[launch_child(), launched_done(), launcher_done()]))

    result = await runner.run(Launcher, LAUNCHER_INPUT, group_id="tree")

    assert result.status == Status.SUCCESS
    rows = await db.list_attempts(group_id="tree")
    assert [(r.agent_name, r.depth) for r in rows] == [("parent", 1), ("child", 2)]


SEEN: list[tuple[str | None, str | None]] = []


@tool
async def note_where(runtime: ToolRuntime[RunContext]) -> str:
    """Note where this runs."""
    SEEN.append((runtime.context.job_id, runtime.context.group_id))
    return "noted"


class Noter(Echo):
    name: str = "noter"
    tools: list[BaseTool] = [note_where]


def notes():
    return Scripted(script=[tool_reply("note_where", {}, "n1"), echoed()])


async def test_a_tool_reads_the_group_and_in_a_job_there_is_none(db):
    SEEN.clear()
    runner = runner_with(db, notes())
    await runner.run(Noter, ECHO, group_id="g-1")

    use_model(notes())
    job_id = await db.create_job("p")
    await JobContext(runner=runner, job_id=job_id).run(Noter, ECHO)

    assert SEEN == [(None, "g-1"), (job_id, None)]
    assert [r.group_id for r in await db.list_attempts(job_id=job_id)] == [None]


# the log lines


async def test_the_log_lines_of_a_grouped_run_carry_the_group(db, caplog):
    runner = runner_with(db, Scripted(script=[launch_child(), launched_done(), launcher_done()]))
    with caplog.at_level(logging.INFO):
        await runner.run(Launcher, LAUNCHER_INPUT, group_id="lines")

    assert [line["group_id"] for line in lines(caplog, "run_started")] == ["lines", "lines"]
    assert [line["group_id"] for line in lines(caplog, "attempt_created")] == ["lines", "lines"]
    assert one(caplog, "agent_launch")["group_id"] == "lines"


async def test_the_log_lines_of_a_fan_out_and_of_a_stream_carry_the_group(db, caplog):
    runner = runner_with(db, Scripted(script=[echoed(), echoed()]))
    with caplog.at_level(logging.INFO):
        await runner.run_many(Echo, [ECHO, EchoInput(text="b")], group_id="fan")
        use_model(Streams(turns=[["Hi"]]))
        await collect(runner.stream(Chat, say("hi"), group_id="turn"))

    assert one(caplog, "fan_out_started")["group_id"] == one(caplog, "fan_out_finished")["group_id"] == "fan"
    assert one(caplog, "stream_started")["group_id"] == "turn"


# the jobs of a group


async def test_the_background_jobs_that_a_groups_runs_started_are_listed(db):
    results = MemoryResultStore()
    use_model(Scripted(script=[child_done()]), "child")
    model = Scripted(script=[start_child(), parent_done(), parent_done()])
    runner = runner_with(db, model, results=results)

    await runner.run(Parent, PARENT_INPUT, group_id="chat-1")
    await finished(runner)

    (child,) = await db.list_jobs(group_id="chat-1")
    assert child.job_id == json.loads(tool_results(model)[0])["job_id"]
    assert [r.group_id for r in await db.list_attempts(job_id=child.job_id)] == [None]  # its runs are the job's
    assert [r.agent_name for r in await db.list_attempts(group_id="chat-1")] == ["parent"]


class Delegator(Launcher):
    name: str = "delegator"
    subagents: list[type[AgentBase]] = [Parent]  # an agent that starts a background job
    model: ModelSettings = FakeSettings(key="delegator")


async def test_a_background_job_that_a_sub_agent_started_is_a_job_of_the_group_too(db):
    results = MemoryResultStore()
    use_model(Scripted(script=[child_done()]), "child")
    use_model(Scripted(script=[start_child(), parent_done(), parent_done()]))
    use_model(
        Scripted(
            script=[
                tool_reply("launch_agent", {"agent_name": "parent", "input_json": '{"task": "x"}'}, "l1"),
                launcher_done(),
            ]
        ),
        "delegator",
    )
    runner = AgentRunner(db, results=results, retry_delay_s=0.0)

    result = await runner.run(Delegator, LAUNCHER_INPUT, group_id="deep")
    await finished(runner)

    assert result.status == Status.SUCCESS
    assert [j.name for j in await db.list_jobs(group_id="deep")] == ["child"]


async def test_a_background_job_on_a_worker_is_listed_while_the_groups_run_is_still_going_on(db):
    queue, results = MemoryQueue(), MemoryResultStore()
    client = JobClient(db, queue, results)
    model = Scripted(script=[start_child(), parent_done(), parent_done()])
    runner = runner_with(db, model, results=results, background=client)
    parent = asyncio.create_task(runner.run(Parent, PARENT_INPUT, group_id="queued"))  # it waits for its child
    async with asyncio.timeout(10):
        while not await db.list_jobs(group_id="queued"):  # no worker yet
            await asyncio.sleep(0.01)
    (waiting,) = await db.list_jobs(group_id="queued")
    assert waiting.status == Status.INIT and not parent.done()

    use_model(Scripted(script=[child_done()]), "child")
    worker = JobWorker(db, queue, AgentRunner(db, results=results), jobs=[Child], results=results)
    running = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(10):
            assert (await parent).status == Status.SUCCESS
    finally:
        await worker.stop(grace=1)
        await asyncio.wait_for(running, timeout=5)

    (done,) = await db.list_jobs(group_id="queued")
    assert (done.job_id, done.status) == (waiting.job_id, Status.SUCCESS)


async def test_a_job_that_the_application_runs_itself_is_not_a_job_of_a_group(db):
    runner = runner_with(db, Scripted(script=[echoed()]))
    await runner.run(Echo, ECHO, group_id="mine")

    @job(name="by-hand")
    async def by_hand(ctx: JobContext, input: EchoInput) -> EchoInput:
        return input

    await run_job(runner, by_hand, ECHO)

    assert await db.list_jobs(group_id="mine") == []
