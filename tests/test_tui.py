"""Headless tests for the Textual TUI dashboard: fixed samples via the pilot harness.

No real terminal, no live sysfs/proc/network: the sampler is injected as a
fake and the app runs through Textual's ``run_test()`` pilot inside
``asyncio.run`` (no async pytest plugin needed).
"""

import asyncio
import dataclasses
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from textual.containers import Vertical
from textual.widgets import Footer, Header, Input, OptionList, Sparkline, Static

from qwenmon.config import Config
from qwenmon.llm import RequestSummary, SlotState
from qwenmon.sampler import Sample
from qwenmon.tui import (
    _HISTORY_WINDOW,
    ConfigModal,
    QwenmonTui,
    ThemePicker,
    _avg,
    _bar,
    _context_usage,
    _format_delta,
    _format_log_lines,
    _format_rate,
    _format_sample_time,
    _format_slot_row,
    _is_busy,
    _metrics_status,
    _model_line,
    _server_label,
    _short_cpu_name,
    _short_gpu_name,
    format_bytes,
    format_float,
    format_percent,
)

_SAMPLE_TIMESTAMP = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)

_SLOT_DECODE = SlotState(
    id=0,
    processing=True,
    phase="decode",
    task_id=42,
    context_tokens=429,
    prompt_processed=33,
    cached_tokens=128,
    decoded_tokens=396,
    remaining_tokens=104,
    ctx_size=2048,
)
_SLOT_IDLE = SlotState(
    id=1,
    processing=False,
    phase="idle",
    task_id=41,
    context_tokens=512,
    prompt_processed=512,
    cached_tokens=0,
    decoded_tokens=0,
    remaining_tokens=0,
    ctx_size=2048,
)


def _fixed_sample(**overrides: object) -> Sample:
    """A fully populated sample with realistic values; fields overridable by keyword."""
    base: dict = {
        "timestamp": _SAMPLE_TIMESTAMP,
        "gpu_util_percent": 85.5,
        "vram_used_bytes": 4563402752,  # ~4.2 GiB
        "vram_total_bytes": 12884901888,  # 12.0 GiB
        "gpu_temp_celsius": 58.5,
        "gpu_power_watts": 75.0,
        "fan_rpm": 1850,
        "fan_percent": 46.3,
        "cpu_percent": 12.5,
        "cpu_temp_celsius": 52.3,
        "mem_total_bytes": 33535873024,  # 32749876 kB in bytes
        "mem_available_bytes": 25179258880,  # 24589120 kB in bytes
        "swap_free_bytes": 7169263616,  # 7001234 kB in bytes
        "tokens_per_second": 95.26,
        "prompt_tokens_per_second": 409.6,
        "prompt_tokens_delta": 512,
        "predicted_tokens_delta": 2048,
        "busy_slots": 2,
        "llm_phase": "decode",
        "cached_tokens_delta": 128,
        "slots": (_SLOT_DECODE, _SLOT_IDLE),
    }
    base.update(overrides)
    return Sample(**base)


def _all_none_sample(**overrides: object) -> Sample:
    """A sample where every non-timestamp source failed (all None)."""
    fields: dict[str, object] = {
        "gpu_util_percent": None,
        "vram_used_bytes": None,
        "vram_total_bytes": None,
        "gpu_temp_celsius": None,
        "gpu_power_watts": None,
        "fan_rpm": None,
        "fan_percent": None,
        "cpu_percent": None,
        "cpu_temp_celsius": None,
        "mem_total_bytes": None,
        "mem_available_bytes": None,
        "swap_free_bytes": None,
        "tokens_per_second": None,
        "prompt_tokens_per_second": None,
        "prompt_tokens_delta": None,
        "predicted_tokens_delta": None,
        "busy_slots": None,
        "llm_phase": None,
        "cached_tokens_delta": None,
        "slots": None,
    }
    fields.update(overrides)
    return _fixed_sample(**fields)


class _FixedSampler:
    """Fake sampler returning one immutable sample; counts calls."""

    def __init__(self, sample: Sample) -> None:
        self._sample = sample
        self.calls = 0
        self.drain_calls = 0

    def collect_sample(self, now_utc: datetime) -> Sample:
        self.calls += 1
        return self._sample

    def drain_requests(self) -> tuple[RequestSummary, ...]:
        self.drain_calls += 1
        return ()


class _RaisingSampler:
    """Fake sampler that always raises, exercising the worker exception path."""

    def __init__(self) -> None:
        self.calls = 0
        self.drain_calls = 0

    def collect_sample(self, now_utc: datetime) -> Sample:
        self.calls += 1
        msg = "simulated source failure"
        raise RuntimeError(msg)

    def drain_requests(self) -> tuple[RequestSummary, ...]:
        self.drain_calls += 1
        return ()


def _config(tmp_path: Path, interval: float = 0.01) -> Config:
    """Config with a tiny interval so the worker loop never stalls tests.

    A large interval (e.g. 3600.0) makes the worker post exactly one sample,
    which lets sparkline tests feed further samples directly without racing
    the worker thread.
    """
    return Config(
        server_url="http://localhost:8080",
        interval=interval,
        output=tmp_path / "qwenmon.jsonl",
        requests_output=tmp_path / "qwenmon-requests.jsonl",
        gpu_path=tmp_path / "gpu",
    )


def _field_text(app: QwenmonTui, field_id: str) -> str:
    """Plain text of one field widget (query and render are synchronous)."""
    widget = app.query_one(f"#{field_id}", Static)
    rendered = widget.render()
    plain = getattr(rendered, "plain", rendered)
    assert isinstance(plain, str), f"{field_id} did not render to plain text"
    return plain


def _footer_text(app: QwenmonTui) -> str:
    """Concatenated plain text of the Footer's rendered binding-key widgets.

    Textual 8.2 exposes each binding as a ``FooterKey`` child whose render
    includes the binding description, so the live interval label
    (``interval: N s``) shows up here once the Footer has recomposed.
    """
    footer = app.query_one(Footer)
    parts: list[str] = []
    for key_widget in footer.query("FooterKey"):
        rendered = key_widget.render()
        plain = getattr(rendered, "plain", rendered)
        assert isinstance(plain, str)
        parts.append(plain)
    return " ".join(parts)


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    """Poll until predicate() is true; fail the test after the timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition never became true within timeout"
            raise AssertionError(msg)
        await asyncio.sleep(0.01)


async def _await_first_sample(app: QwenmonTui) -> None:
    """Wait until the worker's single posted sample has been applied to the UI.

    The predicate reads widget state, which only ``_apply_sample`` (running on
    this event loop) updates, so a true predicate proves the post landed.
    """
    await _wait_until(lambda: "95.26" in _field_text(app, "tokens"))


def test_dashboard_renders_all_fields(tmp_path: Path) -> None:
    """Every dashboard field — panels plus the header subtitle — renders the sample."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "85.5%" in _field_text(app, "gpu-util"))
            await pilot.pause()
            # GPU panel
            assert "85.5%" in _field_text(app, "gpu-util")
            assert "4.2 GiB" in _field_text(app, "vram")
            assert "12.0 GiB" in _field_text(app, "vram")
            # The VRAM readout row carries a block bar (35.4% → 4/10 filled).
            assert "█" in _field_text(app, "vram")
            # The util readout keeps its sparkline: no block-bar glyphs.
            text = _field_text(app, "gpu-util")
            assert "█" not in text, text
            assert "░" not in text, text
            # The Temp row pairs temperature and power with fan-row spacing.
            assert _field_text(app, "gpu-temp") == "Temp   58.5 °C  Pwr 75.0 W"
            assert "1850 RPM" in _field_text(app, "fan")
            assert "46.3%" in _field_text(app, "fan")
            # The fan row is bar-first like VRAM/RAM: 46.3% → round(4.63) =
            # 5/10 filled, then the percent, then the RPM — one line.
            assert _field_text(app, "fan") == "Fan    █████░░░░░  46.3%  1850 RPM"
            # llama-server panel
            assert "95.26" in _field_text(app, "tokens")
            assert "409.60" in _field_text(app, "prompt-tokens")
            assert _field_text(app, "phase") == "Phase  decode"
            # Busiest slot is the idle one (512 > 429): 512/2048 = 25%.
            assert _field_text(app, "ctx") == "Ctx    ██░░░░░░░░  512/2048"
            assert "slot 0 · decode · 429/2048 · dec 396 · cache 128" in _field_text(app, "slots")
            # system strip
            assert "12.5%" in _field_text(app, "cpu")
            assert "52.3" in _field_text(app, "cpu-temp")
            assert "°C" in _field_text(app, "cpu-temp")
            assert "7.8 GiB" in _field_text(app, "ram")
            # The denominator is total (31.2 GiB), never available (23.5 GiB).
            assert "31.2 GiB" in _field_text(app, "ram")
            assert "23.5 GiB" not in _field_text(app, "ram")
            # The RAM readout row carries a block bar (~25% → 2-3/10 filled).
            assert "█" in _field_text(app, "ram")
            assert "6.7 GiB" in _field_text(app, "swap")
            # header subtitle: sample timestamp · metrics status
            assert "12:00:00 UTC" in app.sub_title
            assert "ok · busy (2)" in app.sub_title

    asyncio.run(scenario())


