# Architecture

## System Overview
`qwenmon` is a standalone Python polling daemon (entry point `python -m qwenmon`) that monitors a local LLM workstation: an AMD RX 7700 XT (ROCm) running Qwen4 via llama-server. It samples hardware stats from sysfs/`procfs` and LLM throughput from the llama-server `--metrics` Prometheus endpoint on a fixed interval, logging activity-gated samples as JSONL. Runtime: single long-running process; the daemon core is stdlib-only, plus an optional Textual-based TUI (`python -m qwenmon.tui`, install extra `qwenmon[tui]`, ADR 0003).

## Module Boundaries
| Module / Path | Responsibility | Owns Data / State | Allowed Dependencies |
|---|---|---|---|
| `src/qwenmon/config.py` | Parse CLI args and env vars: `--metrics-url` (default `http://localhost:8080/metrics`), `--interval` (default 1s), `--output` (JSONL path), `--gpu-path` (default `/sys/class/drm/card1/device`) | none | stdlib |
| `src/qwenmon/hardware.py` | Read GPU: `gpu_busy_percent`, `mem_info_vram_used`/`mem_info_vram_total`, hwmon `temp1_input`, `fan1_input` (RPM; percent derived vs max). Read system: `/proc/stat` (CPU %), `/proc/meminfo`. All paths injectable for tests | none | stdlib |
| `src/qwenmon/metrics.py` | Scrape llama-server `/metrics` via `urllib`, parse Prometheus text format, compute per-interval deltas. Rate precedence: time-accumulator-normalized (server's `*_seconds_total` deltas — true phase averages on bulk-flush builds), then positive server gauges, then counter-Δ ÷ wall-time. Also extracts `requests_processing` (busy signal: 0 idle, ≥1 in-flight, absent → `None`) | previous-scrape snapshot (for deltas) | stdlib |
| `src/qwenmon/sampler.py` | Per-tick orchestration: collect hardware + metrics, assemble sample record. `collect()` applies the activity gate (GPU busy OR metrics delta non-zero) for logging; `collect_sample()` is the ungated collection path used by the TUI | none | `hardware`, `metrics`, `config` |
| `src/qwenmon/log_writer.py` | Append one JSON line per recorded sample (UTC ISO-8601 timestamp); flush on close | output file handle | stdlib |
| `src/qwenmon/__main__.py` | Main loop at fixed interval; SIGINT/SIGTERM → clean shutdown and final flush | loop state | all modules |
| `src/qwenmon/tui.py` | Live read-only dashboard (`python -m qwenmon.tui`): one background worker polls `collect_sample()` each interval; two-panel layout with 60 s in-memory sparklines, `working…` placeholder while the server is busy but counters are unflushed, status `ok · busy (N)` / `ok · idle` / `unreachable`. Never writes the JSONL log | in-memory display history (bounded deques) | textual (only module importing it) + all data modules |
| `tests/` | Mirrors `src/qwenmon/`; fixture-driven fake sysfs/proc/metrics data | none | pytest |

## Core Data Flows
- **Sampling loop:** `__main__` timer tick → `sampler.collect()` → `hardware.read_all()` + `metrics.read_delta()` → activity gate → `log_writer.append(record)`.
- **LLM throughput:** llama-server (`--metrics` enabled) → HTTP GET → Prometheus text parse → delta vs previous scrape → `tokens_per_second` fields in the sample record. On bulk-flush llama-server builds the counters only move at task completion; rates are then derived from the server's time-accumulator deltas (phase averages), and the TUI shows `working…` while `requests_processing > 0` but no rate has flushed yet.
- **TUI live view:** `python -m qwenmon.tui` → own `Sampler.collect_sample()` (ungated) at fixed interval → in-memory widgets. Display-only: never writes the JSONL log and never feeds the activity gate; running alongside the daemon is safe (read-only sources, per-process metrics client).
- **Shutdown:** SIGINT/SIGTERM → stop loop → flush and close log → exit 0.

## External Integrations & Infrastructure
- **llama-server Prometheus endpoint (`/metrics`):** read-only HTTP GET each tick. Failure behavior: record `null` metrics fields for that tick; never crash the loop. Requires the server to be started with `--metrics`.
- **sysfs/procfs (read-only):** amdgpu device nodes under `/sys/class/drm/card*/device/` and `/proc/stat`, `/proc/meminfo`. Failure behavior: unreadable nodes yield `null` fields; missing hwmon nodes degrade gracefully (e.g., no fan data).
- **JSONL output file:** append-only, one self-describing JSON object per line. Never rewritten in place.

## Key Invariants
- Daemon runtime dependencies are stdlib-only (ADR 0001); the optional `tui` extra may depend on Textual and only `src/qwenmon/tui.py` may import it (ADR 0003 supersedes ADR 0001's scope). Adding any other third-party runtime package requires an ADR supersession and explicit approval.
- Every recorded field is an interval delta or instantaneous reading with units in the key name (`_celsius`, `_rpm`, `_percent`, `_bytes`, `tokens_per_second`); timestamps are UTC ISO-8601.
- No source failure may terminate the monitoring loop; degraded samples carry `null` fields.
- The activity gate writes a line only when GPU is busy or LLM metrics changed; idle gaps in the log are intentional (ADR 0002). The gate is unchanged by the busy signal: `requests_processing` feeds display only, never gating.
- Fan percent is derived from RPM against the card's max RPM; it is not read directly from hardware.
- The JSONL log is append-only and grows only additively (new keys are appended; old lines are never rewritten). Current sample record: 16 keys including `requests_processing`.
- The TUI is display-only: it never writes to the log and degrades every unreadable source to `n/a` without crashing.
- Tests never touch live `/sys`, `/proc`, or the network; all sources are injected paths/callables.