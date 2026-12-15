"""Read-only terminal dashboard for live GPU, system, and llama-server samples.

Textual is imported here and ONLY here (ADR 0003); the daemon core stays
stdlib-only. This module never writes to the JSONL log — ADR 0002 governs
logging, and the TUI is display-only.

Layout: full-bleed chrome — a Textual ``Header`` whose subtitle carries the
sample timestamp and metrics status hugs the top edge, a Textual ``Footer``
rendering the quit binding and the live refresh interval (``i`` opens a modal
picker over the fixed presets) hugs the bottom edge; between them a padded
content wrapper holds the dashboard body: a top row with the GPU panel and the
CPU/RAM/swap System panel side by side, and a full-width llama-server panel
below (model line plus 60-sample sparklines). Each section panel is framed
(rounded, ``$primary``) with its title centered in the top border.
"""

from __future__ import annotations

import dataclasses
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
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, OptionList, Sparkline, Static

from qwenmon.config import Config, parse_args
from qwenmon.metrics import MetricsClient, fetch_model_name
from qwenmon.sampler import Sample, Sampler

_NA = "n/a"
_WORKING = "working…"
_BAR_WIDTH = 10
_BAR_FILLED = "█"
_BAR_EMPTY = "░"
_HISTORY_WINDOW = 60
_INTERVAL_PRESETS: tuple[float, ...] = (1.0, 5.0, 10.0, 15.0, 30.0, 60.0)
_INTERVAL_SLICE = 0.25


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


class IntervalPicker(ModalScreen[float | None]):
    """Modal panel picking the refresh interval from the fixed presets.

    Dismisses with the chosen seconds value, or ``None`` on cancel (escape).
    ``on_mount`` pre-highlights the current interval when it is one of the
    presets; otherwise the OptionList default stands. Selecting an option
    (keyboard enter or mouse click — both post ``OptionSelected``) dismisses
    with ``_INTERVAL_PRESETS[event.option_index]``.
    """

    BINDINGS = [Binding("escape", "dismiss", "Cancel", priority=True)]

    CSS = """
    IntervalPicker {
        align: center middle;
    }
    #interval-panel {
        width: auto;
        height: auto;
        border: round $primary;
        border-title-align: center;
        border-title-color: $text;
        padding: 0 2;
    }
    """

    def __init__(self, current: float) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="interval-panel"):
            yield OptionList(
                *[f"{preset:g} s" for preset in _INTERVAL_PRESETS], id="interval-options"
            )
            yield Static("↑↓ choose · enter set · esc cancel", id="interval-hint")

    def on_mount(self) -> None:
        self.query_one("#interval-panel").border_title = "Refresh interval"
        try:
            index = _INTERVAL_PRESETS.index(self._current)
        except ValueError:
            # Off-preset start (e.g. --interval 2.5): leave the OptionList
            # default highlight untouched.
            return
        self.query_one("#interval-options", OptionList).highlighted = index

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """An option was chosen (enter or click): dismiss with its preset value."""
        self.dismiss(_INTERVAL_PRESETS[event.option_index])


