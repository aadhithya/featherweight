<!-- Copied from docs/book/06-bring-your-own-storage/04-a-database.md by scripts/build_skill.py. Edit the original, not this file. -->

# A metadata store

Put the run log in a store that featherweight does not ship.

This is an outline, and the biggest of the four. The metadata stores are `SqliteMetadataStore`, `PostgresMetadataStore` and yours. Most people never need to write one.

1. **Read the schema.** The tables, their columns and constraints are written down in [the schema](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md#the-schema).
2. **Subclass `MetadataStore`** and write its methods. They come in groups: connect and close; create, get and change a job; the compare-and-set steps
   that take, cancel, renew or take over a job; the steps for the one job of a trigger (create or find it, update it while it is not queued, mark it
   queued, and start, take over or fail it only for its current message); finding and failing stuck jobs; the events of a job; the jobs of a group; and the runs (create, mark running, finish, get, list, find one to reuse).
   Records go in and rows come out as Pydantic models, so a wrong type fails when the row is built.
3. **Mind the three hard rules.** An event is written in the same transaction as the status change; a compare-and-set step is one atomic statement, so
   that of a worker and a client exactly one wins; and calls can be concurrent, so they must not share a transaction.
4. **Check it** with the kit. It gives you a fresh, empty and unopened store, opens and closes it itself, and names the rule that you break:

```python
await testing.check_metadata_store(lambda: MyMetadataStore(dsn))
```

## What to notice

- Both ready-made metadata stores pass this same kit. It is the contract, and the schema is the documentation.
- Let your driver's errors out as they are. A worker does not fail a job for them: it gives the job back to run again. `LookupError`, `ValueError` and `JobLost` are
  the answers of the contract, so do not use them for a store that is down ([why](https://github.com/aadhithya/featherweight/blob/main/docs/specs/submitted-jobs.md#nack-gives-the-message-back)).
- If you only need the results somewhere else, you want [a result store](02-a-result-store.md), not a metadata store.

> **Why** a `MetadataStore` is an abstract class with a kit: we cannot know your store, so we say exactly what it must do. See [the metadata store](https://github.com/aadhithya/featherweight/blob/main/docs/specs/persistence.md#the-metadata-store).
