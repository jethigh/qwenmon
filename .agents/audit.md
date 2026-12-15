# Audit log

## Step 1: Remove bars from util/VRAM rows — verdict from simplicio

All audit checks complete. Summary of evidence:

**Spec compliance (Step 1):**
- `src/qwenmon/tui.py`: `_bar()`, `_BAR_WIDTH`, `_BAR_FILLED`, `_BAR_EMPTY` deleted (diff-confirmed); repo-wide grep for `_bar|_BAR_` finds no callers (only `.agents/plan.md` docs and an unrelated substring in `test_parse_labeled_and_bare_forms`).
- `tui.py:567` — `"gpu-util": f"util   {format_percent(sample.gpu_util_percent)}"`; `tui.py:568` — `"vram": f"VRAM   {vram_used}/{vram_total}"`; `vram_bar` local removed. 3-space alignment kept; `None` → `n/a` via unchanged `format_percent`/`format_bytes`.
- No bar glyphs remain in `src/qwenmon/tui.py` (only non-ASCII chars: `°·—…↑↓→Δ`). The sole `█`/`░` occurrences repo-wide are the negative assertions at `tests/test_tui.py:182-183` (permitted) and Textual's own library internals in `.venv` (out of scope).

**No regressions:** The bar-removal hunks touch only the constants block, the `_bar` helper, the `vram_bar` local, and the two dict lines. Sparkline history appends, None-skip rules, and all other panels untouched by this step; `test_all_none_sample_renders_na` passes.

**ADR/invariants:** Step only deletes code — no new imports; `pyproject.toml`/`uv.lock` untouched (git status clean for both); Textual still imported only in `tui.py` (ADR 0003); TUI remains display-only; `docs/architecture.md` mentions no bars and stays accurate.

**Test quality:** `test_dashboard_renders_all_fields` retains positive assertions (`85.5%`, `4.2 GiB`, `12.0 GiB`) and adds negative `█`/`░` assertions on both `gpu-util` and `vram` rendered text. No skips, no `# noqa`/`# type: ignore` anywhere in the diff.

**Verification commands (actually run, from repo root):**
- `uv run ruff format --check . && uv run ruff check .` → `25 files already formatted` / `All checks passed!`
- `uv run pyright` → `0 errors, 0 warnings, 0 informations`
- `uv run pytest tests/test_tui.py` → `34 passed in 19.01s`
- `uv run pytest` → `178 passed in 19.09s`

STATUS: APPROVED

---

## Step 1 (fan sparkline removal plan): verdict from simplicio

STATUS: APPROVED

Verification record (all run from repo root, actual outcomes):

| Check | Outcome |
|---|---|
| `uv run ruff format --check . && uv run ruff check .` | PASS — `25 files already formatted`, `All checks passed!` |
| `uv run pyright` | PASS — `0 errors, 0 warnings, 0 informations` |
| `uv run pytest tests/test_tui.py` | PASS — 34 passed |
| `uv run pytest` | PASS — 178 passed |

Audit findings (zero defects):

1. **Fan plumbing fully removed** — repo-wide grep for `fan_history|spark-fan|spark_fan`: zero hits in `src/qwenmon/tui.py`. `__init__` has exactly six deques (lines 356–361); `compose()` has no `spark-fan` row (GPU panel: `gpu-util` + spark, `vram` + spark, `gpu-temp`, `fan` readout); `_append_history()` (lines 523–551) appends/publishes only the six non-fan histories. App-class docstring history enumeration (line 277) lists six items, no "fan %".
2. **Fan readout intact** — `_refresh_display()` lines 565–566 render `fan    {rpm} RPM · {percent}%` via `_format_int`/`format_percent`, both degrading to `n/a` on `None`. Covered by `test_dashboard_renders_all_fields` (lines 185–186: `1850 RPM`, `46.3%`) and `test_all_none_sample_renders_na` (`fan` in the n/a field list, line 220) — satisfies the plan's both edge cases.
3. **No other sparkline regressed** — `spark-gpu-util`, `spark-vram`, `spark-tokens`, `spark-prompt-tokens`, `spark-cpu`, `spark-ram` all composed, deque-backed, and re-published; `_HISTORY_WINDOW = 60` unchanged (line 40); every append guarded by `is not None` (None-skip semantics intact); `_sparkline_row`, CSS, and imports untouched by this step.
4. **Tests not weakened** — `test_layout_structure` line 812 asserts `not app.query("#gpu-panel #spark-fan")` while keeping the `spark-vram` existence check (line 811). `test_sparklines_present_and_grow` (6 widgets, `base == [1]*6`, per-series growth + tail values incl. exact derived VRAM/RAM ratios), `test_sparklines_cap_at_history_window` (6 ids, `len == _HISTORY_WINDOW`, tail == `values[-_HISTORY_WINDOW:]`), `test_sparklines_skip_none_values` (all-None appends nothing; partial-None appends only present values; None-gap ordering asserted for tokens and VRAM), and `test_sparkline_derived_percent_values` (VRAM/RAM/CPU exact values) all retain real assertions with fan simply absent. No `skip`, `xfail`, `# noqa`, or `# type: ignore` anywhere in the repo (grep: zero matches).
5. **ADR/invariants hold** — `pyproject.toml` untouched (git status: only `metrics.py`, `tui.py`, `test_metrics.py`, `test_tui.py` modified; the metrics changes belong to the previously-audited model-fetcher step, out of scope). Textual imported only in `src/qwenmon/tui.py` (ADR 0003). TUI remains display-only (no log writes; `main()` ignores `--output`). No new dependencies or imports. `docs/architecture.md` mentions sparklines only generically ("60 s in-memory sparklines") — no fan-specific claim became stale; ADR 0001's fan-percent derivation lives in `hardware.py`, untouched.

Note for the record: HEAD contained no `spark-fan`/`_fan_history` (all work is uncommitted and stacked), so the step was verified against the current tree state per the step contract — which it satisfies exactly.