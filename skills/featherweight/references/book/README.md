<!-- Copied from docs/book/README.md by scripts/build_skill.py. Edit the original, not this file. -->

# The featherweight book

[![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)

Build something with featherweight, step by step. A short chapter at a time, you grow one small project, an incident report assistant, from
a single typed agent to a chat and a pipeline on workers. Read it in order, or jump in through [the map](00-start-here/02-the-map.md).

New to featherweight? Start with [what it is](00-start-here/01-what-it-is.md). Writing a chapter? See [the style](https://github.com/aadhithya/featherweight/blob/main/docs/book/STYLE.md).

## Contents

<!-- toc -->

### Part 0: Start here

1. [What featherweight is](00-start-here/01-what-it-is.md)
2. [The map](00-start-here/02-the-map.md)
3. [The philosophy](00-start-here/03-philosophy.md)
4. [How to read this book](00-start-here/04-how-to-read.md)

### Part 1: Your first agent

1. [Install and set up](01-your-first-agent/01-install-and-set-up.md)
2. [A typed agent](01-your-first-agent/02-a-typed-agent.md)
3. [Running it](01-your-first-agent/03-running-it.md)
4. [What happened](01-your-first-agent/04-what-happened.md)
5. [Failures and check_output](01-your-first-agent/05-failures-and-check-output.md)
6. [Choosing a model](01-your-first-agent/06-choosing-a-model.md)

### Part 2: Abilities

1. [Tools](02-abilities/01-tools.md)
2. [MCP](02-abilities/02-mcp.md)
3. [Skills](02-abilities/03-skills.md)
4. [Sub-agents](02-abilities/04-sub-agents.md)

### Part 3: Jobs and pipelines

1. [What a job is](03-jobs-and-pipelines/01-what-a-job-is.md)
2. [Status and events](03-jobs-and-pipelines/02-status-and-events.md)
3. [Results and the result store](03-jobs-and-pipelines/03-results-and-the-result-store.md)
4. [Resume](03-jobs-and-pipelines/04-resume.md)

### Part 4: Chat

1. [A streaming agent](04-chat/01-a-streaming-agent.md)
2. [In the browser](04-chat/02-in-the-browser.md)
3. [Stopping and the conversation](04-chat/03-stopping-and-the-conversation.md)
4. [Attaching a file](04-chat/04-attaching-a-file.md)

### Part 5: In production

1. [Submit and a worker](05-in-production/01-submit-and-a-worker.md)
2. [Several workers](05-in-production/02-several-workers.md)
3. [Background jobs](05-in-production/03-background-jobs.md)
4. [Observability](05-in-production/04-observability.md)
5. [Who is asking](05-in-production/05-who-is-asking.md)
6. [Approvals](05-in-production/06-approvals.md)
7. [Events and schedules](05-in-production/07-events-and-schedules.md)

### Part 6: Bring your own storage

1. [Postgres](06-bring-your-own-storage/01-postgres.md)
2. [A result store](06-bring-your-own-storage/02-a-result-store.md)
3. [A job queue](06-bring-your-own-storage/03-a-job-queue.md)
4. [A metadata store](06-bring-your-own-storage/04-a-database.md)
5. [An observer](06-bring-your-own-storage/05-an-observer.md)

### Part 7: Reference

1. [The guides](07-reference/01-the-guides.md)
2. [The specs](07-reference/02-the-specs.md)
3. [The glossary](07-reference/03-the-glossary.md)
4. [The finished project](07-reference/04-the-finished-project.md)

<!-- /toc -->

## Beside the book

- [The guides](https://github.com/aadhithya/featherweight/blob/main/docs/README.md#guides): one page per feature, for looking things up.
- [The specs](https://github.com/aadhithya/featherweight/blob/main/docs/specs/README.md): what each part promises, what was decided and why.
- [The examples](https://github.com/aadhithya/featherweight/blob/main/examples/README.md): code you can run.
