"""Chapter 5-7: a sweep for the jobs that no worker is working on. Run it on a schedule of its own."""

from datetime import timedelta

from digest import Reports, summarise_all
from once import once

from featherweight import JobClient


async def sweep(client: JobClient, inputs: dict[str, Reports], older_than: timedelta = timedelta(minutes=10)) -> None:
    """`inputs` is what your app kept, by the `source` of the event: featherweight keeps none, so only you can send a job again."""
    stuck = await client.list_stuck(older_than=older_than)
    to_fail, unknown = [], []
    for found in stuck:
        if found.can_trigger_again and found.trigger:  # never queued
            if (
                found.trigger.source == "schedule"
            ):  # a schedule's: its scheduler sends it again, with the input it saved
                continue
            reports = inputs.get(found.trigger.source) if found.name == summarise_all.name else None
            if reports is None:  # not a job and an event that you know: say so, and leave it
                unknown.append(found.job_id)
            else:
                await once(client, reports, found.trigger)  # the same job, with your input
        else:
            to_fail.append(found)
    failed = await client.fail_stuck(to_fail)
    print("stuck:", len(stuck), "failed:", len(failed))
    if unknown:
        print("no input for:", ", ".join(unknown))
