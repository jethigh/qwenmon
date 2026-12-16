# Plan: GPU power readout + sparkline label fix + remove cache/delta lines

Requested 2026-12-16. Three TUI changes:
1. **Power usage next to Temp** in the GPU section — full pipeline (user-approved):
   new sysfs read in `hardware.py`, new additive `gpu_power_watts` key in the JSONL
   Sample record (19→20 keys), rendered beside the Temp row.
2. **Sparkline label** `<graph>60 s` → `<graph> 60s` (exactly one blank character
   after the graph, then `60s`).
3. **Remove** the `Cache  +0`, `Δ prompt +0`, `Δ gen +0` lines from the llama panel.

## Goal
- `GpuStats` gains `power_watts: float | None` read from amdgpu `hwmon/power1_average`
  (micro-watts → watts), degrading to None on missing/invalid nodes.
- `Sample` gains `gpu_power_watts: float | None` (inserted after `gpu_temp_celsius`),
  sanitized like the other GPU floats, serialized additively to the JSONL record.
  Power is display/telemetry only: it does NOT feed the activity gate (gate inputs
  unchanged — ADR 0002/0004 invariants untouched).
- TUI GPU panel Temp row becomes:
  `Temp   58.5 °C  Pwr 75.0 W` (two-space separators, fan-row style; per-helper
  None handling: missing temp → `n/a °C`, missing power → `n/a W`, unit suffixes stay).
- Every sparkline row's label widget becomes `" 60s"` (one leading space, no inner
  space): `f" {_HISTORY_WINDOW}s"`.
- The llama panel loses the `cache`, `prompt-delta`, and `predicted-delta` rows
  entirely (compose widgets, `#delta-row` wrapper, `_refresh_display` entries,
  `#predicted-delta` CSS rule). The underlying fields stay in `Sample`/JSONL and
  the gate — only the display lines go away.

## Non-goals
- No gate changes; no new dependencies; no theme/footer/binding changes.
- No removal of `cached_tokens_delta` / delta fields from the record or per-slot
  lines (the per-slot `· cache N` suffix in slot lines stays).

## Ask-first items
- Schema change (19→20-key record): approved by the user in this session.
- Docs sync AFTER code approval: `docs/architecture.md` says "19-key sample record"
  (lines ~12, ~37) and must become 20 keys with `gpu_power_watts` noted. This is a
  Salviati-owned post-implementation step, offered once the user has reviewed the
  diff (never before).

## Impacted files
- `src/qwenmon/hardware.py` — `GpuStats.power_watts` + `power1_average` read (µW→W).
- `src/qwenmon/sampler.py` — `Sample.gpu_power_watts` field, `to_dict` key,
  `_sanitize` in `collect_sample`; "19 keys" docstrings → 20.
- `src/qwenmon/tui.py` — Temp row string; sparkline label `f" {_HISTORY_WINDOW}s"`;
  remove cache/delta rows, `#delta-row`, `#predicted-delta` CSS.
- `tests/test_hardware.py` — fake sysfs fixture gains `power1_average`; conversion
  and missing-node tests.
- `tests/test_sampler.py`, `tests/test_main.py`, `tests/conftest.py` (where Sample is
  constructed) — add `gpu_power_watts` to fixtures; assert `to_dict` key present/null.
- `tests/test_tui.py` — `_fixed_sample` base dict gains `gpu_power_watts` (e.g. 75.0);
  exact-string Temp row; all-None render; label `" 60s"` assertion; remove/replace the
  cache (lines ~252, ~494), prompt-delta/predicted-delta (lines ~247-248, ~292-294)
  assertions and any `#delta-row` queries. No weakened assertions.

