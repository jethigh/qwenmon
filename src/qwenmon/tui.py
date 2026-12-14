"""Read-only terminal dashboard for live GPU, system, and llama-server samples.

Textual is imported here and ONLY here (ADR 0003); the daemon core stays
stdlib-only. This module never writes to the JSONL log — ADR 0002 governs
logging, and the TUI is display-only.

Layout: a header row (sample timestamp · metrics status), a GPU panel and a
llama-server panel side by side with 60-sample sparklines, a CPU/RAM/swap
system strip, and a Config-derived footer with the quit hint.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urlparse

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Sparkline, Static

from qwenmon.config import Config, parse_args
from qwenmon.metrics import MetricsClient
from qwenmon.sampler import Sample, Sampler

_NA = "n/a"
_WORKING = "working…"
_BAR_WIDTH = 10
_BAR_FILLED = "█"
_BAR_EMPTY = "░"
_HISTORY_WINDOW = 60


class _TuiSampler(Protocol):
    """The single method the TUI needs from a sampler.

    ``Sampler`` satisfies this structurally; tests inject fakes.
    """

    def collect_sample(self, now_utc: datetime) -> Sample: ...


def _utc_now() -> datetime:
    """Default clock: current time as an aware UTC datetime."""
    return datetime.now(UTC)


def format_bytes(value: int | None) -> str:
    """Format a byte count with binary units (B, KiB, MiB, GiB, TiB, PiB).

    Values below 1024 render as plain bytes; larger values are scaled with one
    decimal place. ``None`` (unavailable source) renders as ``n/a``.
    """
    if value is None:
        return _NA
    if value < 1024:
        return f"{value} B"
    scaled = float(value)
    unit = "B"
    for candidate in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        scaled /= 1024
        unit = candidate
        if scaled < 1024:
            break
    return f"{scaled:.1f} {unit}"


def format_percent(value: float | None) -> str:
    """Format a percentage with one decimal place; ``None`` renders as ``n/a``."""
    if value is None:
        return _NA
    return f"{value:.1f}%"


def format_float(value: float | None, digits: int) -> str:
    """Format a float with the given number of digits; ``None`` renders as ``n/a``."""
    if value is None:
        return _NA
    return f"{value:.{digits}f}"


def _format_int(value: int | None) -> str:
    """Format an integer count; ``None`` renders as ``n/a``."""
    if value is None:
        return _NA
    return str(value)


def _bar(percent: float | None) -> str:
    """Unicode block bar for a 0-100 percent value; ``None`` renders as ``n/a``."""
    if percent is None:
        return _NA
    clamped = max(0.0, min(100.0, percent))
    filled = round(clamped / 100 * _BAR_WIDTH)
    return _BAR_FILLED * filled + _BAR_EMPTY * (_BAR_WIDTH - filled)


def _ratio_percent(used: int | None, total: int | None) -> float | None:
    """Derive a used/total percent; ``None`` when either side is missing or non-positive."""
    if used is None or total is None or total <= 0:
        return None
    return used / total * 100


def _mem_used_bytes(sample: Sample) -> int | None:
    """Used RAM as total minus available; ``None`` when either field is missing."""
    if sample.mem_total_bytes is None or sample.mem_available_bytes is None:
        return None
    return sample.mem_total_bytes - sample.mem_available_bytes


def _is_busy(sample: Sample) -> bool:
    """True when the ``requests_processing`` gauge shows more than zero in-flight requests."""
    busy = sample.requests_processing
    return busy is not None and busy > 0


def _metrics_status(sample: Sample) -> str:
    """Derive the metrics-endpoint status line: ``unreachable``, ``ok · busy (N)`` or ``ok · idle``.

    ``unreachable`` when none of the four LLM delta fields (tokens/sec, prompt
    tokens/sec, prompt Δ, predicted Δ) is present. Otherwise the endpoint is
    reachable: ``ok · busy (N)`` when the ``requests_processing`` gauge shows
    more than zero in-flight requests, else ``ok · idle``.

    First-tick caveat: ``Sampler`` computes deltas against its previous scrape,
    so the very first sample after start always carries ``None`` deltas even
    when the endpoint is reachable; the status line may briefly read
    ``unreachable`` until the second tick.
    """
    fields = (
        sample.tokens_per_second,
        sample.prompt_tokens_per_second,
        sample.prompt_tokens_delta,
        sample.predicted_tokens_delta,
    )
    if not any(value is not None for value in fields):
        return "unreachable"
    if _is_busy(sample):
        return f"ok · busy ({sample.requests_processing})"
    return "ok · idle"


def _format_rate(value: float | None, busy: bool) -> str:
    """Format an LLM rate readout with the busy placeholder rule.

    ``None`` (endpoint unreachable or field missing) renders as ``n/a``. When
    the server is busy (``requests_processing > 0``) and the rate is exactly
    0.0, render ``working…``: on this llama-server build the consumed counters
    AND the time accumulators flush only at phase completion, so no live
    mid-generation rate exists in ``/metrics`` and ``0.00`` would be a lie.
    Flush ticks carry the true accumulator-normalized rate and render as-is.
    Idle + 0.0 renders ``0.00`` — honest, nothing in flight.
    """
    if value is None:
        return _NA
    if busy and value == 0.0:
        return _WORKING
    return f"{value:.2f}"


def _format_delta(value: int | None) -> str:
    """Format a token-delta count with an explicit sign (``+512``); ``None`` renders as ``n/a``."""
    if value is None:
        return _NA
    return f"{value:+d}"


def _format_sample_time(sample: Sample) -> str:
    """Header clock for the sample timestamp: compact ``HH:MM:SS UTC``.

    The header shows the sample timestamp in a compact clock form; the full
    ISO-8601 timestamp (with date and microseconds) remains in the JSONL log
    of record. Sample timestamps are UTC (the daemon clock is aware UTC).
    """
    return f"{sample.timestamp:%H:%M:%S} UTC"


def _server_label(metrics_url: str) -> str:
    """LLM panel heading derived from the metrics URL, e.g. ``llama-server (:8080)``."""
    try:
        port = urlparse(metrics_url).port
    except ValueError:
        port = None
    if port is not None:
        return f"llama-server (:{port})"
    return "llama-server"


def _footer_text(config: Config) -> str:
    """Footer line derived from Config: GPU sysfs dir · metrics URL · interval · quit hint.

    The GPU path renders as its last two components (``card1/device``) so the
    footer stays within the dashboard width; the full path comes from
    ``--gpu-path``/``QWENMON_GPU_PATH``.
    """
    gpu = config.gpu_path
    gpu_label = "/".join(gpu.parts[-2:]) if len(gpu.parts) >= 2 else gpu.name
    return f"{gpu_label} · {config.metrics_url} · interval {config.interval:g} s · q quit"


class QwenmonTui(App):
    """Bordered dashboard: header, GPU | llama-server panels, system strip, footer.

    A single background worker thread polls the injected sampler every
    ``config.interval`` seconds and posts each ``Sample`` to the UI thread via
    ``call_from_thread``. The sampler is touched only by that worker, so no
    locking is needed. Every collect/post failure is swallowed: the UI keeps
    running and stale or placeholder (``n/a``) fields remain on screen.

    Sparkline history (tokens/s, prompt tok/s, GPU util) is appended on the UI
    thread inside ``_apply_sample`` — a single writer, no locking. Bounded
    ``deque`` objects cap the history at ``_HISTORY_WINDOW`` samples. ``None``
    source values are skipped: a failed source is not zero activity and must
    not become a history point. Sparklines carry raw values — 0.0 during a
    frozen tick is real data (the burst pattern is the point); the
    ``working…`` placeholder applies only to the numeric readouts.
    """

    TITLE = "qwenmon"

    BINDINGS = [Binding("q", "quit", "Quit", priority=True)]

    CSS = """
    Static {
        width: auto;
    }
    #header-row,
    #panels,
    #system-strip,
    #delta-row,
    #gpu-panel,
    #llm-panel {
        height: auto;
    }
    #metrics-status {
        width: 1fr;
        text-align: right;
    }
    #gpu-panel,
    #llm-panel {
        width: 1fr;
    }
    .sparkline-row {
        height: 1;
    }
    .sparkline-row Sparkline {
        width: 1fr;
    }
    #predicted-delta {
        margin-left: 3;
    }
    .strip-sep {
        margin: 0 1;
    }
    """

    def __init__(
        self,
        config: Config,
        sampler: _TuiSampler,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._sampler = sampler
        self._clock: Callable[[], datetime] = clock if clock is not None else _utc_now
        self._sample: Sample | None = None
        self._stop = threading.Event()
        self._gpu_util_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)
        self._tokens_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)
        self._prompt_tokens_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)

    def compose(self) -> ComposeResult:
        with Horizontal(id="header-row"):
            yield Static(_NA, id="timestamp")
            yield Static(_NA, id="metrics-status")
        with Horizontal(id="panels"):
            with Vertical(id="gpu-panel"):
                yield Static("GPU", classes="panel-title")
                yield Static(_NA, id="gpu-util")
                yield self._sparkline_row("spark-gpu-util")
                yield Static(_NA, id="vram")
                yield Static(_NA, id="gpu-temp")
                yield Static(_NA, id="fan")
            with Vertical(id="llm-panel"):
                yield Static(_server_label(self._config.metrics_url), classes="panel-title")
                yield Static(_NA, id="tokens")
                yield self._sparkline_row("spark-tokens")
                yield Static(_NA, id="prompt-tokens")
                yield self._sparkline_row("spark-prompt-tokens")
                with Horizontal(id="delta-row"):
                    yield Static(_NA, id="prompt-delta")
                    yield Static(_NA, id="predicted-delta")
        with Horizontal(id="system-strip"):
            yield Static(_NA, id="cpu")
            yield Static("·", classes="strip-sep")
            yield Static(_NA, id="ram")
            yield Static("·", classes="strip-sep")
            yield Static(_NA, id="swap")
        yield Static(_footer_text(self._config), id="footer")

    @staticmethod
    def _sparkline_row(sparkline_id: str) -> Horizontal:
        """A sparkline line: the rolling-history widget plus its window-length label."""
        return Horizontal(
            Sparkline(id=sparkline_id),
            Static(f"{_HISTORY_WINDOW} s"),
            classes="sparkline-row",
        )

    def on_mount(self) -> None:
        self._sampling_loop()

    @work(thread=True, exclusive=True)
    def _sampling_loop(self) -> None:
        """Poll the sampler until shutdown; failures degrade to placeholder fields.

        Sleeps via the stop event so ``on_unmount`` can wake the worker and let
        the executor join it promptly instead of blocking interpreter shutdown.
        """
        while not self._stop.is_set():
            sample: Sample | None = None
            try:
                sample = self._sampler.collect_sample(self._clock())
            except Exception:
                sample = None
            if sample is not None:
                try:
                    self.call_from_thread(self._apply_sample, sample)
                except Exception:
                    # The app is shutting down; stop polling quietly.
                    return
            if self._stop.wait(self._config.interval):
                return

    def on_unmount(self) -> None:
        """Signal the sampling worker to stop as the app shuts down."""
        self._stop.set()

    def _apply_sample(self, sample: Sample) -> None:
        """UI-thread callback: store the sample, append history, repaint fields.

        History appends happen here (UI thread, single writer — the worker
        thread only collects and posts). ``None`` values are skipped: a failed
        source is not zero activity, so it never becomes a history point.
        """
        self._sample = sample
        self._append_history(sample)
        self._refresh_display()

    def _append_history(self, sample: Sample) -> None:
        """Append non-None history points to the three bounded sparkline deques.

        The ``deque(maxlen=...)`` objects cap history at ``_HISTORY_WINDOW``
        samples (oldest points evicted). Sparkline data is re-published as a
        fresh list on every append so the reactive widget refreshes.
        """
        if sample.gpu_util_percent is not None:
            self._gpu_util_history.append(sample.gpu_util_percent)
        if sample.tokens_per_second is not None:
            self._tokens_history.append(sample.tokens_per_second)
        if sample.prompt_tokens_per_second is not None:
            self._prompt_tokens_history.append(sample.prompt_tokens_per_second)
        self.query_one("#spark-gpu-util", Sparkline).data = list(self._gpu_util_history)
        self.query_one("#spark-tokens", Sparkline).data = list(self._tokens_history)
        self.query_one("#spark-prompt-tokens", Sparkline).data = list(self._prompt_tokens_history)

    def _refresh_display(self) -> None:
        """Repaint all field widgets from the latest sample, if any."""
        sample = self._sample
        if sample is None:
            return
        busy = _is_busy(sample)
        vram_bar = _bar(_ratio_percent(sample.vram_used_bytes, sample.vram_total_bytes))
        vram_used = format_bytes(sample.vram_used_bytes)
        vram_total = format_bytes(sample.vram_total_bytes)
        lines = {
            "gpu-util": f"util   {_bar(sample.gpu_util_percent)}  "
            f"{format_percent(sample.gpu_util_percent)}",
            "vram": f"VRAM   {vram_bar}  {vram_used}/{vram_total}",
            "gpu-temp": f"temp   {format_float(sample.gpu_temp_celsius, 1)} °C",
            "fan": f"fan    {_format_int(sample.fan_rpm)} RPM · "
            f"{format_percent(sample.fan_percent)}",
            "tokens": f"tokens/s   {_format_rate(sample.tokens_per_second, busy)}",
            "prompt-tokens": f"prompt/s   {_format_rate(sample.prompt_tokens_per_second, busy)}",
            "prompt-delta": f"Δ prompt {_format_delta(sample.prompt_tokens_delta)}",
            "predicted-delta": f"Δ gen {_format_delta(sample.predicted_tokens_delta)}",
            "cpu": f"CPU {format_percent(sample.cpu_percent)}",
            "ram": f"RAM {format_bytes(_mem_used_bytes(sample))}/"
            f"{format_bytes(sample.mem_available_bytes)}",
            "swap": f"Swap {format_bytes(sample.swap_free_bytes)} free",
            "timestamp": _format_sample_time(sample),
            "metrics-status": _metrics_status(sample),
        }
        for field_id, line in lines.items():
            self.query_one(f"#{field_id}", Static).update(line)


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m qwenmon.tui``; always returns 0.

    Shares the daemon's CLI parser, so ``--output`` is accepted but ignored:
    the TUI only displays live samples and never writes to the JSONL log.
    """
    cfg = parse_args(argv)
    sampler = Sampler(cfg, MetricsClient())
    QwenmonTui(cfg, sampler).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