class QwenmonTui(App):
    """Framed dashboard: Header chrome, GPU | System panels, llama-server panel,
    Footer chrome.

    The three section panels are rounded frames (``$primary``) whose titles —
    ``GPU``, ``System``, and the server label — sit centered in the top border,
    set in ``on_mount`` via ``Widget.border_title``.

    The ``Header`` subtitle carries the sample timestamp and metrics status
    (via ``App.sub_title``); the ``Footer`` renders the quit binding and the
    live refresh interval from ``BINDINGS`` — the ``i`` binding's description
    is rewritten to ``interval: <N> s`` whenever the interval changes (see
    ``_apply_interval_label``). The command palette hint is hidden (this app
    has none) and the Header's wall-clock is disabled (it would misrepresent
    the sample timestamp).

    A single background worker thread polls the injected sampler every
    ``self._interval`` seconds and posts each ``Sample`` to the UI thread via
    ``call_from_thread``; it waits in slices of at most ``_INTERVAL_SLICE``
    seconds so an interval change picked in the UI applies promptly without
    restarting the worker (single worker preserved — the sampler is touched
    only by that worker, so no locking is needed). The interval itself is a
    plain float attribute: the UI thread writes it (``_apply_interval``), the
    worker only reads it — a single float assignment is GIL-atomic, so no lock
    is needed. Every collect/post failure is swallowed: the UI keeps running
    and stale or placeholder (``n/a``) fields remain on screen.

    An optional one-shot worker (started only when ``model_fetcher`` is not
    ``None``) fetches the served model name once at mount and renders it on
    the llama-server panel's model line; failures or an empty result leave the
    ``n/a`` placeholder. ``model_fetcher`` receives the metrics URL and
    returns ``str | None`` (production wires ``metrics.fetch_model_name``).

    Sparkline history (tokens/s, prompt tok/s, GPU util, CPU) is
    appended on the UI thread inside ``_apply_sample`` — a single
    writer, no locking. Bounded
    ``deque`` objects cap the history at ``_HISTORY_WINDOW`` samples. ``None``
    source values are skipped: a failed source is not zero activity and must
    not become a history point. Sparklines carry raw values — 0.0 during a
    frozen tick is real data (the burst pattern is the point); the
    ``working…`` placeholder applies only to the numeric readouts. VRAM and
    RAM are not sparklines: their rows render a live block bar (``_bar``)
    of the derived used/total percent.
    """

    TITLE = "qwenmon"

    BINDINGS = [
        Binding("q", "quit", "Quit", priority=True),
        Binding("i", "show_interval_picker", "interval", priority=True),
    ]

    CSS = """
    #content {
        padding: 1 2;
    }
    Static {
        width: auto;
    }
    #panels,
    #delta-row,
    #gpu-panel,
    #llm-panel,
    #system-panel {
        height: auto;
    }
    #gpu-panel,
    #system-panel,
    #llm-panel {
        border: round $primary;
        border-title-align: center;
        border-title-color: $text;
        padding: 0 1;
    }
    #gpu-panel {
        width: 1fr;
    }
    #system-panel {
        width: 1fr;
        margin-left: 2;
    }
    #llm-panel {
        width: 1fr;
        margin-top: 1;
    }
    /* One blank line between each direct child row of the three panels;
       the :last-child reset keeps the frame from growing a trailing gap
       above the bottom border (Textual 8.2.8 has no :not()). */
    #gpu-panel > *,
    #system-panel > *,
    #llm-panel > * {
        margin-bottom: 0;
    }
    #gpu-panel > *:last-child,
    #system-panel > *:last-child,
    #llm-panel > *:last-child {
        margin-bottom: 0;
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
    """

    def __init__(
        self,
        config: Config,
        sampler: _TuiSampler,
        model_fetcher: Callable[[str], str | None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._sampler = sampler
        self._model_fetcher = model_fetcher
        self._clock: Callable[[], datetime] = clock if clock is not None else _utc_now
        self._sample: Sample | None = None
        # Mutable runtime interval: starts at config.interval (may be
        # off-preset) and is rewritten by the picker on the UI thread; the
        # sampling worker only reads it (GIL-atomic float, no lock).
        self._interval: float = config.interval
        self._stop = threading.Event()
        self._gpu_util_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)
        self._tokens_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)
        self._prompt_tokens_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)
        self._cpu_history: deque[float] = deque(maxlen=_HISTORY_WINDOW)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Vertical(id="content"):
            with Horizontal(id="panels"):
                with Vertical(id="gpu-panel"):
                    yield Static(_NA, id="gpu-util")
                    yield self._sparkline_row("spark-gpu-util")
                    yield Static(_NA, id="vram")
                    yield Static(_NA, id="gpu-temp")
                    yield Static(_NA, id="fan")
                with Vertical(id="system-panel"):
                    yield Static(_NA, id="cpu")
                    yield self._sparkline_row("spark-cpu")
                    yield Static(_NA, id="ram")
                    yield Static(_NA, id="swap")
            with Vertical(id="llm-panel"):
                yield Static(_NA, id="model")
                yield Static(_NA, id="tokens")
                yield self._sparkline_row("spark-tokens")
                yield Static(_NA, id="prompt-tokens")
                yield self._sparkline_row("spark-prompt-tokens")
                with Horizontal(id="delta-row"):
                    yield Static(_NA, id="prompt-delta")
                    yield Static(_NA, id="predicted-delta")
        yield Footer(show_command_palette=False)

    @staticmethod
    def _sparkline_row(sparkline_id: str) -> Horizontal:
        """A sparkline line: the rolling-history widget plus its window-length label."""
        return Horizontal(
            Sparkline(id=sparkline_id),
            Static(f"{_HISTORY_WINDOW} s"),
            classes="sparkline-row",
        )

    def on_mount(self) -> None:
        self.query_one("#gpu-panel", Vertical).border_title = "GPU"
        self.query_one("#system-panel", Vertical).border_title = "System"
        self.query_one("#llm-panel", Vertical).border_title = _server_label(
            self._config.metrics_url
        )
        self._apply_interval_label()
        self._sampling_loop()
        if self._model_fetcher is not None:
            self._load_model()

    def _apply_interval_label(self) -> None:
        """Rewrite the ``i`` binding's Footer description to the live interval.

        Replaces the entry in the app's runtime bindings map (matched by
        action, not key) with ``dataclasses.replace(binding, description=...)``
        — ``Binding`` is a frozen dataclass — then publishes
        ``Screen.refresh_bindings`` on EVERY screen in the stack: the picker's
        dismiss callback runs before the pop, so refreshing only ``self.screen``
        could target the modal screen and be lost. The signal chain (Textual
        8.2) is ``refresh_bindings`` → ``bindings_updated_signal`` →
        ``Footer.bindings_changed`` → ``recompose``, re-rendering the Footer
        from ``screen.active_bindings`` (which merges the app bindings). Key
        dispatch is unaffected: same key/action, only the description changes.
        """
        label = f"interval: {self._interval:g} s"
        for _key, bindings in self._bindings.key_to_bindings.items():
            for index, binding in enumerate(bindings):
                if binding.action == "show_interval_picker":
                    bindings[index] = dataclasses.replace(binding, description=label)
        for screen in self.screen_stack:
            screen.refresh_bindings()

    def action_show_interval_picker(self) -> None:
        """Open the interval picker modal; apply its result when dismissed."""
        self.push_screen(IntervalPicker(self._interval), callback=self._apply_interval)

    def _apply_interval(self, seconds: float | None) -> None:
        """Picker dismiss callback: ``None`` (escape) is a no-op, else switch cadence."""
        if seconds is None:
            return
        self._interval = seconds
        self._apply_interval_label()

    @work(thread=True, exclusive=True, group="model")
    def _load_model(self) -> None:
        """One-shot worker: fetch the served model name and post it to the UI.

        Runs in its own worker group so its exclusivity cannot cancel the
        sampling worker (exclusive workers cancel their whole group).
        Failures, ``None``, and empty results leave the ``n/a`` placeholder.
        All exceptions are swallowed — including shutdown races on the post —
        mirroring ``_sampling_loop``: the UI keeps running no matter what.
        """
        fetcher = self._model_fetcher
        if fetcher is None:
            return
        try:
            name = fetcher(self._config.metrics_url)
        except Exception:
            return
        if not name:
            return
        try:
            self.call_from_thread(self._apply_model_name, name)
        except Exception:
            # The app is shutting down; drop the result quietly.
            return

    def _apply_model_name(self, name: str) -> None:
        """UI-thread callback: render the fetched model name on the model line."""
        self.query_one("#model", Static).update(f"Model   {name}")

    @work(thread=True, exclusive=True)
    def _sampling_loop(self) -> None:
        """Poll the sampler until shutdown; failures degrade to placeholder fields.

        Waits in slices of at most ``_INTERVAL_SLICE`` seconds so an interval
        change picked in the UI applies promptly without restarting the worker
        (single worker preserved — no concurrent ``Sampler`` access): the
        inner wait breaks out as soon as ``self._interval`` differs from the
        value the wait started with, so the next sample is collected right away
        at the new cadence. Slices subsume short intervals (each slice is
        ``min(_INTERVAL_SLICE, target - slept)``), so ``interval=0.01`` behaves
        like a plain short wait. Sleeps via the stop event so ``on_unmount``
        can wake the worker and let the executor join it promptly instead of
        blocking interpreter shutdown.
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
            target = self._interval
            slept = 0.0
            while not self._stop.is_set() and slept < target and self._interval == target:
                step = min(_INTERVAL_SLICE, target - slept)
                if self._stop.wait(step):
                    return
                slept += step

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
        """Append non-None history points to the bounded sparkline deques.

        Sparklines: tokens/s, prompt tok/s, GPU util, CPU — VRAM and RAM are
        block bars on their readout lines (see ``_bar``), not history. The
        ``deque(maxlen=...)`` objects cap history at ``_HISTORY_WINDOW``
        samples (oldest points evicted). Sparkline data is re-published as a
        fresh list on every append so the reactive widget refreshes; CPU
        percent passes through from the sample unchanged.
        """
        if sample.gpu_util_percent is not None:
            self._gpu_util_history.append(sample.gpu_util_percent)
        if sample.tokens_per_second is not None:
            self._tokens_history.append(sample.tokens_per_second)
        if sample.prompt_tokens_per_second is not None:
            self._prompt_tokens_history.append(sample.prompt_tokens_per_second)
        if sample.cpu_percent is not None:
            self._cpu_history.append(sample.cpu_percent)
        self.query_one("#spark-gpu-util", Sparkline).data = list(self._gpu_util_history)
        self.query_one("#spark-tokens", Sparkline).data = list(self._tokens_history)
        self.query_one("#spark-prompt-tokens", Sparkline).data = list(self._prompt_tokens_history)
        self.query_one("#spark-cpu", Sparkline).data = list(self._cpu_history)

    def _refresh_display(self) -> None:
        """Repaint all field widgets from the latest sample, if any."""
        sample = self._sample
        if sample is None:
            return
        busy = _is_busy(sample)
        vram_used = format_bytes(sample.vram_used_bytes)
        vram_total = format_bytes(sample.vram_total_bytes)
        vram_percent = _ratio_percent(sample.vram_used_bytes, sample.vram_total_bytes)
        ram_used_bytes = _mem_used_bytes(sample)
        ram_percent = _ratio_percent(ram_used_bytes, sample.mem_total_bytes)
        ram_used = format_bytes(ram_used_bytes)
        lines = {
            "gpu-util": f"Load   {format_percent(sample.gpu_util_percent)}",
            "vram": f"VRAM   {_bar(vram_percent)}  {vram_used}/{vram_total}",
            "gpu-temp": f"Temp   {format_float(sample.gpu_temp_celsius, 1)} °C",
            "fan": f"Fan    {_format_int(sample.fan_rpm)} RPM · "
            f"{format_percent(sample.fan_percent)}",
            "tokens": f"tokens/s   {_format_rate(sample.tokens_per_second, busy)}",
            "prompt-tokens": f"prompt/s   {_format_rate(sample.prompt_tokens_per_second, busy)}",
            "prompt-delta": f"Δ prompt {_format_delta(sample.prompt_tokens_delta)}",
            "predicted-delta": f"Δ gen {_format_delta(sample.predicted_tokens_delta)}",
            "cpu": f"CPU {format_percent(sample.cpu_percent)}",
            "ram": f"RAM    {_bar(ram_percent)}  {ram_used}/"
            f"{format_bytes(sample.mem_available_bytes)}",
            "swap": f"Swap {format_bytes(sample.swap_free_bytes)} free",
        }
        for field_id, line in lines.items():
            self.query_one(f"#{field_id}", Static).update(line)
        self.sub_title = f"{_format_sample_time(sample)} · {_metrics_status(sample)}"


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m qwenmon.tui``; always returns 0.

    Shares the daemon's CLI parser, so ``--output`` is accepted but ignored:
    the TUI only displays live samples and never writes to the JSONL log.
    """
    cfg = parse_args(argv)
    sampler = Sampler(cfg, MetricsClient())
    QwenmonTui(cfg, sampler, model_fetcher=fetch_model_name).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
