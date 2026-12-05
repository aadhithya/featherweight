"""Chapter 3-4: a resumable job that dies after its summaries, and a second job that resumes it."""

import asyncio
from pathlib import Path

from incident import IncidentSummariser, Report, Summary
from pydantic import BaseModel

from featherweight import AgentRunner, JobContext, SqliteMetadataStore, job, run_job

RANK = {"high": 0, "medium": 1, "low": 2, None: 3}  # most severe first; no severity last


class Reports(BaseModel):
    paths: list[str]
    crash: bool = False  # to show a failure: the job dies after the summaries


class Digest(BaseModel):
    summaries: list[Summary]


@job  # a class made from this function: a name, a version, a typed input and output
async def summarise_all(ctx: JobContext, input: Reports) -> Digest:
    reports = [Report(text=Path(path).read_text()) for path in input.paths]
    results = await ctx.run_many(IncidentSummariser, reports)
    failed = [path for path, result in zip(input.paths, results, strict=True) if result.output is None]
    if failed:  # a digest with gaps would look complete: fail, and say which reports
        raise RuntimeError(f"Could not summarise: {', '.join(failed)}")
    if input.crash:
        raise RuntimeError("simulated crash: the process died after the summaries")
    summaries: list[Summary] = [r.output for r in results if r.output]
    summaries.sort(key=lambda s: RANK[s.severity])  # plain Python, the same each time
    return Digest(summaries=summaries)


async def show(metadata_store, label: str, job_id: str) -> None:
    print(label)
    for attempt in await metadata_store.list_attempts(job_id=job_id):
        print(
            f"  {attempt.status.value:<8} {'reused: no model call' if attempt.reused_from_attempt_id else 'model call'}"
        )


async def main() -> None:
    paths = sorted(str(p) for p in Path("reports").glob("*.txt"))
    async with SqliteMetadataStore(":memory:") as metadata_store:
        runner = AgentRunner(metadata_store)
        # resumable: keep the results of the steps, so that a later job can resume from this one
        first = await run_job(runner, summarise_all, Reports(paths=paths, crash=True), resumable=True)
        print("first:", first.status.value, first.error)
        await show(metadata_store, "first run", first.job_id)
        # a new job: the steps that finished are not run again
        second = await run_job(runner, summarise_all, Reports(paths=paths), resume_from=first.job_id)
        print("second:", second.status.value)
        await show(metadata_store, "second run", second.job_id)


if __name__ == "__main__":
    asyncio.run(main())
