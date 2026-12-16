# 0004. /slots polling replaces Prometheus /metrics scraping

- **Date:** 2026-12-16
- **Status:** Accepted

## Context
On this llama-server build (b13230, probe-verified 2026-12-15) the `/metrics` token counters AND busy-time accumulators flush only at phase completion: mid-generation ticks saw frozen data, so no true live rate existed and the TUI needed a `working…` placeholder until a flush landed. The `/slots` endpoint serves live per-slot state — `n_decoded` increments and `n_remain` counts down on every poll while a request is in flight — making mid-generation rates, prefill progress, and busy→idle completion edges observable at poll granularity.

## Decision
Poll `/slots` every tick as the sole LLM throughput source (new `llm.py`, `metrics.py` deleted); keep `/v1/models` for the model name and add a one-shot `/props` fetch for metadata (alias, quant, build, total slots, n_ctx). Completed requests are finalized at busy→idle edges and appended, ungated, to a separate `qwenmon-requests.jsonl`. ADR 0002's gate rule carries over verbatim with the new signal: `busy_slots` is display-only and never feeds the activity gate.

## Alternatives Considered
- **Keep /metrics with accumulator precedence:** rejected — bulk-flush builds make mid-generation rates unobservable; the precedence chain existed only to paper over frozen gauges/counters.
- **Poll both endpoints and merge:** rejected — two sources with different flush semantics double the failure surface and the rate-derivation rules for no added signal.

## Consequences
- **Positive:** True live rates from tick granularity onward; busy/phase known on the first tick (no more "unreachable/unflushed until tick 2" caveat); per-request summaries with prefill/decode breakdown in their own append-only file; per-slot granularity in both JSONL and TUI.
- **Negative / Trade-offs:** Speculative-decoding / draft-acceptance stats are lost (they exist only on `/metrics`); rate granularity equals the poll interval; prompt size derived from `n_prompt_tokens` (a live context-size misnomer) minus decoded tokens is approximate (±few chat-template tokens); JSONL consumers see two field generations — old lines keep `requests_processing`, new lines carry `busy_slots`, `llm_phase`, `cached_tokens_delta`, and a nested `slots` array (19 keys total), and old lines are never rewritten (append-only invariant).