def test_ram_row_renders_total_not_available(tmp_path: Path) -> None:
    """The RAM row's denominator is ``mem_total_bytes``, never ``mem_available_bytes``.

    Regression: the row used to render used/available, so a 32 GB machine with
    ~25 GB free showed free memory as the "max" (``6.5 GiB/23.3 GiB``).
    """
    sampler = _FixedSampler(
        _fixed_sample(mem_total_bytes=32_000_000_000, mem_available_bytes=25_000_000_000)
    )

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "85.5%" in _field_text(app, "gpu-util"))
            await pilot.pause()
            ram = _field_text(app, "ram")
            assert "6.5 GiB/29.8 GiB" in ram, ram  # used/total
            assert "23.3 GiB" not in ram, ram  # available is never the denominator

    asyncio.run(scenario())


def test_all_none_sample_renders_na(tmp_path: Path) -> None:
    """An all-None sample shows n/a in every data field and never crashes the app."""
    sampler = _FixedSampler(_all_none_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            # The subtitle flips from empty once the all-None sample is
            # posted; all fields refresh in the same repaint, so the rest is
            # settled by then.
            await _wait_until(lambda: "unreachable" in app.sub_title)
            await pilot.pause()
            for field_id in (
                "gpu-util",
                "vram",
                "gpu-temp",
                "fan",
                "cpu",
                "cpu-temp",
                "ram",
                "swap",
                "phase",
                "tokens",
                "prompt-tokens",
                "ctx",
            ):
                text = _field_text(app, field_id)
                assert "n/a" in text, f"{field_id} should render n/a, got {text!r}"
            # The fan row bars a missing percent too: all three parts n/a
            # (the literal " RPM" suffix always stays).
            assert _field_text(app, "fan") == "Fan    n/a  n/a  n/a RPM"
            # The Temp row keeps both unit suffixes around the n/a values.
            assert _field_text(app, "gpu-temp") == "Temp   n/a °C  Pwr n/a W"
            # The rate rows render n/a for the live rate AND the empty window.
            assert _field_text(app, "tokens") == "tokens/s   n/a  (avg n/a)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   n/a  (avg n/a)"
            # No slots in an all-None sample: no slot rows at all.
            assert _field_text(app, "slots") == ""
            # The timestamp is always present, even in an all-None sample.
            assert "12:00:00 UTC" in app.sub_title
            assert app.is_running

    asyncio.run(scenario())


def test_fan_row_partial_none(tmp_path: Path) -> None:
    """The fan row renders each missing part as ``n/a``; present parts stay, no crash."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; further samples
        # are fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            # Both parts present: bar, percent, then RPM — one line.
            assert _field_text(app, "fan") == "Fan    █████░░░░░  46.3%  1850 RPM"
            # Missing RPM: the bar and percent still render; RPM becomes n/a.
            app._apply_sample(_fixed_sample(fan_rpm=None))
            await pilot.pause()
            assert _field_text(app, "fan") == "Fan    █████░░░░░  46.3%  n/a RPM"
            # Missing percent: bar and percent become n/a; RPM still renders.
            app._apply_sample(_fixed_sample(fan_percent=None))
            await pilot.pause()
            assert _field_text(app, "fan") == "Fan    n/a  n/a  1850 RPM"
            assert app.is_running

    asyncio.run(scenario())


def test_tick_one_status_busy_with_none_deltas(tmp_path: Path) -> None:
    """Reachability comes from ``busy_slots``, not the deltas: tick 1 is ``ok · busy``.

    The first poll of a task carries ``None`` deltas on a confirmed-reachable
    endpoint; the status line must already read ``ok · busy (1)`` there.
    """
    sample = _fixed_sample(
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=None,
        predicted_tokens_delta=None,
        busy_slots=1,
        llm_phase="prefill",
    )
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "ok · busy (1)" in app.sub_title)
            await pilot.pause()
            assert app.sub_title == "12:00:00 UTC · ok · busy (1)"
            assert "unreachable" not in app.sub_title
            # The rates are None on tick 1 → n/a (never a placeholder); the
            # window is empty too, so the mean renders n/a as well.
            assert _field_text(app, "tokens") == "tokens/s   n/a  (avg n/a)"
            assert "prefill" in _field_text(app, "phase")

    asyncio.run(scenario())


def test_status_unreachable_when_busy_slots_missing(tmp_path: Path) -> None:
    """``busy_slots is None`` means unreachable even when every delta is present."""
    sample = _fixed_sample(busy_slots=None)
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "unreachable" in app.sub_title)
            await pilot.pause()
            assert app.sub_title == "12:00:00 UTC · unreachable"
            # The rates still render: they are display data, not status evidence.
            assert "95.26" in _field_text(app, "tokens")

    asyncio.run(scenario())


def test_zero_rates_render_honestly(tmp_path: Path) -> None:
    """Rates render as plain values: 0.0 is ``0.00``, never a placeholder."""
    sample = _fixed_sample(tokens_per_second=0.0, prompt_tokens_per_second=0.0)
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "0.00" in _field_text(app, "tokens"))
            await pilot.pause()
            # A single 0.0 sample: the window holds only that value, so the
            # mean is 0.00 too — honest data on both sides.
            assert _field_text(app, "tokens") == "tokens/s   0.00  (avg 0.00)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   0.00  (avg 0.00)"
            assert "working…" not in _field_text(app, "tokens")

    asyncio.run(scenario())


def test_rate_rows_show_window_average(tmp_path: Path) -> None:
    """The rate rows render the live rate plus the rolling window mean."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; further samples
        # are fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            # After the worker's sample the window holds only that value, and
            # the mean equals the live rate.
            assert _field_text(app, "tokens") == "tokens/s   95.26  (avg 95.26)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   409.60  (avg 409.60)"
            app._apply_sample(_fixed_sample(tokens_per_second=10.0, prompt_tokens_per_second=20.0))
            await pilot.pause()
            app._apply_sample(_fixed_sample(tokens_per_second=20.0, prompt_tokens_per_second=40.0))
            await pilot.pause()
            # mean(95.26, 10.0, 20.0) = 41.75; mean(409.6, 20.0, 40.0) = 156.53.
            assert _field_text(app, "tokens") == "tokens/s   20.00  (avg 41.75)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   40.00  (avg 156.53)"

    asyncio.run(scenario())


def test_rate_average_skips_none_rates(tmp_path: Path) -> None:
    """A None rate never enters the window: the mean covers observed values only.

    Pin against zero-filling: if None became a 0.0 history point, the second
    assertion would read ``(avg 35.09)`` (mean of 95.26, 0.0, 10.0) instead.
    """
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; further samples
        # are fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            # A None rate is skipped, not zeroed: the live cell renders n/a
            # while the window mean stays the mean of the observed values.
            app._apply_sample(_fixed_sample(tokens_per_second=None, prompt_tokens_per_second=None))
            await pilot.pause()
            assert _field_text(app, "tokens") == "tokens/s   n/a  (avg 95.26)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   n/a  (avg 409.60)"
            # Next observed rate: mean(95.26, 10.0) = 52.63 over observed values.
            app._apply_sample(_fixed_sample(tokens_per_second=10.0, prompt_tokens_per_second=20.0))
            await pilot.pause()
            assert _field_text(app, "tokens") == "tokens/s   10.00  (avg 52.63)"
            assert _field_text(app, "prompt-tokens") == "prompt/s   20.00  (avg 214.80)"

    asyncio.run(scenario())


def test_phase_line(tmp_path: Path) -> None:
    """The phase line renders ``llm_phase`` or ``n/a`` when it is missing."""
    sampler = _FixedSampler(_fixed_sample(llm_phase="prefill"))

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; further samples
        # are fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "prefill" in _field_text(app, "phase"))
            await pilot.pause()
            assert _field_text(app, "phase") == "Phase  prefill"
            # A missing phase renders n/a, never an empty label.
            app._apply_sample(_fixed_sample(llm_phase=None))
            await pilot.pause()
            assert _field_text(app, "phase") == "Phase  n/a"

    asyncio.run(scenario())


def test_context_bar(tmp_path: Path) -> None:
    """The ctx row bars the busiest slot's context."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            # The busiest slot is the idle one (512 > 429 context tokens):
            # 512/2048 = 25% → 2/10 filled cells.
            assert _field_text(app, "ctx") == "Ctx    ██░░░░░░░░  512/2048"

    asyncio.run(scenario())


def test_context_bar_na_edges() -> None:
    """The ctx bar renders ``n/a`` when no slot carries context tokens."""
    assert _context_usage(_fixed_sample(slots=None)) == (None, None)
    assert _context_usage(_fixed_sample(slots=())) == (None, None)
    no_context = SlotState(
        id=0,
        processing=False,
        phase="idle",
        task_id=None,
        context_tokens=None,
        prompt_processed=None,
        cached_tokens=None,
        decoded_tokens=None,
        remaining_tokens=None,
        ctx_size=2048,
    )
    assert _context_usage(_fixed_sample(slots=(no_context,))) == (None, None)
    # The busiest slot wins regardless of order; a missing ctx_size stays None.
    no_size = dataclasses.replace(_SLOT_DECODE, ctx_size=None, context_tokens=9000)
    assert _context_usage(_fixed_sample(slots=(_SLOT_IDLE, no_size))) == (9000, None)


def test_slot_rows(tmp_path: Path) -> None:
    """One row per slot renders id · phase · context/ctx_size · decoded · cached."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; the empty-slot
        # samples are fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert _field_text(app, "slots") == (
                "slot 0 · decode · 429/2048 · dec 396 · cache 128\n"
                "slot 1 · idle · 512/2048 · dec 0 · cache 0"
            )
            # Empty and None slots render no rows at all.
            for empty in ((), None):
                app._apply_sample(_fixed_sample(slots=empty))
                await pilot.pause()
                assert _field_text(app, "slots") == ""

    asyncio.run(scenario())


