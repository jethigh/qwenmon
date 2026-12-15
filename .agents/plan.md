# Plan: Replace VRAM and RAM sparklines with block bars

## Goal
In the TUI, the VRAM and RAM rows currently show a numeric readout plus a
60-sample `Sparkline` graph. Replace those two graphs with the old-style
Unicode block bar (`█████░░░░░`) rendered live on the readout line itself,
matching the style util/VRAM previously used (helper was removed two plans
ago; it is reintroduced for these two rows only):

- `VRAM   ██████░░░░  4.2 GiB/12.0 GiB`  (bar = used/total percent)
- `RAM    ██████░░░░  7.8 GiB/23.5 GiB`  (bar = used/total percent, same
  derived percent the sparkline plotted)

The GPU util sparkline, all llama-server sparklines, and the CPU sparkline
stay unchanged.

## Non-goals
- No changes to util (keeps its sparkline), tokens/prompt sparklines, CPU
  sparkline, swap, temp, or fan rows.
- No changes to sampling (`_ratio_percent` stays in tui.py for display only),
  logging, config, or dependencies.
- `_HISTORY_WINDOW`, `_sparkline_row`, CSS untouched.

## Impacted files
- `src/qwenmon/tui.py`
  - Re-add constants `_BAR_WIDTH = 10`, `_BAR_FILLED = "█"`, `_BAR_EMPTY = "░"`
    and the `_bar(percent)` helper (clamped 0-100, `None` → `n/a`) — same
    implementation as before the removal.
  - `compose()`: remove the `spark-vram` and `spark-ram` sparkline rows.
  - `__init__`: remove `_vram_history` and `_ram_history` deques.
  - `_append_history()`: remove both history appends and both publish lines;
    update docstring (four sparklines remain).
  - `_refresh_display()`: `"vram"` line becomes
    `f"VRAM   {_bar(_ratio_percent(vram_used_bytes, vram_total_bytes))}  {used}/{total}"`;
    `"ram"` line becomes
    `f"RAM    {_bar(ram_percent)}  {used}/{total}"` (align label with 4-space
    pad like `VRAM   `/`util   `; keep existing used/total text identical).
  - Class/module docstrings: sparkline enumeration drops "VRAM %, RAM %".
- `tests/test_tui.py`
  - `test_layout_structure`: `spark-vram` asserted absent now (no `#gpu-panel
    #spark-vram`); add absence assertions for `#spark-ram` too (system panel
    keeps only `spark-cpu`).
  - `test_dashboard_renders_all_fields`: assert `█` appears in `vram` and
    `ram` line text; keep byte assertions (`4.2 GiB`, `12.0 GiB`, `7.8 GiB`,
    `23.5 GiB`).
  - `test_sparklines_present_and_grow`, `test_sparklines_cap_at_history_window`,
    `test_sparklines_skip_none_values`: widget sets drop vram/ram (six →
    four: tokens, prompt, util, cpu); remove VRAM/RAM-specific feed values,
    assertions, and None-gap ordering checks for VRAM; indices shift.
  - `test_sparkline_derived_percent_values`: becomes CPU-passthrough-only or
    is replaced by a bar test — preferred: add a small unit test for `_bar`
    (clamping, `None` → `n/a`, exact fill widths) and keep a CPU assertion
    test.
  - `test_all_none_sample_renders_na` unchanged (`vram`/`ram` still render
    `n/a` via the helpers).
- No other modules touched. `docs/architecture.md` stays accurate (generic
  "60 s in-memory sparklines" phrasing).

## Ask-first items
None. No dependencies, no ADR conflicts (ADR 0003 holds; TUI display-only).

## Steps
- [x] Step 1: Swap VRAM/RAM sparklines for block bars (implementation + tests) — built by general build agent, verified green
  - Files: `src/qwenmon/tui.py`, `tests/test_tui.py`
  - Contract: `#spark-vram`/`#spark-ram` widgets and their deques are gone;
    `vram`/`ram` Static lines render `label  <bar>  <used>/<total>` with a
    10-cell clamped bar of the derived used/total percent; `None` inputs
    still render `n/a`; four sparklines remain.
  - Tests: updated as listed above; no weakened assertions, no skips.
  - Edge cases: VRAM totals missing/zero → bar cell `n/a`; percent >100 or
    <0 clamps; RAM derived from total−available (existing `_mem_used_bytes`).

## Verification (from AGENTS.md, run from repo root)
```
uv run ruff format --check . && uv run ruff check .
uv run pyright
uv run pytest tests/test_tui.py
uv run pytest
```