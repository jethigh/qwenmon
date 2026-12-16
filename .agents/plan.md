# Plan: Fan row in the GPU panel gets a bar — `bar  %  RPM` on one line

Requested 2026-12-16. The fan readout currently renders `Fan    1850 RPM · 46.3%`;
the user wants the block-bar style used by VRAM/RAM/Ctx: bar first, then the
percent next to it, then RPM — all on one line.

## Goal
`Fan    ████░░░░░░  46.3%  1850 RPM` — percent-derived block bar (the existing
`_bar` helper), the percent readout, then the RPM readout, one line.

## Non-goals
- No data-source changes: `fan_percent` is still the derived RPM-vs-max value
  from `hardware.py` (ADR-invariant untouched); no new fields.
- No layout/panel changes; GPU panel keeps its single fan line.

## Impacted files
- `src/qwenmon/tui.py` — one row string in `_refresh_display`.
- `tests/test_tui.py` — exact-string coverage for the new fan row.

## Contract
- In `_refresh_display`, the `"fan"` row becomes:
  `f"Fan    {_bar(sample.fan_percent)}  {format_percent(sample.fan_percent)}  "
   f"{_format_int(sample.fan_rpm)} RPM"`
  — same 8-column label spacing and two-space separators as the VRAM row.
  None handling stays per-helper: missing percent → `n/a` bar + `n/a` percent;
  missing RPM → `n/a`. No crash paths change.
- No docstring changes needed beyond nothing (the class docstring doesn't
  describe the fan row's exact format).

## Ask-first items
- None: display-only, no dependencies, no I/O, no ADR impact.

## Steps
- [x] Step 1: Implement the fan bar row + tests (sagredo) — APPROVED 2026-12-16
  - Files: `src/qwenmon/tui.py`, `tests/test_tui.py` only.
  - Tests:
    1. Exact-string assertion for the fan row in the fixed-sample dashboard
       test: `Fan    ████░░░░░░  46.3%  1850 RPM` (46.3% → round(4.63) = 5/10
       filled — compute the exact glyph count from `_bar`'s rounding).
    2. All-None sample: fan row renders `Fan    n/a  n/a  n/a` (extend the
       existing all-None expectations if they exact-match; substring asserts
       `"1850 RPM"` / `"46.3%"` at test lines 239-240 keep passing unchanged).
    3. Partial-None pin: `fan_percent` present but `fan_rpm` None (and vice
       versa) renders the present parts with `n/a` placeholders, no crash.
    4. No weakened assertions anywhere.
  - Verification (exact commands from AGENTS.md, run from repo root):
    `uv run ruff format --check . && uv run ruff check .`
    `uv run pyright`
    `uv run pytest tests/test_tui.py`
    `uv run pytest`
- [x] Step 2: Audit Step 1 (simplicio, read-only) → verdict persisted verbatim
  to `.agents/audit.md`; checked off only on `STATUS: APPROVED`. — DONE 2026-12-16,
  verdict STATUS: APPROVED (first cycle; both declared deviations accepted as
  correct contract interpretations).

## Verification (from AGENTS.md, run from repo root)
```
uv run ruff format --check . && uv run ruff check .
uv run pyright
uv run pytest tests/test_tui.py   # targeted
uv run pytest                     # full suite at step boundary
```