def test_worker_drains_requests_every_tick(tmp_path: Path) -> None:
    """The tick worker drains the sampler's request buffer every tick (drops results)."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: sampler.calls >= 2)
            await pilot.pause()
            assert sampler.drain_calls >= 2
            assert app.is_running

    asyncio.run(scenario())


def test_metrics_status_variants() -> None:
    """The status line derives purely from ``busy_slots``: busy, idle, unreachable."""
    assert _metrics_status(_fixed_sample()) == "ok · busy (2)"
    assert _metrics_status(_fixed_sample(busy_slots=0)) == "ok · idle"
    # Reachability is exactly ``busy_slots is not None`` — deltas are no evidence.
    assert _metrics_status(_fixed_sample(busy_slots=None)) == "unreachable"
    assert _metrics_status(_all_none_sample()) == "unreachable"
    # busy_slots=1 with all-None deltas (tick 1) is a confirmed busy endpoint.
    assert _metrics_status(_all_none_sample(busy_slots=1)) == "ok · busy (1)"


def test_format_rate_rule() -> None:
    """Rates render with two decimals; ``None`` stays ``n/a``. No placeholders."""
    assert _format_rate(None) == "n/a"
    # 0.0 is honest data (live per-poll /slots deltas), rendered as-is.
    assert _format_rate(0.0) == "0.00"
    assert _format_rate(20.97) == "20.97"
    assert _format_rate(95.26) == "95.26"


def test_avg() -> None:
    """The window mean renders with two decimals; an empty window is ``n/a``."""
    assert _avg(deque[float]()) == "n/a"
    assert _avg(deque([5.5])) == "5.50"
    assert _avg(deque([10.0, 20.0, 30.0])) == "20.00"


def test_is_busy() -> None:
    """Busy is exactly ``busy_slots > 0``; None or 0 is not busy."""
    assert _is_busy(_fixed_sample())
    assert not _is_busy(_fixed_sample(busy_slots=0))
    assert not _is_busy(_fixed_sample(busy_slots=None))


def test_format_delta() -> None:
    """Token deltas render with an explicit sign; None stays n/a."""
    assert _format_delta(None) == "n/a"
    assert _format_delta(0) == "+0"
    assert _format_delta(512) == "+512"
    assert _format_delta(84698) == "+84698"
    assert _format_delta(-5) == "-5"


def test_format_sample_time() -> None:
    """The header shows the sample timestamp as a compact UTC clock."""
    assert _format_sample_time(_fixed_sample()) == "12:00:00 UTC"


def test_server_label() -> None:
    """The LLM panel heading derives the port from the metrics URL."""
    assert _server_label("http://localhost:8080/metrics") == "llama-server (:8080)"
    assert _server_label("http://example.com/metrics") == "llama-server"
    # An invalid port component must not raise; fall back to the bare label.
    assert _server_label("http://example.com:notaport/metrics") == "llama-server"


def test_short_cpu_name() -> None:
    """CPU names shorten generically: markers, ``@ freq``, ``-Core Processor``, CPU token."""
    assert _short_cpu_name("AMD Ryzen 5 5600X 6-Core Processor") == "AMD Ryzen 5 5600X"
    assert _short_cpu_name("Intel(R) Core(TM) i7-9750H CPU @ 2.60GHz") == "Intel Core i7-9750H"
    assert _short_cpu_name("AMD EPYC 7763 64-Core Processor") == "AMD EPYC 7763"
    # Unrecognized formats pass through with only the whitespace collapsed.
    assert _short_cpu_name("Some   Unknown   Processor") == "Some Unknown Processor"
    assert _short_cpu_name("  Sparse   Name  ") == "Sparse Name"


def test_short_gpu_name() -> None:
    """GPU names prefer the first bracket's first `` / `` alternative; no brackets pass through."""
    assert _short_gpu_name("Navi 32 [Radeon RX 7700 XT / 7800 XT]") == "Radeon RX 7700 XT"
    assert _short_gpu_name("GM204 [GeForce GTX 970]") == "GeForce GTX 970"
    # No bracket group: the raw name is unchanged.
    assert _short_gpu_name("Zotac 3060 Ti") == "Zotac 3060 Ti"


