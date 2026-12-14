# Project Rules

## Commands
Run these exact commands from the repository root to verify work:
- Install: `uv sync`
- Dev: `uv run python -m qwenmon`
- Format & Lint: `uv run ruff format --check . && uv run ruff check .`
- Typecheck: `uv run pyright`
- Test (all): `uv run pytest`
- Test (single file): `uv run pytest tests/path/to/test_file.py`

## Project & Stack
- **Purpose:** `qwenmon` is a stdlib-only polling daemon that samples GPU/system stats (utilization, VRAM, temps, fan RPM/percent, CPU, RAM) every second from sysfs/`/proc` and LLM throughput (tokens/sec, latency) from a llama-server `--metrics` Prometheus endpoint, appending activity-gated samples to a JSONL log.
- **Stack (with versions):** Python 3.12, uv, pytest, ruff, pyright. Daemon runtime is stdlib-only (`urllib` for HTTP, no requests); the optional `qwenmon[tui]` extra depends on Textual and only `tui.py` may import it (ADR 0003).
- **Structure:**
  - `src/qwenmon/` — monitoring daemon: `config.py` (CLI/env), `hardware.py` (sysfs + `/proc` readers), `metrics.py` (Prometheus scrape + deltas), `sampler.py` (orchestration + activity gate), `log_writer.py` (JSONL append), `__main__.py` (loop + signal handling), `tui.py` (live read-only dashboard, `python -m qwenmon.tui`; never writes the log)
  - `tests/` — mirrors `src/qwenmon/`; fake sysfs/proc/metrics fixtures, no real hardware required
  - `docs/architecture.md` — Module boundaries, data flow, external integrations
  - `docs/adr/` — Architectural Decision Records (immutable)

## Testing & Code Style
- **Test convention:** pytest; mirror `src/` paths as `test_*.py`; shared fixtures in `tests/conftest.py`. Hardware/metrics sources are injected as paths/callables so tests run against fixture data, never live `/sys` or HTTP.
- **Gotchas / Non-obvious rules:**
  - All timestamps are UTC ISO-8601; CPU util and tokens/sec are interval deltas computed from previous samples, never raw kernel counters. On bulk-flush llama-server builds the token counters only move at task completion — LLM rates prefer the server's time-accumulator deltas (`*_seconds_total`), then positive gauges, then wall-time; `requests_processing` is a display-only busy signal and must never feed the activity gate (ADR 0002).
  - A missing or failing source (metrics endpoint down, unreadable sysfs node) must produce `null` fields in the record, never an exception that kills the loop.
  - Fan percent is derived: `fan1_input` RPM relative to the card's known max RPM; amdgpu exposes RPM directly but not percent.
  - The log is append-only JSONL; never rewrite or reformat existing lines.

## Project Context & ADRs
Links below are not auto-loaded — read them explicitly when relevant:
- Read [docs/architecture.md](docs/architecture.md) before adding a new module, integration, or changing data flow.
- Check filenames in `docs/adr/` before altering core architecture, auth, storage, or dependencies; read matching ADRs.
- After a structural change, new integration, or significant trade-off, flag whether docs/ADRs may be out of date and offer to run the `sync-docs` skill ([.agents/skills/sync-docs/SKILL.md](.agents/skills/sync-docs/SKILL.md)) once the code diff is approved. Never edit past ADRs; supersede them instead.
- Do not document file trees, line-by-line summaries, or rules already enforced by linters/formatters.

## Git Workflow
- Branches: `feat/<slug>`, `fix/<slug>`, `chore/<slug>`
- Commits: Conventional Commits — `feat(scope): short summary`

## Boundaries & Verification
- **Plan first:** Before editing more than 3 files, changing public interfaces, or altering data models, present a concise plan and wait for approval.
- **Always do:** Run format check, lint, typecheck, and targeted tests after edits; keep diffs focused on the requested task; report the exact commands run and their actual outcomes.
- **Ask first:** Adding or upgrading dependencies (the runtime must stay stdlib-only per ADR 0001), changing CI/CD workflows, running destructive shell commands, or contradicting an accepted ADR.
- **Never do:** Read, print, or commit secrets or `.env*` files; edit generated directories; skip, disable, or weaken failing tests or linter rules (`# noqa`, `# type: ignore`) without explicit approval.