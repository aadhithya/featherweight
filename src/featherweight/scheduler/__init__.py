"""Jobs on a schedule, over `JobClient.trigger` (docs/specs/scheduler.md). Needs the `scheduler` extra:
`pip install 'featherweight[scheduler]'`.

    from featherweight.scheduler import Scheduler, SqliteScheduleStore

    async with SqliteScheduleStore("schedules.db", jobs=[TriageMail]) as store:
        await store.save("morning-triage", TriageMail, Mailbox(), cron="0 8 * * *", timezone="Europe/London")
        await Scheduler(store, JobClient(metadata_store, queue)).run()

Schedules may live in a table of your own: implement `ScheduleStore`. Nothing else in featherweight imports this package.
"""

from featherweight.scheduler.core import DueSchedule, Scheduler, ScheduleStore
from featherweight.scheduler.postgres import PostgresScheduleStore
from featherweight.scheduler.sqlite import SqliteScheduleStore
from featherweight.scheduler.stored import ScheduleRow
from featherweight.scheduler.timing import Every, next_run

__all__ = [
    "DueSchedule",
    "Every",
    "PostgresScheduleStore",
    "ScheduleRow",
    "ScheduleStore",
    "Scheduler",
    "SqliteScheduleStore",
    "next_run",
]
