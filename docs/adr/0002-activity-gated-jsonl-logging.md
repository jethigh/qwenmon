# 0002. Activity-gated JSONL logging instead of unconditional sampling or SQLite

- **Date:** 2026-12-13
- **Status:** Accepted

## Context
The daemon runs continuously alongside benchmarking sessions, but most wall-clock time is idle (no generation happening). Writing every tick produces large logs dominated by idle rows; a database was considered for queryability.

## Decision
Samples are sampled every tick but only written to the append-only JSONL log when the activity gate fires: GPU utilization is non-zero or LLM metrics changed since the previous scrape.

## Alternatives Considered
- **Unconditional logging:** rejected — log volume dominated by idle ticks, obscuring benchmark-relevant windows.
- **SQLite:** rejected — schema and concurrency overhead not justified for a single-writer, single-reader monitoring log.

## Consequences
- **Positive:** Compact logs focused on active periods; trivial to append and load into pandas later; no schema migrations.
- **Negative / Trade-offs:** Timestamps in the log are non-uniform with intentional idle gaps; consumers must not assume a constant sampling cadence and must handle gaps when computing rates.