# Plan: Rolling 60 s average rates next to the live tokens/s and prompt/s readouts

Requested 2026-12-16. Decisions locked with the user: averages are the **rolling
60 s window** (the same non-None history the sparklines show) and render **on the
same line in parentheses** — e.g. `tokens/s   34.00  (avg 12.34)`.

## Goal
The llama panel's two rate rows each show the live rate plus the mean of the
visible 60-sample history, so a burst's average decode/prompt rate is readable at
a glance next to the instantaneous value.

## Non-goals
- No session-lifetime or request-summary averages (the TUI keeps draining and
  dropping summaries; display-only invariant untouched).
- No changes to sparklines, history bounds, the sampler, the gate, or the logs.
- No new dependencies; only `tui.py` + `test_tui.py` change.

## Impacted files
- `src/qwenmon/tui.py`
- `tests/test_tui.py`

## Contracts
- New module-level helper `_avg(history: deque[float]) -> str` — mean of the
  deque's current values with two decimals via the existing `_format_rate`
  formatting (empty deque → `_NA` = `n/a`). Pure function; unit-testable.
  Note: the deques already contain only non-None values (failed sources are
  skipped, never zero), so the mean is over observed rates only.
- `_refresh_display`: the `tokens` and `prompt-tokens` rows become
  `tokens/s   {rate}  (avg {avg})` and `prompt/s   {rate}  (avg {avg})`, reading
  `self._tokens_history` / `self._prompt_tokens_history`. The current sample is
  already appended to both deques before `_refresh_display` runs (see
  `_apply_sample`), so the average always includes the live value.
- Alignment: keep the existing label columns (`tokens/s`, `prompt/s`) unchanged;
  the avg suffix is appended with two spaces before the parenthesis.
- Docstrings: the `QwenmonTui` class docstring's sparkline paragraph gains one
  sentence noting the rate rows also show the window mean. No other prose change.

## Ask-first items
- None: no dependencies, no ADR conflicts, no new I/O. Display-only.

## Steps
- [x] Step 1: Implement rolling averages on the rate rows + tests (sagredo) — APPROVED 2026-12-16
  - Files: `src/qwenmon/tui.py` (`_avg` helper; two row strings in
    `_refresh_display`; one docstring sentence), `tests/test_tui.py`.
  - New/updated tests:
    1. `_avg` unit tests: empty deque → `"n/a"`; single value; known mean
       (e.g. `[10.0, 20.0, 30.0]` → `"20.00"`).
    2. Dashboard test: after samples are applied, the `tokens` row contains the
       live rate and `(avg ` with the expected window mean (assert exact string
       for a deterministic fixture sequence); same for `prompt-tokens`.
    3. All-None sample: rows render `n/a  (avg n/a)` — no crash, no fabricated
       numbers (extends the existing all-None test's expectations).
    4. None-skip semantics: a sample with `tokens_per_second=None` must not
       shift the average toward zero (history skips None — pin with two
       successive samples where the first rate is None).
    5. Existing `test_dashboard_renders_all_fields` assertion
       `"95.26" in _field_text(app, "tokens")` must still pass (substring
       survives); update the exact-match assertions if any encode the old full
       line — no weakened assertions.
  - Verification (exact commands from AGENTS.md, run from repo root):
    `uv run ruff format --check . && uv run ruff check .`
    `uv run pyright`
    `uv run pytest tests/test_tui.py`
    `uv run pytest`
- [x] Step 2: Audit Step 1 (simplicio, read-only) → verdict persisted verbatim to
  `.agents/audit.md`; step checked off only on `STATUS: APPROVED`. — DONE 2026-12-16,
  verdict STATUS: APPROVED (first cycle, zero findings requiring remediation;
  a Salviati note in `.agents/audit.md` records two stale-citation discrepancies
  in the verdict that were re-verified against disk and found immaterial).

## Verification (from AGENTS.md, run from repo root)
```
uv run ruff format --check . && uv run ruff check .
uv run pyright
uv run pytest tests/test_tui.py   # targeted
uv run pytest                     # full suite at step boundary
```