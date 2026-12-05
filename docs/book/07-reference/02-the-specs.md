<!-- nav:top -->
[Book](../README.md) › [Part 7: Reference](../README.md#part-7-reference) › The specs  [![docs for](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Faadhithya%2Ffeatherweight%2Fmain%2Fpyproject.toml&query=%24.project.version&label=docs%20for&color=blue)](https://pypi.org/project/featherweight/)
<!-- /nav:top -->

# The specs

Know when to read a spec.

A spec says **exactly what a part does, why it was decided that way, and what is left out**. The book teaches you to build, a guide shows how to use a
feature, and a spec is for relying on it, changing it, or finding out why it behaves as it does. If a guide and a spec disagree, the spec and the code are right.

There is one spec for each part: agents, the runner, models, tools, skills, identity, approvals, configuration, streaming, attachments, the run log, jobs, submitted jobs, the scheduler, background jobs and observers; [MCP tools](../../specs/mcp-tools.md) and [tool discovery](../../specs/tool-discovery.md) have their own, and [the units](../../specs/units.md) says what a run, an attempt and an execution are. [The index](../../specs/README.md) lists them.

**Where things belong.** A change goes in the spec of the thing it changes, and not in the spec of whatever work happened to touch it. Each fact is written once,
in the spec that owns it, and the others link to it. [The table of who owns what](../../specs/README.md#where-things-belong) is the rule.

| You ask... | Read |
|---|---|
| Why does a failed job not retry? What happens when a worker dies? | [Submitted jobs](../../specs/submitted-jobs.md) |
| When does a schedule run, and what happens to a missed run? | [Scheduler](../../specs/scheduler.md) |
| What exactly is stored, and what never is? | [Persistence](../../specs/persistence.md) |
| What is in a span, and which attribute names are used? | [Observers and OpenTelemetry](../../specs/observability.md) |
| How does the runner retry, limit and launch agents? | [The agent runner](../../specs/runner.md) |
| Who is a run for, and what does featherweight do and not do with that? | [Identity](../../specs/identity.md) |
| Which environment variables are there, and which settings can I pass in code? | [Configuration](../../specs/configuration.md) |

> **Why** the book does not restate them: a fact written twice is soon written two ways.

<!-- nav:bottom -->
---

[← The guides](01-the-guides.md) · [Part 7: Reference](../README.md#part-7-reference) · [The glossary →](03-the-glossary.md)
<!-- /nav:bottom -->