def test_config_line_removed(tmp_path: Path) -> None:
    """The old Config-derived line is gone: no ``#config-line`` widget exists."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert not app.query("#config-line")

    asyncio.run(scenario())


def test_cache_and_delta_lines_removed(tmp_path: Path) -> None:
    """The removed llama-panel display lines stay removed: no cache/delta widgets exist."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert not app.query("#cache")
            assert not app.query("#delta-row")
            assert not app.query("#prompt-delta")
            assert not app.query("#predicted-delta")

    asyncio.run(scenario())


def test_footer_shows_config_interval_label(tmp_path: Path) -> None:
    """The Footer's ``i`` binding description carries the starting interval."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # Off-preset start (2.5 s): the label must render it fine.
        app = QwenmonTui(_config(tmp_path, interval=2.5), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert "interval: 2.5 s" in _footer_text(app)

    asyncio.run(scenario())


def test_i_opens_interval_picker_and_escape_cancels(tmp_path: Path) -> None:
    """``i`` opens the modal with the six presets in order; escape cancels.

    A preset starting interval (5.0) is pre-highlighted (option index 1);
    dismissing with escape leaves the interval and the app untouched.
    """
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path, interval=5.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("i")
            await pilot.pause()
            # App queries are scoped to the default screen; the modal lives
            # on the top of the screen stack.
            options = app.screen.query_one("#interval-options", OptionList)
            assert [option.prompt for option in options.options] == [
                "1 s",
                "5 s",
                "10 s",
                "15 s",
                "30 s",
                "60 s",
            ]
            assert options.highlighted == 1
            await pilot.press("escape")
            await pilot.pause()
            assert not app.screen.query("#interval-options")
            assert app._interval == 5.0
            assert app.is_running

    asyncio.run(scenario())


def test_selecting_interval_updates_state_and_footer(tmp_path: Path) -> None:
    """Choosing a preset updates the runtime interval and the footer label.

    Start off-preset (2.5 s) so nothing is pre-highlighted; ``down`` + ``enter``
    from the default first option selects 5.0.
    """
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path, interval=2.5), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("i")
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.pause()
            assert app._interval == 5.0
            assert not app.screen.query("#interval-options")
            await _wait_until(lambda: "interval: 5 s" in _footer_text(app))
            assert app.is_running

    asyncio.run(scenario())


def test_worker_picks_up_interval_change(tmp_path: Path) -> None:
    """The sliced wait honors a new interval without restarting the worker.

    The worker starts on a 3600 s interval (it posts exactly one sample and
    then sleeps); selecting ``1 s`` in the picker must make the call counter
    grow promptly — proof the sleep broke out at the new cadence.
    """
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            assert sampler.calls == 1
            await pilot.press("i")
            await pilot.pause()
            await pilot.press("enter")  # first option: 1 s
            await pilot.pause()
            assert app._interval == 1.0
            await _wait_until(lambda: sampler.calls > 1, timeout=10.0)
            assert app.is_running

    asyncio.run(scenario())


def test_footer_no_theme_label(tmp_path: Path) -> None:
    """The footer shows the static theme binding label, never the theme name."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=tmp_path / "missing" / "tui-theme")
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert app.theme == "textual-dark"
            assert "textual-dark" not in _footer_text(app)
            assert app.is_running

    asyncio.run(scenario())


