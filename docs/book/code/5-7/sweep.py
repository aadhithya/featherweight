"""Chapter 5-7: a sweep for the jobs that nothing will finish. Run it on a schedule of its own."""

from datetime import timedelta

from digest import Reports
from once import once

from featherweight import JobClient


async def sweep(client: JobClient, reports: Reports, older_than: timedelta = timedelta(minutes=10)) -> None:
    stuck = await client.list_stuck(older_than=older_than)
    for found in stuck:
        if found.can_trigger_again and found.trigger:  # never queued: send the same job again, with your input
            await once(client, reports, found.trigger)
    failed = await client.fail_stuck([found for found in stuck if not found.can_trigger_again])
    print("stuck:", len(stuck), "failed:", len(failed))
