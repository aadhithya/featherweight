"""Many runs at once against one MetadataStore and one AgentRunner. LLM is mocked."""

import asyncio

from fakes import Echo, EchoInput, Reactive, respond, runner_with

from featherweight.fingerprint import input_hash, output_hash
from featherweight.jobs import JobContext
from featherweight.models import Status


async def test_many_concurrent_runs_do_not_interfere(db):
    model = Reactive(respond=respond, delay_s=0.2)
    runner = runner_with(db, model)
    job_id = await db.create_job("learn")
    texts = [f"ok-{i}" for i in range(25)]

    results = await asyncio.gather(
        *(JobContext(runner=runner, job_id=job_id).run(Echo, EchoInput(text=t)) for t in texts)
    )

    assert model.max_in_flight > 1  # the runs really overlapped
    assert all(r.status == Status.SUCCESS for r in results)
    assert [r.output.echoed for r in results] == texts  # each result belongs to its own input
    assert len({r.attempt_id for r in results}) == 25

    rows = await db.list_attempts(job_id=job_id)
    assert len(rows) == 25
    assert len({r.run_id for r in rows}) == 25
    by_run = {r.attempt_id: r for r in results}
    for row in rows:
        assert row.status == Status.SUCCESS
        result = by_run[row.attempt_id]
        assert row.input_hash == input_hash(EchoInput(text=result.output.echoed))  # no crosstalk between rows
        assert row.output_hash == output_hash(result.output)
        assert row.input_tokens == 5 and row.output_tokens == 7
        assert row.started_at is not None and row.completed_at is not None