def test_t_opens_theme_picker(tmp_path: Path) -> None:
    """``t`` opens the modal over all built-in themes with the current one pre-highlighted."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=tmp_path / "tui-theme")
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("t")
            await pilot.pause()
            # The modal lives on top of the screen stack.
            picker = app.screen
            assert isinstance(picker, ThemePicker)
            assert picker.query_one("#theme-panel").border_title == "Theme"
            options = picker.query_one("#theme-options", OptionList)
            assert len(options.options) == len(app.available_themes)
            themes = sorted(app.available_themes)
            assert options.highlighted == themes.index("textual-dark")
            assert app.is_running

    asyncio.run(scenario())


def test_selecting_theme_updates_state_and_file(tmp_path: Path) -> None:
    """Choosing a theme applies it and persists the name."""
    sampler = _FixedSampler(_fixed_sample())
    theme_path = tmp_path / "config" / "tui-theme"

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=theme_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("t")
            await pilot.pause()
            options = app.screen.query_one("#theme-options", OptionList)
            options.highlighted = sorted(app.available_themes).index("nord")
            await pilot.press("enter")
            await pilot.pause()
            assert app.theme == "nord"
            assert not app.screen.query("#theme-options")  # picker popped
            # The choice persisted: one line with the theme name (the parent
            # directory was created on demand).
            await _wait_until(lambda: theme_path.exists())
            assert theme_path.read_text() == "nord\n"
            assert app.is_running

    asyncio.run(scenario())


def test_theme_picker_escape_cancels(tmp_path: Path) -> None:
    """Escape dismisses the picker: theme state and config file untouched."""
    sampler = _FixedSampler(_fixed_sample())
    theme_path = tmp_path / "tui-theme"

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=theme_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("t")
            await pilot.pause()
            options = app.screen.query_one("#theme-options", OptionList)
            options.highlighted = sorted(app.available_themes).index("nord")
            await pilot.press("escape")
            await pilot.pause()
            assert app.theme == "textual-dark"
            assert not theme_path.exists()
            assert app.is_running

    asyncio.run(scenario())


def test_saved_theme_restored_on_mount(tmp_path: Path) -> None:
    """A saved theme name is restored at mount."""
    sampler = _FixedSampler(_fixed_sample())
    theme_path = tmp_path / "tui-theme"
    theme_path.write_text("nord\n")

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=theme_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert app.theme == "nord"
            assert app.is_running

    asyncio.run(scenario())


def test_unknown_saved_theme_keeps_default(tmp_path: Path) -> None:
    """A saved name that is not a known theme is ignored; the default theme stands."""
    sampler = _FixedSampler(_fixed_sample())
    theme_path = tmp_path / "tui-theme"
    theme_path.write_text("not-a-theme\n")

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=theme_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert app.theme == "textual-dark"
            assert app.is_running

    asyncio.run(scenario())


def test_unwritable_theme_path_never_crashes(tmp_path: Path) -> None:
    """A theme path inside a regular file: selection applies in memory; save fails silently."""
    sampler = _FixedSampler(_fixed_sample())
    blocker = tmp_path / "afile"
    blocker.write_text("not a directory")
    theme_path = blocker / "sub" / "tui-theme"

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, theme_path=theme_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("t")
            await pilot.pause()
            options = app.screen.query_one("#theme-options", OptionList)
            options.highlighted = sorted(app.available_themes).index("nord")
            await pilot.press("enter")
            await pilot.pause()
            assert app.theme == "nord"
            assert app.is_running
            await pilot.press("q")
            await _wait_until(lambda: not app.is_running)

    asyncio.run(scenario())


def test_format_log_lines_unconfigured() -> None:
    """``None`` and empty paths render the configuration hint."""
    assert _format_log_lines(None) == "log not configured — press c"
    assert _format_log_lines("") == "log not configured — press c"


def test_format_log_lines_missing_file(tmp_path: Path) -> None:
    """A missing log file renders ``n/a``; the helper never raises."""
    assert _format_log_lines(str(tmp_path / "missing.log")) == "n/a"


def test_format_log_lines_tail_window(tmp_path: Path) -> None:
    """More lines than ``tail``: exactly the last ``tail`` lines, in order."""
    log = tmp_path / "llama.log"
    log.write_text("".join(f"line {i}\n" for i in range(25)))
    assert _format_log_lines(str(log)).splitlines() == [f"line {i}" for i in range(15, 25)]
    # A custom window size works too.
    assert _format_log_lines(str(log), tail=3) == "line 22\nline 23\nline 24"


def test_format_log_lines_fewer_than_tail(tmp_path: Path) -> None:
    """Fewer lines than ``tail``: all of them, trailing whitespace stripped."""
    log = tmp_path / "llama.log"
    log.write_text("alpha   \n  beta\n gamma\t\n")
    assert _format_log_lines(str(log)) == "alpha\n  beta\n gamma"


def test_format_log_lines_empty_file(tmp_path: Path) -> None:
    """An existing but empty log file renders its own placeholder."""
    log = tmp_path / "llama.log"
    log.write_text("")
    assert _format_log_lines(str(log)) == "log is empty"


def test_format_log_lines_unreadable_never_raises(tmp_path: Path) -> None:
    """A directory path and undecodable bytes both render ``n/a``; never raises."""
    assert _format_log_lines(str(tmp_path)) == "n/a"  # IsADirectoryError (OSError)
    binary = tmp_path / "binary.log"
    binary.write_bytes(b"\xff\xfe garbage \x81\x81")
    assert _format_log_lines(str(binary)) == "n/a"  # UnicodeDecodeError


def test_c_opens_config_modal_prefilled(tmp_path: Path) -> None:
    """``c`` opens the config modal with the current log path pre-filled."""
    log_path = tmp_path / "saved.log"
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(f"{log_path}\n")
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfigModal)
            assert modal.query_one("#config-panel").border_title == "Configuration"
            assert modal.query_one("#config-input", Input).value == str(log_path)
            await pilot.press("escape")
            await pilot.pause()
            assert not app.screen.query("#config-input")
            assert app.is_running

    asyncio.run(scenario())


def test_config_enter_applies_and_persists(tmp_path: Path) -> None:
    """Enter applies the stripped path: state, config file, and visible section."""
    log_file = tmp_path / "llama.log"
    log_file.write_text("slot 0 ready\n")
    config_path = tmp_path / "config" / "tui-log-path"
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("l")  # show the log section
            await pilot.pause()
            assert app.query_one("#log-panel").display
            assert _field_text(app, "log") == "log not configured — press c"
            await pilot.press("c")
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfigModal)
            modal.query_one("#config-input", Input).value = f"  {log_file}  "
            await pilot.press("enter")
            await pilot.pause()
            # Applied: stripped, stored, persisted (parent dir created on demand).
            assert app._log_path == str(log_file)
            assert not app.screen.query("#config-input")  # modal popped
            await _wait_until(lambda: config_path.exists())
            assert config_path.read_text() == f"{log_file}\n"
            # The visible section re-rendered with the new path's content.
            assert _field_text(app, "log") == "slot 0 ready"
            assert app.is_running

    asyncio.run(scenario())


def test_config_escape_is_noop(tmp_path: Path) -> None:
    """Escape dismisses the modal: nothing stored, nothing persisted."""
    config_path = tmp_path / "tui-log-path"
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("c")
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfigModal)
            modal.query_one("#config-input", Input).value = "/not/stored"
            await pilot.press("escape")
            await pilot.pause()
            assert app._log_path is None
            assert not config_path.exists()
            assert app.is_running

    asyncio.run(scenario())


def test_saved_log_path_restored_on_mount(tmp_path: Path) -> None:
    """A saved log path is restored at mount and feeds the log section."""
    log_file = tmp_path / "llama.log"
    log_file.write_text("hello from the log\n")
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(f"{log_file}\n")
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert app._log_path == str(log_file)
            await pilot.press("l")
            await pilot.pause()
            assert _field_text(app, "log") == "hello from the log"
            assert app.is_running

    asyncio.run(scenario())


@pytest.mark.parametrize("content", ["", "   \n", "\n"])
def test_empty_log_path_config_means_unset(tmp_path: Path, content: str) -> None:
    """An empty/whitespace-only config file leaves the log path unset."""
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(content)
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert app._log_path is None
            assert app.is_running

    asyncio.run(scenario())


def test_log_panel_hidden_by_default(tmp_path: Path) -> None:
    """The log section exists below the llama-server panel but starts hidden."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test():
            panel = app.query_one("#log-panel", Vertical)
            assert not panel.display
            assert app.query("#log-panel #log")
            # A sibling of #llm-panel inside #content, yielded after it.
            content = app.query_one("#content")
            assert [child.id for child in content.children] == ["panels", "llm-panel", "log-panel"]
            assert panel.border_title == "llama-server log"

    asyncio.run(scenario())


def test_l_toggles_log_panel(tmp_path: Path) -> None:
    """``l`` flips the log section's visibility on and off."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            panel = app.query_one("#log-panel")
            assert not panel.display
            await pilot.press("l")
            await pilot.pause()
            assert panel.display
            await pilot.press("l")
            await pilot.pause()
            assert not panel.display
            assert app.is_running

    asyncio.run(scenario())


def test_log_panel_shows_last_lines_and_refreshes(tmp_path: Path) -> None:
    """With a configured log, ``#log`` shows the last 10 lines and re-reads per tick."""
    log_file = tmp_path / "llama.log"
    log_file.write_text("".join(f"line {i}\n" for i in range(15)))
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(f"{log_file}\n")
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; the updated
        # sample is fed directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            await pilot.press("l")
            await pilot.pause()
            assert _field_text(app, "log") == "\n".join(f"line {i}" for i in range(5, 15))
            # The file changes; applying a new sample re-reads it.
            log_file.write_text("".join(f"line {i}\n" for i in range(100, 120)))
            app._apply_sample(_fixed_sample())
            await pilot.pause()
            assert _field_text(app, "log") == "\n".join(f"line {i}" for i in range(110, 120))
            assert app.is_running

    asyncio.run(scenario())


def test_log_panel_wraps_long_lines(tmp_path: Path) -> None:
    """A log line wider than the panel wraps inside it instead of overflowing."""
    long_line = "W" * 200  # far wider than run_test()'s default 80-column terminal
    log_file = tmp_path / "llama.log"
    log_file.write_text(f"short one\n{long_line}\nshort two\n")
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(f"{log_file}\n")
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("l")
            await pilot.pause()
            await pilot.pause()
            log = app.query_one("#log", Static)
            panel = app.query_one("#log-panel", Vertical)
            # The content is unchanged: wrapping is visual, the text stays whole.
            plain = _field_text(app, "log")
            assert plain == f"short one\n{long_line}\nshort two"
            # The widget is bounded by the panel (no overflow past its border)...
            assert log.region.width <= panel.region.width
            # ...and the wrapped line takes extra visual rows: a 200-char line
            # inside the ~72-column panel spans 3 rows, so 3 raw lines render
            # taller than 3.
            assert log.virtual_size.height > len(plain.splitlines())
            assert app.is_running

    asyncio.run(scenario())


