"""Chapter 5-7: one job for one event, however often the event is reported."""

from digest import Reports, summarise_all

from featherweight import JobAlreadyExists, JobClient, Trigger


async def once(client: JobClient, reports: Reports, trigger: Trigger) -> str:
    try:
        return await client.trigger(summarise_all, reports, trigger=trigger)
    except JobAlreadyExists as exists:  # reported before: nothing is sent
        return exists.job_id
