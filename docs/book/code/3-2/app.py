"""Chapter 3-2: a job has a status and events, and its runs are in the run log."""

import asyncio
from pathlib import Path

from incident import IncidentSummariser, Report, Summary
from pydantic import BaseModel

from featherweight import AgentRunner, JobContext, SqliteMetadataStore, default_db_path, job, run_job


class Reports(BaseModel):
    paths: list[str]


class Digest(BaseModel):
    summaries: list[Summary]


@job  # a class made from this function: a name, a version, a typed input and output
async def summarise_all(ctx: JobContext, input: Reports) -> Digest:
    reports = [Report(text=Path(path).read_text()) for path in input.paths]
    results = await ctx.run_many(IncidentSummariser, reports)
    failed = [path for path, result in zip(input.paths, results, strict=True) if result.output is None]
    if failed:  # a digest with gaps would look complete: fail, and say which reports
        raise RuntimeError(f"Could not summarise: {', '.join(failed)}")
    return Digest(summaries=[r.output for r in results if r.output])


async def main() -> None:
    paths = sorted(str(p) for p in Path("reports").glob("*.txt"))
    async with SqliteMetadataStore(default_db_path()) as metadata_store:
        outcome = await run_job(AgentRunner(metadata_store), summarise_all, Reports(paths=paths))
        job_row = await metadata_store.get_job(outcome.job_id)
        assert job_row  # the job is there
        print("job:", job_row.name, job_row.status.value, f"version {job_row.job_version}")
        print("events:", [event.type for event in await metadata_store.list_job_events(outcome.job_id)])
        for attempt in await metadata_store.list_attempts(
            job_id=outcome.job_id
        ):  # one row for each attempt of each run
            print(
                f"  {attempt.agent_name} attempt {attempt.attempt}: {attempt.status.value}, tokens={attempt.input_tokens}+{attempt.output_tokens}"
            )


if __name__ == "__main__":
    asyncio.run(main())