def test_log_panel_unset_path_shows_hint(tmp_path: Path) -> None:
    """With no configured path, the visible log section shows the hint."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=tmp_path / "missing-config")
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            await pilot.press("l")
            await pilot.pause()
            assert _field_text(app, "log") == "log not configured — press c"
            assert app.is_running

    asyncio.run(scenario())


def test_log_panel_bracket_lines_survive_markup(tmp_path: Path) -> None:
    """Log lines with brackets render verbatim (the log Static is markup-free)."""
    log_file = tmp_path / "llama.log"
    log_file.write_text("[tag] loading model (slot=0)\n")
    config_path = tmp_path / "tui-log-path"
    config_path.write_text(f"{log_file}\n")
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, log_config_path=config_path)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.press("l")
            await pilot.pause()
            assert _field_text(app, "log") == "[tag] loading model (slot=0)"
            assert app.is_running

    asyncio.run(scenario())


def test_sparklines_present_and_grow(tmp_path: Path) -> None:
    """The four sparkline widgets exist and gain one point per non-None value."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        # interval 3600 → the worker posts exactly one sample; the test then
        # feeds samples directly on the UI thread (single writer, no race).
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test():
            await _await_first_sample(app)
            tokens = app.query_one("#spark-tokens", Sparkline)
            prompt = app.query_one("#spark-prompt-tokens", Sparkline)
            util = app.query_one("#spark-gpu-util", Sparkline)
            cpu = app.query_one("#spark-cpu", Sparkline)
            widgets = (tokens, prompt, util, cpu)
            # The stray sample already seeded all four histories.
            base = [len(widget.data or ()) for widget in widgets]
            assert base == [1] * 4, "the worker's first sample should seed history"
            values = [float(i) for i in range(1, 6)]
            for value in values:
                app._apply_sample(
                    _fixed_sample(
                        tokens_per_second=value,
                        prompt_tokens_per_second=value * 2,
                        gpu_util_percent=value,
                        cpu_percent=value,
                    )
                )
            tokens_data = tokens.data
            prompt_data = prompt.data
            util_data = util.data
            cpu_data = cpu.data
            assert tokens_data is not None
            assert prompt_data is not None
            assert util_data is not None
            assert cpu_data is not None
            series_all = (tokens_data, prompt_data, util_data, cpu_data)
            for index, series in enumerate(series_all):
                assert len(series) == base[index] + len(values)
            assert list(tokens_data)[-len(values) :] == values
            assert list(prompt_data)[-len(values) :] == [v * 2 for v in values]
            assert list(util_data)[-len(values) :] == values
            assert list(cpu_data)[-len(values) :] == values

    asyncio.run(scenario())


def test_sparklines_cap_at_history_window(tmp_path: Path) -> None:
    """History is capped at ``_HISTORY_WINDOW`` samples; oldest points evict."""
    sampler = _FixedSampler(_fixed_sample())
    values = [n * 25 / 16 for n in range(_HISTORY_WINDOW + 5)]

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test():
            await _await_first_sample(app)
            for value in values:
                app._apply_sample(
                    _fixed_sample(
                        tokens_per_second=value,
                        prompt_tokens_per_second=value,
                        gpu_util_percent=value,
                        cpu_percent=value,
                    )
                )
            for spark_id in (
                "spark-tokens",
                "spark-prompt-tokens",
                "spark-gpu-util",
                "spark-cpu",
            ):
                data = app.query_one(f"#{spark_id}", Sparkline).data
                assert data is not None
                assert len(data) == _HISTORY_WINDOW
                assert list(data) == values[-_HISTORY_WINDOW:]

    asyncio.run(scenario())


def test_sparklines_skip_none_values(tmp_path: Path) -> None:
    """``None`` source values append nothing: a failed source is not zero activity."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path, interval=3600.0), sampler)
        async with app.run_test():
            await _await_first_sample(app)
            tokens = app.query_one("#spark-tokens", Sparkline)
            prompt = app.query_one("#spark-prompt-tokens", Sparkline)
            util = app.query_one("#spark-gpu-util", Sparkline)
            cpu = app.query_one("#spark-cpu", Sparkline)
            widgets = (tokens, prompt, util, cpu)
            base = [len(widget.data or ()) for widget in widgets]
            # An all-None sample appends nothing anywhere.
            app._apply_sample(
                _fixed_sample(
                    tokens_per_second=None,
                    prompt_tokens_per_second=None,
                    gpu_util_percent=None,
                    cpu_percent=None,
                )
            )
            for index, widget in enumerate(widgets):
                assert len(widget.data or ()) == base[index]
            # A partially-None sample appends only its present values.
            app._apply_sample(
                _fixed_sample(
                    tokens_per_second=7.5,
                    prompt_tokens_per_second=None,
                    gpu_util_percent=50.0,
                    cpu_percent=None,
                )
            )
            tokens_data = tokens.data
            util_data = util.data
            assert tokens_data is not None
            assert util_data is not None
            assert list(tokens_data)[-1] == 7.5
            assert list(util_data)[-1] == 50.0
            assert len(tokens_data) == base[0] + 1
            assert len(util_data) == base[2] + 1
            assert len(prompt.data or ()) == base[1]  # still None → skipped
            assert len(cpu.data or ()) == base[3]  # still None → skipped
            # A None gap does not break the ordering of surrounding points.
            app._apply_sample(_fixed_sample(tokens_per_second=1.0))
            app._apply_sample(_fixed_sample(tokens_per_second=None))
            app._apply_sample(_fixed_sample(tokens_per_second=2.0))
            tokens_data = tokens.data
            assert tokens_data is not None
            assert list(tokens_data)[-2:] == [1.0, 2.0]

    asyncio.run(scenario())


def test_sparkline_labels_render_window_suffix(tmp_path: Path) -> None:
    """Every sparkline row's label renders `` 60s``: one leading space, no inner space."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test():
            rows = app.query(".sparkline-row")
            assert len(rows) == 4  # gpu-util, cpu, tokens, prompt-tokens
            for row in rows:
                rendered = row.query_one(Static).render()
                plain = getattr(rendered, "plain", rendered)
                assert isinstance(plain, str)
                assert plain == " 60s", f"sparkline label rendered {plain!r}"

    asyncio.run(scenario())


def test_bar() -> None:
    """The block bar clamps to 0-100 and maps to exactly ``_BAR_WIDTH`` cells."""
    assert _bar(None) == "n/a"
    assert _bar(0.0) == "░" * 10
    assert _bar(100.0) == "█" * 10
    assert _bar(50.0) == "█" * 5 + "░" * 5
    assert _bar(-5.0) == "░" * 10  # clamped
    assert _bar(150.0) == "█" * 10  # clamped


def test_press_q_exits_cleanly(tmp_path: Path) -> None:
    """The q binding quits the app without error."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: sampler.calls >= 1)
            await pilot.press("q")
            await _wait_until(lambda: not app.is_running)
            assert not app.is_running

    asyncio.run(scenario())


def test_raising_sampler_keeps_app_running(tmp_path: Path) -> None:
    """Worker exceptions degrade to placeholders; the UI keeps running."""
    sampler = _RaisingSampler()

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: sampler.calls >= 2)
            await pilot.pause()
            assert app.is_running
            # No sample was ever posted, so fields keep their n/a placeholders
            # and the header subtitle stays empty (no timestamp to show).
            assert _field_text(app, "gpu-util") == "n/a"
            assert app.sub_title == ""

    asyncio.run(scenario())


def test_renders_at_small_terminal_size(tmp_path: Path) -> None:
    """A cramped terminal clips content but never crashes the dashboard."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test(size=(30, 8)) as pilot:
            await _wait_until(lambda: "85.5%" in _field_text(app, "gpu-util"))
            await pilot.pause()
            assert app.is_running

    asyncio.run(scenario())


