# A schedule that an agent proposes

"Send me the incident digest every weekday morning." An agent turns that into a typed schedule, the person sees when it would run and approves, and plain code saves it. The agent has no tool that creates a schedule,
as with [every action that needs a yes](approving-what-an-agent-proposes.md).

```python
import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import ClassVar

from pydantic import BaseModel

from featherweight import (
    AgentBase,
    AgentInput,
    AgentOutput,
    AgentRunner,
    Gemini,
    JobContext,
    ModelSettings,
    SqliteMetadataStore,
    default_db_path,
    job,
)
from featherweight.scheduler import SqliteScheduleStore, next_run


class User(BaseModel):  # your identity
    user_id: str


class Digest(BaseModel):
    topic: str


class Written(BaseModel):
    text: str


@job
async def write_digest(
    ctx: JobContext, input: Digest
) -> Written:  # what is scheduled: your code, not the model's choice
    return Written(text=input.topic)


class Wish(AgentInput):
    text: str


class Proposal(AgentOutput):
    topic: str = ""
    cron: str = ""  # five fields; empty if the wish does not say when


def runs(cron: str, timezone: str, count: int) -> list[datetime]:
    moment, found = datetime.now(UTC), []
    for _ in range(count):
        moment = next_run(cron, timezone, moment)
        found.append(moment)
    return found


class Planner(AgentBase):
    name: str = "schedule_planner"
    description: str = "Turns a wish into a schedule"
    version: str = "0.1.0"
    prompt: str = (
        "Say what the digest is about and when to write it, as a cron expression of five fields. Ask if unsure."
    )
    model: ModelSettings = Gemini()
    input_model: ClassVar[type[AgentInput]] = Wish
    output_model: ClassVar[type[AgentOutput]] = Proposal

    def check_output(self, agent_input, output):  # your limits, in code: a rejected answer is tried again
        if not output.cron:
            return
        times = runs(output.cron, "UTC", 25)  # raises ValueError for what is not a cron expression
        if any(later - earlier < timedelta(hours=1) for earlier, later in zip(times, times[1:])):
            raise ValueError("a digest may run once an hour at most")


PENDING: dict[
    str, tuple[User, Proposal, str]
] = {}  # yours: with the hash, the expiry and the status of the approvals recipe


def propose(user: User, proposal: Proposal, timezone: str) -> str:
    """Keep the proposal and show it. The time zone is the user's, from their profile: not the model's guess."""
    proposal_id = uuid.uuid4().hex
    PENDING[proposal_id] = (user, proposal, timezone)
    return proposal_id


async def approve(store: SqliteScheduleStore, proposal_id: str, approver: User) -> None:
    """Plain code, no model. A proposal is used once: approving it again, even after the schedule was deleted, makes none."""
    user, proposal, timezone = PENDING[proposal_id]  # KeyError: there is none, or it was used
    if approver != user:
        raise PermissionError("not your proposal")
    del PENDING[proposal_id]  # used, before anything is awaited: two clicks at once make one schedule
    try:
        await store.save(
            proposal_id,
            write_digest,
            Digest(topic=proposal.topic),
            cron=proposal.cron,
            timezone=timezone,
            identity=user,
        )
    except BaseException:  # nothing was saved: the person may try again
        PENDING[proposal_id] = (user, proposal, timezone)
        raise


async def main() -> None:
    user = User(user_id="u1")
    async with SqliteMetadataStore(default_db_path()) as metadata_store, AgentRunner(metadata_store) as runner:
        result = await runner.run(Planner, Wish(text="the incident digest every weekday at 8"))
    if not result.output or not result.output.cron:
        print("no schedule:", result.error or result.output.open_questions)
        return

    proposal_id = propose(user, result.output, "Europe/London")
    print(
        "proposed",
        result.output.cron,
        "next:",
        [t.strftime("%a %H:%M") for t in runs(result.output.cron, "Europe/London", 3)],
    )

    async with SqliteScheduleStore(default_db_path(), jobs=[write_digest], identity_type=User) as store:
        await approve(store, proposal_id, user)  # when the person says yes
        try:
            await approve(store, proposal_id, user)  # a second click
        except KeyError:
            print("already used")
        print("schedules:", len(await store.list()))
    # a Scheduler on this store, and a worker with `write_digest`, take it from here


if __name__ == "__main__":
    asyncio.run(main())
```

- **The model chooses little:** a topic and a time. Which job runs, whose it is and the time zone come from your code.
- **Your limits are in code.** Each run can cost money, so refuse what runs too often, and cap how many schedules a user may have.
- **A proposal is used once.** Saving the same id again would change nothing, but after the person deletes the schedule a second approval would make it again: so the approval marks the proposal as used, as [the approvals recipe](approving-what-an-agent-proposes.md) does.
- **Show the next runs,** not the cron expression: people read times.
- The user who approves is the identity of every run, and a tool of the job checks what they may do [at the time it runs](a-tool-that-gets-a-token-for-its-identity.md).
