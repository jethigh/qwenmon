# 0003. TUI dashboard as an optional Textual extra (supersedes 0001's dependency stance)

- **Date:** 2026-12-14
- **Status:** Accepted
- **Supersedes:** 0001 (dependency stance only — 0001's sysfs/procfs scraping decisions remain in force)

## Context
`qwenmon` needs a live terminal dashboard (`python -m qwenmon.tui`) showing GPU/system stats and llama-server throughput in real time. ADR 0001 mandated zero third-party runtime dependencies for the daemon. A stdlib-only TUI was possible (`curses`, or raw ANSI escape sequences), but both shift significant complexity onto us, and the daemon's own runtime characteristics (fixed-interval polling, JSONL output) are unrelated to the UI.

## Decision
The daemon core — every module except `src/qwenmon/tui.py` — remains stdlib-only per ADR 0001. The TUI ships as an **optional dependency extra**: `qwenmon[tui]` depends on `textual>=8.2,<9` (MIT, actively maintained, built-in headless test harness). Textual is additionally declared in the `dev` dependency group so `uv sync` + `uv run pytest` exercise the TUI out of the box. The base install (`pip install qwenmon`) and the daemon runtime pull in zero third-party packages; no daemon-core module may import Textual.

## Alternatives Considered
- **`curses` (stdlib):** Unix-only binding, stateful terminal handling, and awkward deterministic testing without a pty harness. Rejected.
- **Raw ANSI escape sequences (stdlib):** feasible and injectable, but requires hand-rolled layout, diff rendering, resize handling, and input parsing — reimplementing a framework for one dashboard. Rejected.
- **`rich` alone:** rendering library without an app loop, layout engine, or widget/testing framework. Rejected.

## Consequences
- **Positive:** Polished dashboard with modest code; Textual's pilot enables headless UI tests (no real terminal in CI); the base wheel stays dependency-free; the daemon and its activity-gated logging are untouched.
- **Negative / Trade-offs:** TUI users must install the extra (`pip install qwenmon[tui]`); Textual enters the lockfile and dev environment; ADR 0001's "zero third-party dependencies" wording is now scoped to the daemon core — future changes must not leak Textual imports into core modules, and the TUI must never write to the JSONL log (ADR 0002 governs logging).