def _raising_fetcher(url: str) -> str | None:
    """Fake model fetcher that always raises, exercising the worker failure path."""
    raise RuntimeError("simulated model fetch failure")


def test_model_line_renders_fetched_name(tmp_path: Path) -> None:
    """A fetcher returning a name renders ``Model   <name>`` on the model line."""
    sampler = _FixedSampler(_fixed_sample())
    seen_urls: list[str] = []

    def fetcher(url: str) -> str | None:
        seen_urls.append(url)
        return "Qwen4-35B.gguf"

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, model_fetcher=fetcher)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "Qwen4-35B.gguf" in _field_text(app, "model"))
            await pilot.pause()
            assert _field_text(app, "model") == "Model   Qwen4-35B.gguf"
            # The fetcher receives the configured server URL.
            assert seen_urls == ["http://localhost:8080"]

    asyncio.run(scenario())


def test_model_line_defaults_to_na_without_fetcher(tmp_path: Path) -> None:
    """No fetcher (the default) starts no worker: the model line stays ``n/a``."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert _field_text(app, "model") == "n/a"
            assert app.is_running

    asyncio.run(scenario())


@pytest.mark.parametrize("name", [None, ""])
def test_model_fetcher_falsy_result_renders_na(tmp_path: Path, name: str | None) -> None:
    """A fetcher returning ``None`` or an empty string leaves the ``n/a`` placeholder."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, model_fetcher=lambda url: name)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert _field_text(app, "model") == "n/a"
            assert app.is_running

    asyncio.run(scenario())


def test_raising_model_fetcher_keeps_na_and_app_running(tmp_path: Path) -> None:
    """A raising fetcher degrades to ``n/a``; samples keep updating and the app runs."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler, model_fetcher=_raising_fetcher)
        async with app.run_test() as pilot:
            await _await_first_sample(app)
            await pilot.pause()
            assert _field_text(app, "model") == "n/a"
            assert "95.26" in _field_text(app, "tokens")
            assert "85.5%" in _field_text(app, "gpu-util")
            assert app.is_running

    asyncio.run(scenario())


_PROPS: dict[str, Any] = {
    "model_alias": "Qwen4-35B-A3B",
    "model_ftype": "Q4_K_XL",
    "build_info": "b13230-abc123",
    "default_generation_settings": {"n_ctx": 2048},
}


def _raising_props_fetcher(url: str) -> dict[str, Any] | None:
    """Fake props fetcher that always raises, exercising the worker failure path."""
    raise RuntimeError("simulated props fetch failure")


def test_model_line_parts() -> None:
    """The model line merges name · quant · build · ctx; missing parts are skipped."""
    assert _model_line(None, None) == "n/a"
    assert _model_line("", {}) == "n/a"
    assert _model_line("Qwen4-35B.gguf", None) == "Model   Qwen4-35B.gguf"
    assert (
        _model_line("Qwen4-35B.gguf", _PROPS)
        == "Model   Qwen4-35B.gguf · Q4_K_XL · b13230-abc123 · ctx 2048"
    )
    # Props-only (no name yet or name fetch failed): the parts still render.
    assert _model_line(None, {"model_ftype": "Q4_K_XL"}) == "Model   Q4_K_XL"
    assert _model_line(None, {"default_generation_settings": {"n_ctx": 4096}}) == "Model   ctx 4096"
    # Defensive extraction: wrong-typed, empty, and bool values are skipped.
    bad_props: dict[str, Any] = {
        "model_ftype": 42,
        "build_info": "",
        "default_generation_settings": {"n_ctx": True},
    }
    assert _model_line("", bad_props) == "n/a"
    # Absent n_ctx or non-dict settings contribute no ctx part.
    assert _model_line("m", {"default_generation_settings": {}}) == "Model   m"
    assert _model_line("m", {"default_generation_settings": "nope"}) == "Model   m"


def test_format_slot_row() -> None:
    """Per-slot rows render every field; missing integers become ``n/a``."""
    assert _format_slot_row(_SLOT_DECODE) == "slot 0 · decode · 429/2048 · dec 396 · cache 128"
    sparse = dataclasses.replace(
        _SLOT_DECODE,
        context_tokens=None,
        ctx_size=None,
        decoded_tokens=None,
        cached_tokens=None,
    )
    assert _format_slot_row(sparse) == "slot 0 · decode · n/a/n/a · dec n/a · cache n/a"


def test_props_enrich_model_line(tmp_path: Path) -> None:
    """A working props fetcher enriches the model line; it receives the server URL."""
    sampler = _FixedSampler(_fixed_sample())
    seen_urls: list[str] = []

    def props_fetcher(url: str) -> dict[str, Any] | None:
        seen_urls.append(url)
        return dict(_PROPS)

    async def scenario() -> None:
        app = QwenmonTui(
            _config(tmp_path),
            sampler,
            model_fetcher=lambda url: "Qwen4-35B.gguf",
            props_fetcher=props_fetcher,
        )
        async with app.run_test() as pilot:
            await _wait_until(lambda: "ctx 2048" in _field_text(app, "model"))
            await pilot.pause()
            assert (
                _field_text(app, "model")
                == "Model   Qwen4-35B.gguf · Q4_K_XL · b13230-abc123 · ctx 2048"
            )
            assert seen_urls == ["http://localhost:8080"]
            assert app.is_running

    asyncio.run(scenario())


async def _assert_model_line_name_only(
    tmp_path: Path, props_fetcher: Callable[[str], dict[str, Any] | None]
) -> None:
    """Run the app with a working name fetcher and one props path; assert name-only line."""
    sampler = _FixedSampler(_fixed_sample())
    app = QwenmonTui(
        _config(tmp_path),
        sampler,
        model_fetcher=lambda url: "Qwen4-35B.gguf",
        props_fetcher=props_fetcher,
    )
    async with app.run_test() as pilot:
        await _wait_until(lambda: "Qwen4-35B.gguf" in _field_text(app, "model"))
        await pilot.pause()
        # No props parts land: the line stays name-only.
        assert _field_text(app, "model") == "Model   Qwen4-35B.gguf"
        assert app.is_running


def test_props_fetcher_failure_keeps_name_only(tmp_path: Path) -> None:
    """A raising or ``None`` props fetcher leaves the name-only model line; app runs."""
    asyncio.run(_assert_model_line_name_only(tmp_path, _raising_props_fetcher))
    asyncio.run(_assert_model_line_name_only(tmp_path, lambda url: None))


def test_model_line_props_only_when_name_fetcher_fails(tmp_path: Path) -> None:
    """A failing model fetcher does not block the props parts: quant · build · ctx render."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(
            _config(tmp_path),
            sampler,
            model_fetcher=_raising_fetcher,
            props_fetcher=lambda url: dict(_PROPS),
        )
        async with app.run_test() as pilot:
            await _wait_until(lambda: "ctx 2048" in _field_text(app, "model"))
            await pilot.pause()
            assert _field_text(app, "model") == "Model   Q4_K_XL · b13230-abc123 · ctx 2048"
            assert app.is_running

    asyncio.run(scenario())