## Steps
- [x] Step 1: Power pipeline — hardware + sampler + TUI Temp row + tests (sagredo) — APPROVED 2026-12-16
  - Contract details:
    1. `hardware.py`: `power_watts: float | None` field on `GpuStats` (after
       `temp_celsius`). In `read_gpu`: `power_mw = _read_int_node(hwmon / "power1_average")`
       (amdgpu exposes micro-watts); `power_watts = round(mw / 1_000_000, 1)` when read
       succeeded, else None. Update the `read_gpu` docstring.
    2. `sampler.py`: field `gpu_power_watts: float | None` after `gpu_temp_celsius`;
       in `collect_sample`: `gpu_power_watts=_sanitize(gpu.power_watts)`; `to_dict`
       emits `"gpu_power_watts"` after `"gpu_temp_celsius"`; update both "19 keys"
       docstring mentions to 20. Gate untouched.
    3. `tui.py` `_refresh_display`: `"gpu-temp": f"Temp   {format_float(sample.gpu_temp_celsius, 1)} °C  Pwr  {format_float(sample.gpu_power_watts, 1)} W"`.
       Verify `format_float(None)` renders `n/a` before pinning exact strings.
    4. Tests: fake sysfs tree with `power1_average` (e.g. 75500000 µW → 75.5 W);
       missing node → None; sampler round-trip key present and null-capable; TUI exact
       row `Temp   58.5 °C  Pwr 75.0 W`; all-None `Temp   n/a °C  Pwr n/a W`.
  - Verification (exact commands from AGENTS.md, run from repo root):
    `uv run ruff format --check . && uv run ruff check .`
    `uv run pyright`
    `uv run pytest tests/test_hardware.py tests/test_sampler.py tests/test_tui.py tests/test_main.py`
    `uv run pytest`
- [x] Step 2: Audit Step 1 (simplicio, read-only) → verdict persisted verbatim to
  `.agents/audit.md`; step checked off only on `STATUS: APPROVED`. — DONE 2026-12-16,
  verdict STATUS: APPROVED (first cycle; all four declared deviations accepted).
- [x] Step 3: Sparkline label + remove cache/delta lines (sagredo) — APPROVED 2026-12-16
  - Contract details:
    1. `tui.py` `_sparkline_row`: `Static(f"{_HISTORY_WINDOW} s")` → `Static(f" {_HISTORY_WINDOW}s")`
       (exactly one leading space; renders ` 60s` after the graph).
    2. Remove from `compose`: the `Static(_NA, id="cache")` and the whole
       `with Horizontal(id="delta-row")` block; from `_refresh_display`: the `cache`,
       `prompt-delta`, `predicted-delta` dict entries; from CSS: the `#predicted-delta`
       rule. No other CSS/layout changes.
    3. Tests: assert a sparkline row's label widget text is `" 60s"`; remove the
       cache/delta assertions listed in Impacted files (the fields remain covered by
       sampler/JSONL tests); no weakened assertions elsewhere.
  - Verification: same command set as Step 1 (pytest targets `tests/test_tui.py` + full).
- [x] Step 4: Audit Step 3 (simplicio, read-only) → verdict persisted verbatim. — DONE
  2026-12-16, verdict STATUS: APPROVED (first cycle; all four declared deviations
  accepted; dead `#delta-row` selector + orphaned `_format_delta` noted as optional
  future cleanup, contract-excluded from this step).
- [x] Step 5 (Salviati, gated): docs sync for the 19→20-key record in
  `docs/architecture.md` — user approved 2026-12-16 ("lets sync docs"); DONE:
  architecture.md updated (hardware row +`power1_average` µW→W, sampler 19→20 keys,
  TUI row drops stale "cache readout", units invariant +`_watts`, JSONL invariant
  20 keys incl. `gpu_power_watts`); AGENTS.md purpose line +board power. ADR 0004
  left immutable (point-in-time "19 keys total" stands as history; additive-key
  policy makes a superseding ADR unnecessary).

## Verification (from AGENTS.md, run from repo root)
```
uv run ruff format --check . && uv run ruff check .
uv run pyright
uv run pytest tests/test_hardware.py tests/test_sampler.py tests/test_tui.py tests/test_main.py
uv run pytest                     # full suite at step boundary
```