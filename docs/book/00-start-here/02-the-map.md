<!-- nav:top -->
[Book](../README.md) › [Part 0: Start here](../README.md#part-0-start-here) › The map  [![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)
<!-- /nav:top -->

# The map

How the parts fit. Each box is a chapter, or a few.

```mermaid
flowchart TD
    agent["Agent: a typed class"] -->|run by| runner["AgentRunner"]
    runner -->|calls| model["A model: Gemini, Claude, OpenAI"]
    runner -->|uses| abilities["Tools, MCP servers, skills, sub-agents"]
    runner -->|records metadata in| metadata_store[("MetadataStore: the run log")]
    job["Job: a typed class that runs agents"] -->|run here by| runjob["run_job"]
    job -->|submitted by| client["JobClient"]
    client -->|message| queue[("JobQueue")]
    scheduler["Scheduler: when a schedule is due"] -->|triggers with| client
    schedules[("ScheduleStore")] --> scheduler
    queue --> worker["JobWorker"]
    runjob --> runner
    worker --> runner
    runner -->|result| store[("ResultStore: yours")]
    runner -.->|events| observers["Observers: OpenTelemetry"]
```

- **An agent** is a typed class. **The runner** runs it, against a model, with its abilities, and records metadata about every attempt
  in **the metadata store**: the run log.
- **A job** is a typed class that runs agents. `run_job` runs it in your process. A client submits it to **a queue**, and **a worker**
  runs it elsewhere. The same job, the same record, in both places.
- **An event or a schedule can start a job.** Your handler calls `trigger` for what happens, and **a scheduler** calls it for what is due.
- **Results** go to **a result store that you own**. The run log keeps no data. (A schedule store keeps the input and the identity of each schedule, and it too is one that you choose.)
- **Observers** receive what happens, and send it where you want: OpenTelemetry is the one we ship.
- **What ships, and what is yours.** Model providers: `Gemini`, `Gemma`, `Claude`, `OpenAI`. Metadata stores: sqlite and Postgres. Result stores and queues: sqlite. Schedule stores: sqlite and Postgres. Observers: OpenTelemetry.
  MCP servers: stdio and HTTP. Chat protocols: AG-UI and the Vercel AI SDK. For metadata stores, result stores, queues, schedule stores, observers and providers, yours is a class you write: [Part 6](../06-bring-your-own-storage/01-postgres.md).

## I want to...

| I want to | Go to |
|---|---|
| Write an agent whose output I can trust | [A typed agent](../01-your-first-agent/02-a-typed-agent.md), [Failures and check_output](../01-your-first-agent/05-failures-and-check-output.md) |
| Give it tools, MCP servers or skills | [Tools](../02-abilities/01-tools.md), [MCP](../02-abilities/02-mcp.md), [Skills](../02-abilities/03-skills.md) |
| Run it over many inputs, and recover from a failure | [What a job is](../03-jobs-and-pipelines/01-what-a-job-is.md), [Resume](../03-jobs-and-pipelines/04-resume.md) |
| Build a chat | [A streaming agent](../04-chat/01-a-streaming-agent.md), [In the browser](../04-chat/02-in-the-browser.md) |
| Attach a file to a chat message | [Attaching a file](../04-chat/04-attaching-a-file.md) |
| Run it somewhere else, on several workers | [Submit and a worker](../05-in-production/01-submit-and-a-worker.md), [Several workers](../05-in-production/02-several-workers.md) |
| Start a job when something happens, or on a schedule | [Events and schedules](../05-in-production/07-events-and-schedules.md) |
| Let an agent start another and go on | [Background jobs](../05-in-production/03-background-jobs.md) |
| See what it did | [What happened](../01-your-first-agent/04-what-happened.md), [Observability](../05-in-production/04-observability.md) |
| Use my own metadata store, queue or result store | [Bring your own storage](../06-bring-your-own-storage/01-postgres.md) |
| Look up an exact rule | [The guides](../07-reference/01-the-guides.md), [the specs](../07-reference/02-the-specs.md) |

<!-- nav:bottom -->
---

[← What featherweight is](01-what-it-is.md) · [Part 0: Start here](../README.md#part-0-start-here) · [The philosophy →](03-philosophy.md)
<!-- /nav:bottom -->