def test_panel_titles_carry_hardware_names(tmp_path: Path) -> None:
    """Injected name readers title the GPU/System panels with the shortened names, read once."""
    sampler = _FixedSampler(_fixed_sample())
    reads: list[str] = []

    def cpu_reader() -> str | None:
        reads.append("cpu")
        return "AMD Ryzen 5 5600X 6-Core Processor"

    def gpu_reader() -> str | None:
        reads.append("gpu")
        return "Navi 32 [Radeon RX 7700 XT / 7800 XT]"

    async def scenario() -> None:
        app = QwenmonTui(
            _config(tmp_path),
            sampler,
            cpu_name_reader=cpu_reader,
            gpu_name_reader=gpu_reader,
        )
        async with app.run_test() as pilot:
            # Titles are set in on_mount from the synchronous name reads.
            assert app.query_one("#gpu-panel").border_title == "Radeon RX 7700 XT"
            assert app.query_one("#system-panel").border_title == "AMD Ryzen 5 5600X"
            # The llama-server title is unaffected by the hardware names.
            assert app.query_one("#llm-panel").border_title == "llama-server (:8080)"
            # Each reader ran exactly once at mount (no re-reads while running).
            assert sorted(reads) == ["cpu", "gpu"]
            await _await_first_sample(app)
            await pilot.pause()
            assert app.is_running

    asyncio.run(scenario())


def _raising_name_reader() -> str | None:
    """Fake hardware-name reader that always raises, exercising the suppress path."""
    msg = "simulated name read failure"
    raise RuntimeError(msg)


@pytest.mark.parametrize(
    ("cpu_reader", "gpu_reader"),
    [
        pytest.param(lambda: None, lambda: None, id="none"),
        pytest.param(lambda: "", lambda: "", id="empty"),
        pytest.param(_raising_name_reader, _raising_name_reader, id="raising"),
    ],
)
def test_panel_titles_fall_back_on_unusable_names(
    tmp_path: Path,
    cpu_reader: Callable[[], str | None],
    gpu_reader: Callable[[], str | None],
) -> None:
    """``None``/empty/raising readers degrade to ``GPU``/``System`` titles; the app still runs."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(
            _config(tmp_path),
            sampler,
            cpu_name_reader=cpu_reader,
            gpu_name_reader=gpu_reader,
        )
        async with app.run_test() as pilot:
            assert app.query_one("#gpu-panel").border_title == "GPU"
            assert app.query_one("#system-panel").border_title == "System"
            # The app runs normally: samples still render after the failed lookups.
            await _await_first_sample(app)
            await pilot.pause()
            assert "85.5%" in _field_text(app, "gpu-util")
            assert app.is_running

    asyncio.run(scenario())


def test_layout_structure(tmp_path: Path) -> None:
    """GPU and System panels share the top row; the llama-server panel spans below.

    Each section panel is a frame carrying its title in the top border
    (``Widget.border_title``): GPU, System, and the server label derived from
    the metrics URL.
    """
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test():
            assert app.query("#panels #gpu-panel")
            assert app.query("#panels #system-panel")
            assert not app.query("#panels #llm-panel")
            assert app.query("#llm-panel #model")
            assert app.query_one("#gpu-panel").border_title == "GPU"
            assert app.query_one("#system-panel").border_title == "System"
            assert app.query_one("#llm-panel").border_title == "llama-server (:8080)"
            for widget_id in ("cpu", "cpu-temp", "ram", "swap"):
                assert app.query(f"#system-panel #{widget_id}"), widget_id
            # VRAM/RAM render as block bars on their readout rows: no sparklines.
            assert not app.query("#gpu-panel #spark-vram")
            assert not app.query("#gpu-panel #spark-fan")
            assert app.query("#system-panel #spark-cpu")
            assert not app.query("#system-panel #spark-ram")
            # CPU temp is a readout like GPU temp: no sparkline for it either.
            assert not app.query("#system-panel #spark-cpu-temp")

    asyncio.run(scenario())


def test_full_bleed_chrome_with_padded_content(tmp_path: Path) -> None:
    """Chrome is full-bleed (Header/Footer flush against the screen edges) while
    the ``#content`` wrapper keeps the 1-row/2-col inset for the dashboard body.

    Textual 8.2.8's default (non-``tall``) ``Header`` is 1 row high, pinned here
    so the body's expected y (header + 1 padding row) is exact. Deleting the
    ``#content { padding: 1 2; }`` rule must fail this test: ``#panels`` would
    lose its x==2 inset and width-76 constraint.
    """
    sampler = _FixedSampler(_fixed_sample())
    header_height = 1  # installed Textual 8.2.8 default, verified empirically

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await pilot.pause()
            # No Screen padding anymore: the content region is the full screen.
            content = app.screen.content_region
            assert (content.x, content.y, content.width, content.height) == (0, 0, 80, 24)
            header = app.query_one(Header)
            footer = app.query_one(Footer)
            # Header docks flush against the top edge, full width.
            assert (header.region.x, header.region.y) == (0, 0)
            assert header.region.width == 80
            assert header.region.height == header_height
            # Footer docks flush against the bottom edge, full width.
            assert footer.region.x == 0
            assert footer.region.width == 80
            assert footer.region.y + footer.region.height == 24
            # The body keeps its inset inside the padded #content wrapper:
            # 2 columns left/right, 1 padding row below the header.
            panels = app.query_one("#panels")
            assert panels.region.x == 2
            assert panels.region.y == header_height + 1
            assert panels.region.width == 80 - 2 * 2
            llm = app.query_one("#llm-panel", Vertical)
            assert llm.region.width == 80 - 2 * 2

    asyncio.run(scenario())


def test_header_footer_widgets_present(tmp_path: Path) -> None:
    """The standard Header and Footer widgets are composed, with the right chrome."""
    sampler = _FixedSampler(_fixed_sample())

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.query_one(Header) is not None
            footer = app.query_one(Footer)
            assert footer is not None
            # The Footer renders the quit binding and the interval picker
            # binding from BINDINGS (keys "q" and "i"). Textual 8.2 exposes
            # binding keys as FooterKey child widgets; the command-palette
            # hint stays hidden (show_command_palette=False).
            key_texts = []
            for key_widget in footer.query("FooterKey"):
                rendered = key_widget.render()
                plain = getattr(rendered, "plain", rendered)
                assert isinstance(plain, str)
                key_texts.append(plain)
            assert any("q" in text for text in key_texts), key_texts
            assert any("i" in text for text in key_texts), key_texts
            # The clock is disabled (show_clock=False): Textual composes a
            # HeaderClockSpace placeholder instead of a HeaderClock child.
            assert not app.query("HeaderClock")
            assert app.query("HeaderClockSpace")

    asyncio.run(scenario())


def test_format_bytes() -> None:
    assert format_bytes(None) == "n/a"
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1023) == "1023 B"
    assert format_bytes(1024) == "1.0 KiB"
    assert format_bytes(1024**2) == "1.0 MiB"
    assert format_bytes(4563402752) == "4.2 GiB"
    assert format_bytes(12884901888) == "12.0 GiB"
    assert format_bytes(1024**4) == "1.0 TiB"


def test_format_percent() -> None:
    assert format_percent(None) == "n/a"
    assert format_percent(0.0) == "0.0%"
    assert format_percent(85.5) == "85.5%"
    assert format_percent(12.34) == "12.3%"
    assert format_percent(100) == "100.0%"


def test_format_float() -> None:
    assert format_float(None, 2) == "n/a"
    assert format_float(0.0, 2) == "0.00"
    assert format_float(95.26, 2) == "95.26"
    assert format_float(3.14159, 4) == "3.1416"
    assert format_float(-1.5, 1) == "-1.5"
