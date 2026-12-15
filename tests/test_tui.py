"""Headless tests for the Textual TUI dashboard: fixed samples via the pilot harness.

No real terminal, no live sysfs/proc/network: the sampler is injected as a
fake and the app runs through Textual's ``run_test()`` pilot inside
``asyncio.run`` (no async pytest plugin needed).
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from textual.containers import Vertical
from textual.widgets import Footer, Header, OptionList, Sparkline, Static

from qwenmon.config import Config
from qwenmon.sampler import Sample
from qwenmon.tui import (
    _HISTORY_WINDOW,
    QwenmonTui,
    _bar,
    _format_delta,
    _format_rate,
    _format_sample_time,
    _is_busy,
    _metrics_status,
    _server_label,
    format_bytes,
    format_float,
    format_percent,
)

_SAMPLE_TIMESTAMP = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def _fixed_sample(**overrides: object) -> Sample:
    """A fully populated sample with realistic values; fields overridable by keyword."""
    base: dict = {
        "timestamp": _SAMPLE_TIMESTAMP,
        "gpu_util_percent": 85.5,
        "vram_used_bytes": 4563402752,  # ~4.2 GiB
        "vram_total_bytes": 12884901888,  # 12.0 GiB
        "gpu_temp_celsius": 58.5,
        "fan_rpm": 1850,
        "fan_percent": 46.3,
        "cpu_percent": 12.5,
        "mem_total_bytes": 33535873024,  # 32749876 kB in bytes
        "mem_available_bytes": 25179258880,  # 24589120 kB in bytes
        "swap_free_bytes": 7169263616,  # 7001234 kB in bytes
        "tokens_per_second": 95.26,
        "prompt_tokens_per_second": 409.6,
        "prompt_tokens_delta": 512,
        "predicted_tokens_delta": 2048,
        "requests_processing": 2,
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
        "fan_rpm": None,
        "fan_percent": None,
        "cpu_percent": None,
        "mem_total_bytes": None,
        "mem_available_bytes": None,
        "swap_free_bytes": None,
        "tokens_per_second": None,
        "prompt_tokens_per_second": None,
        "prompt_tokens_delta": None,
        "predicted_tokens_delta": None,
        "requests_processing": None,
    }
    fields.update(overrides)
    return _fixed_sample(**fields)


class _FixedSampler:
    """Fake sampler returning one immutable sample; counts calls."""

    def __init__(self, sample: Sample) -> None:
        self._sample = sample
        self.calls = 0

    def collect_sample(self, now_utc: datetime) -> Sample:
        self.calls += 1
        return self._sample


class _RaisingSampler:
    """Fake sampler that always raises, exercising the worker exception path."""

    def __init__(self) -> None:
        self.calls = 0

    def collect_sample(self, now_utc: datetime) -> Sample:
        self.calls += 1
        msg = "simulated source failure"
        raise RuntimeError(msg)


def _config(tmp_path: Path, interval: float = 0.01) -> Config:
    """Config with a tiny interval so the worker loop never stalls tests.

    A large interval (e.g. 3600.0) makes the worker post exactly one sample,
    which lets sparkline tests feed further samples directly without racing
    the worker thread.
    """
    return Config(
        metrics_url="http://localhost:8080/metrics",
        interval=interval,
        output=tmp_path / "qwenmon.jsonl",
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
            assert "58.5 °C" in _field_text(app, "gpu-temp")
            assert "1850 RPM" in _field_text(app, "fan")
            assert "46.3%" in _field_text(app, "fan")
            # llama-server panel
            assert "95.26" in _field_text(app, "tokens")
            assert "409.60" in _field_text(app, "prompt-tokens")
            assert "512" in _field_text(app, "prompt-delta")
            assert "2048" in _field_text(app, "predicted-delta")
            # system strip
            assert "12.5%" in _field_text(app, "cpu")
            assert "7.8 GiB" in _field_text(app, "ram")
            assert "23.5 GiB" in _field_text(app, "ram")
            # The RAM readout row carries a block bar (~25% → 2-3/10 filled).
            assert "█" in _field_text(app, "ram")
            assert "6.7 GiB" in _field_text(app, "swap")
            # header subtitle: sample timestamp · metrics status
            assert "12:00:00 UTC" in app.sub_title
            assert "ok · busy (2)" in app.sub_title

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
                "ram",
                "swap",
                "tokens",
                "prompt-tokens",
                "prompt-delta",
                "predicted-delta",
            ):
                text = _field_text(app, field_id)
                assert "n/a" in text, f"{field_id} should render n/a, got {text!r}"
            # The timestamp is always present, even in an all-None sample.
            assert "12:00:00 UTC" in app.sub_title
            assert app.is_running

    asyncio.run(scenario())


def test_busy_zero_rate_renders_working(tmp_path: Path) -> None:
    """Busy server with 0.0 rates shows ``working…`` — 0.00 would be a lie."""
    sample = _fixed_sample(
        tokens_per_second=0.0, prompt_tokens_per_second=0.0, requests_processing=1
    )
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "working…" in _field_text(app, "tokens"))
            await pilot.pause()
            assert "working…" in _field_text(app, "tokens")
            assert "working…" in _field_text(app, "prompt-tokens")
            assert app.sub_title == "12:00:00 UTC · ok · busy (1)"

    asyncio.run(scenario())


def test_idle_zero_rate_renders_zero(tmp_path: Path) -> None:
    """Idle server with 0.0 rates shows the honest ``0.00``, never ``working…``."""
    sample = _fixed_sample(
        tokens_per_second=0.0, prompt_tokens_per_second=0.0, requests_processing=0
    )
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "0.00" in _field_text(app, "tokens"))
            await pilot.pause()
            assert "0.00" in _field_text(app, "tokens")
            assert "0.00" in _field_text(app, "prompt-tokens")
            assert "working…" not in _field_text(app, "tokens")
            assert app.sub_title == "12:00:00 UTC · ok · idle"

    asyncio.run(scenario())


def test_busy_flush_tick_rate_passthrough(tmp_path: Path) -> None:
    """A busy server reporting a flush-tick rate (> 0) shows the true value."""
    sample = _fixed_sample(
        tokens_per_second=20.97, prompt_tokens_per_second=0.0, requests_processing=1
    )
    sampler = _FixedSampler(sample)

    async def scenario() -> None:
        app = QwenmonTui(_config(tmp_path), sampler)
        async with app.run_test() as pilot:
            await _wait_until(lambda: "20.97" in _field_text(app, "tokens"))
            await pilot.pause()
            assert "20.97" in _field_text(app, "tokens")
            assert "working…" not in _field_text(app, "tokens")
            # The prompt-side rate is still a frozen 0.0 while busy.
            assert "working…" in _field_text(app, "prompt-tokens")

    asyncio.run(scenario())


def test_metrics_status_variants() -> None:
    """The status line distinguishes busy, idle, and unreachable endpoints."""
    assert _metrics_status(_fixed_sample()) == "ok · busy (2)"
    assert _metrics_status(_fixed_sample(requests_processing=0)) == "ok · idle"
    assert _metrics_status(_fixed_sample(requests_processing=None)) == "ok · idle"
    assert _metrics_status(_all_none_sample()) == "unreachable"
    # unreachable wins over a busy gauge: without any delta field there is
    # no confirmed scrape to report activity from.
    assert _metrics_status(_all_none_sample(requests_processing=1)) == "unreachable"


def test_format_rate_rule() -> None:
    """The busy placeholder rule: None > working… > value; idle 0.0 stays honest."""
    # None (unreachable source) beats the busy placeholder.
    assert _format_rate(None, busy=True) == "n/a"
    assert _format_rate(None, busy=False) == "n/a"
    # Busy + exactly 0.0 → placeholder (counters flush at phase completion).
    assert _format_rate(0.0, busy=True) == "working…"
    # Idle + 0.0 → honest zero.
    assert _format_rate(0.0, busy=False) == "0.00"
    # Any positive rate renders as-is, busy or not (flush-tick passthrough).
    assert _format_rate(20.97, busy=True) == "20.97"
    assert _format_rate(95.26, busy=False) == "95.26"


def test_is_busy() -> None:
    """Busy is exactly ``requests_processing > 0``; None or 0 is not busy."""
    assert _is_busy(_fixed_sample())
    assert not _is_busy(_fixed_sample(requests_processing=0))
    assert not _is_busy(_fixed_sample(requests_processing=None))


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
            # The fetcher receives the configured metrics URL.
            assert seen_urls == ["http://localhost:8080/metrics"]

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
            for widget_id in ("cpu", "ram", "swap"):
                assert app.query(f"#system-panel #{widget_id}"), widget_id
            # VRAM/RAM render as block bars on their readout rows: no sparklines.
            assert not app.query("#gpu-panel #spark-vram")
            assert not app.query("#gpu-panel #spark-fan")
            assert app.query("#system-panel #spark-cpu")
            assert not app.query("#system-panel #spark-ram")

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
