"""Read-only terminal dashboard for live GPU, system, and llama-server samples.

Textual is imported here and ONLY here (ADR 0003); the daemon core stays
stdlib-only. This module never writes to the JSONL log — ADR 0002 governs
logging, and the TUI is display-only; its file writes are two small config
files under ``$XDG_CONFIG_HOME/qwenmon`` (defaulting to ``~/.config/qwenmon``)
— ``tui-theme`` and ``tui-log-path`` — so the picked theme and the configured
llama-server log path survive restarts.

Layout: full-bleed chrome — a Textual ``Header`` whose subtitle carries the
sample timestamp and metrics status hugs the top edge, a Textual ``Footer``
rendering the quit binding, the live refresh interval (``i`` opens a modal
picker over the fixed presets), the theme picker (``t`` opens a modal
picker over all built-in themes), and the log/config keys (``l`` toggles the
log section, ``c`` opens the configuration modal) hugs the bottom edge;
between them a padded content wrapper holds the dashboard body: a top row
with the GPU panel and the CPU/RAM/swap System panel (plus a CPU temp
readout) side by side, a full-width llama-server panel below (model line,
phase, live rates, context bar, per-slot rows, plus 60-sample sparklines),
and — toggled with ``l``, hidden by default — a llama-server log section
showing the last 10 lines of the user-configured log file. Each section panel is framed
(rounded, ``$primary``) with its title centered in the top border. The GPU and
System titles carry the machine's hardware names — the GPU name resolved from
the sysfs PCI ID against the system ``pci.ids`` database, the CPU name from
``/proc/cpuinfo`` — read once at mount and shortened generically; ``GPU`` and
``System`` remain the fallbacks when a name is unavailable.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, Input, OptionList, Sparkline, Static

from qwenmon import hardware
from qwenmon.config import Config, parse_args
from qwenmon.llm import (
    RequestSummary,
    SlotsClient,
    SlotState,
    fetch_model_name,
    fetch_server_info,
)
from qwenmon.sampler import Sample, Sampler

_NA = "n/a"
_BAR_WIDTH = 10
_BAR_FILLED = "█"
_BAR_EMPTY = "░"
_HISTORY_WINDOW = 60
_INTERVAL_PRESETS: tuple[float, ...] = (1.0, 5.0, 10.0, 15.0, 30.0, 60.0)
_INTERVAL_SLICE = 0.25


class _TuiSampler(Protocol):
    """The methods the TUI needs from a sampler.

    ``Sampler`` satisfies this structurally; tests inject fakes.
    """

    def collect_sample(self, now_utc: datetime) -> Sample: ...

    def drain_requests(self) -> tuple[RequestSummary, ...]: ...


def _utc_now() -> datetime:
    """Default clock: current time as an aware UTC datetime."""
    return datetime.now(UTC)


def _default_theme_path() -> Path:
    """Theme config file: ``$XDG_CONFIG_HOME/qwenmon/tui-theme``.

    Defaults to ``~/.config/qwenmon/tui-theme`` when ``XDG_CONFIG_HOME`` is
    unset. Resolved lazily at use time (not import time) so tests can inject
    their own path.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "qwenmon" / "tui-theme"
    return Path.home() / ".config" / "qwenmon" / "tui-theme"


def _default_log_config_path() -> Path:
    """Log-path config file: ``$XDG_CONFIG_HOME/qwenmon/tui-log-path``.

    Defaults to ``~/.config/qwenmon/tui-log-path`` when ``XDG_CONFIG_HOME`` is
    unset. Resolved lazily at use time (not import time) so tests can inject
    their own path.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "qwenmon" / "tui-log-path"
    return Path.home() / ".config" / "qwenmon" / "tui-log-path"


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


def _context_usage(sample: Sample) -> tuple[int | None, int | None]:
    """Context tokens and ``ctx_size`` of the slot holding the MOST context.

    ``None`` when no slot carries context tokens (None/empty slots, or every
    ``context_tokens`` missing); ``ctx_size`` may still be ``None`` when the
    payload omitted that field.
    """
    candidates = [slot for slot in (sample.slots or ()) if slot.context_tokens is not None]
    if not candidates:
        return (None, None)
    busiest = max(candidates, key=lambda slot: slot.context_tokens or 0)
    return (busiest.context_tokens, busiest.ctx_size)


def _is_busy(sample: Sample) -> bool:
    """True when the ``busy_slots`` count shows more than zero in-flight requests."""
    busy = sample.busy_slots
    return busy is not None and busy > 0


def _metrics_status(sample: Sample) -> str:
    """Derive the metrics-endpoint status line: ``unreachable``, ``ok · busy (N)`` or ``ok · idle``.

    Reachability comes solely from ``busy_slots``: ``unreachable`` when it is
    ``None`` (no successful ``/slots`` poll yet — including the very first
    tick), else ``ok · busy (N)`` when the count shows more than zero
    in-flight requests, else ``ok · idle``. The delta fields are NOT
    reachability evidence: the first poll of a task carries ``None`` deltas
    even on a confirmed-reachable endpoint.
    """
    if sample.busy_slots is None:
        return "unreachable"
    if _is_busy(sample):
        return f"ok · busy ({sample.busy_slots})"
    return "ok · idle"


def _format_rate(value: float | None) -> str:
    """Format an LLM rate readout with two decimals; ``None`` renders as ``n/a``.

    The rate is rendered as-is: ``/slots`` deltas are live per-poll
    observations, so a 0.0 rate between flushes is real data, not a stale
    counter needing a placeholder.
    """
    if value is None:
        return _NA
    return f"{value:.2f}"


def _avg(history: deque[float]) -> str:
    """Mean of the window's rates with two decimals; an empty window renders ``n/a``.

    The history deques only ever contain non-None values (failed sources are
    skipped, never zero), so the mean is over observed rates only.
    """
    if not history:
        return _NA
    return _format_rate(sum(history) / len(history))


def _format_delta(value: int | None) -> str:
    """Format a token-delta count with an explicit sign (``+512``); ``None`` renders as ``n/a``."""
    if value is None:
        return _NA
    return f"{value:+d}"


def _model_line(name: str | None, props: dict[str, Any] | None) -> str:
    """Model line from the fetched name and ``/props`` parts, joined with `` · ``.

    Parts in order: model name, quant (``model_ftype``), build (``build_info``),
    and ``ctx <n_ctx>`` (``default_generation_settings.n_ctx``). Missing parts
    are skipped (defensively: only non-empty strings and non-bool ints count);
    when every part is missing the line renders as plain ``n/a``.
    """
    parts: list[str] = []
    if name:
        parts.append(name)
    if props:
        quant = props.get("model_ftype")
        if isinstance(quant, str) and quant:
            parts.append(quant)
        build = props.get("build_info")
        if isinstance(build, str) and build:
            parts.append(build)
        settings = props.get("default_generation_settings")
        if isinstance(settings, dict):
            n_ctx = settings.get("n_ctx")
            if isinstance(n_ctx, int) and not isinstance(n_ctx, bool):
                parts.append(f"ctx {n_ctx}")
    if not parts:
        return _NA
    return "Model   " + " · ".join(parts)


def _format_slot_row(slot: SlotState) -> str:
    """One per-slot line: id · phase · context/ctx_size · decoded · cached.

    Missing integers render as ``n/a`` via ``_format_int`` (defensive parsing
    means any field may be absent across llama.cpp builds).
    """
    return (
        f"slot {slot.id} · {slot.phase} · "
        f"{_format_int(slot.context_tokens)}/{_format_int(slot.ctx_size)} · "
        f"dec {_format_int(slot.decoded_tokens)} · "
        f"cache {_format_int(slot.cached_tokens)}"
    )


def _format_log_lines(path: str | None, tail: int = 10) -> str:
    """The LAST ``tail`` lines of the llama-server log file, joined with newlines.

    ``None``/empty path renders the configuration hint; a missing or
    unreadable file (``OSError``/``UnicodeDecodeError``) renders ``n/a``; an
    empty existing file renders its own placeholder. Each line is stripped of
    trailing whitespace and fewer than ``tail`` lines render all that exist.
    The file is consumed through a bounded ``deque`` (never fully buffered)
    and this helper never raises.
    """
    if not path:
        return "log not configured — press c"
    try:
        with Path(path).open() as handle:
            lines = [line.rstrip() for line in deque(handle, maxlen=tail)]
    except (OSError, UnicodeDecodeError):
        return _NA
    if not lines:
        return "log is empty"
    return "\n".join(lines)


def _format_sample_time(sample: Sample) -> str:
    """Header clock for the sample timestamp: compact ``HH:MM:SS UTC``.

    The header shows the sample timestamp in a compact clock form; the full
    ISO-8601 timestamp (with date and microseconds) remains in the JSONL log
    of record. Sample timestamps are UTC (the daemon clock is aware UTC).
    """
    return f"{sample.timestamp:%H:%M:%S} UTC"


def _server_label(server_url: str) -> str:
    """LLM panel heading derived from the server URL, e.g. ``llama-server (:8080)``."""
    try:
        port = urlparse(server_url).port
    except ValueError:
        port = None
    if port is not None:
        return f"llama-server (:{port})"
    return "llama-server"


def _short_cpu_name(name: str) -> str:
    """Shorten a CPU model name for the panel title by generic string normalization.

    Strips ``(R)``/``(TM)``/``(C)`` markers, a trailing ``@ <freq>`` suffix
    (e.g. ``@ 2.60GHz``), a trailing ``<N>-Core Processor`` suffix, and a
    trailing ``CPU`` token, then collapses whitespace. Unrecognized formats
    pass through with only the whitespace collapsed.
    """
    short = name.strip()
    for marker in ("(R)", "(TM)", "(C)"):
        short = short.replace(marker, "")
    short = re.sub(r"\s*@\s*\S+$", "", short)
    short = re.sub(r"\s+\d+-Core Processor$", "", short)
    short = re.sub(r"\bCPU$", "", short)
    return " ".join(short.split())


def _short_gpu_name(name: str) -> str:
    """Shorten a GPU name for the panel title: the first ``[...]`` group wins.

    pci.ids device names look like ``Navi 32 [Radeon RX 7700 XT / 7800 XT]``;
    the first `` / ``-separated alternative inside the first bracket group is
    the marketing name. Names without a closed bracket group pass through
    unchanged.
    """
    match = re.search(r"\[(.+?)\]", name)
    if match is None:
        return name
    return match.group(1).split(" / ")[0].strip()


def _hardware_title(
    reader: Callable[[], str | None] | None,
    shorten: Callable[[str], str],
    fallback: str,
) -> str:
    """Panel title from a hardware-name reader; ``fallback`` when unusable.

    Reads the name once (local file reads, like ``_restore_theme``) and
    shortens it for the border title. A missing reader, a ``None`` or empty
    name, a shortening that collapses to empty, or any raised exception
    degrades to ``fallback`` — the TUI never crashes on a name lookup.
    """
    if reader is None:
        return fallback
    with contextlib.suppress(Exception):
        raw = reader()
        if raw:
            short = shorten(raw)
            if short:
                return short
    return fallback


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


class ThemePicker(ModalScreen[str | None]):
    """Modal panel picking a theme from all the built-in Textual themes.

    Dismisses with the chosen theme name, or ``None`` on cancel (escape).
    ``on_mount`` pre-highlights the current theme when it is among the
    offered names; otherwise the OptionList default stands. Selecting an
    option (keyboard enter or mouse click — both post ``OptionSelected``)
    dismisses with that theme's name.
    """

    BINDINGS = [Binding("escape", "dismiss", "Cancel", priority=True)]

    CSS = """
    ThemePicker {
        align: center middle;
    }
    #theme-panel {
        width: auto;
        height: auto;
        border: round $primary;
        border-title-align: center;
        border-title-color: $text;
        padding: 0 2;
    }
    """

    def __init__(self, current: str, themes: Sequence[str]) -> None:
        super().__init__()
        self._current = current
        self._themes = themes

    def compose(self) -> ComposeResult:
        with Vertical(id="theme-panel"):
            yield OptionList(*self._themes, id="theme-options")
            yield Static("↑↓ choose · enter set · esc cancel", id="theme-hint")

    def on_mount(self) -> None:
        self.query_one("#theme-panel").border_title = "Theme"
        try:
            index = self._themes.index(self._current)
        except ValueError:
            # Current theme not among the offered names: leave the OptionList
            # default highlight untouched.
            return
        self.query_one("#theme-options", OptionList).highlighted = index

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """An option was chosen (enter or click): dismiss with its theme name."""
        self.dismiss(self._themes[event.option_index])


class ConfigModal(ModalScreen[str | None]):
    """Modal panel configuring the llama-server log file path.

    Dismisses with the input value stripped on submit, or ``None`` on cancel
    (escape). The single ``Input`` is pre-filled with the current configured
    path (empty when unset) and focused at mount. Textual 8.2's ``Input``
    binds enter to its ``submit`` action, which posts ``Input.Submitted`` —
    handled here to dismiss with the stripped value (whitespace-only input
    dismisses with the empty string, i.e. unset).
    """

    BINDINGS = [Binding("escape", "dismiss", "Cancel", priority=True)]

    CSS = """
    ConfigModal {
        align: center middle;
    }
    #config-panel {
        width: auto;
        height: auto;
        border: round $primary;
        border-title-align: center;
        border-title-color: $text;
        padding: 0 2;
    }
    #config-input {
        width: 40;
    }
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="config-panel"):
            yield Input(value=self._current, id="config-input")
            yield Static("enter apply · esc cancel", id="config-hint")

    def on_mount(self) -> None:
        self.query_one("#config-panel").border_title = "Configuration"
        self.query_one("#config-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """The input was submitted (enter): dismiss with its stripped value."""
        self.dismiss(event.value.strip())


class QwenmonTui(App):
    """Framed dashboard: Header chrome, GPU | System panels, llama-server panel,
    log section, Footer chrome.

    The three section panels are rounded frames (``$primary``) whose titles —
    the GPU name, the CPU name, and the server label — sit centered in the top
    border, set in ``on_mount`` via ``Widget.border_title``. The GPU and System
    titles carry the machine's hardware names, read once at mount through the
    injected ``cpu_name_reader``/``gpu_name_reader`` (production wires
    ``hardware.read_cpu_name``/``hardware.read_gpu_name``) and shortened
    generically; ``GPU``/``System`` are the fallbacks when a reader is unwired
    or a name is unavailable.

    The ``Header`` subtitle carries the sample timestamp and metrics status
    (via ``App.sub_title``); the ``Footer`` renders the quit binding and one
    live label from ``BINDINGS`` — the ``i`` binding's description is
    rewritten to ``interval: <N> s`` whenever the interval changes (see
    ``_apply_interval_label``); the ``t`` binding keeps its static ``theme``
    description. The command palette hint is hidden (this app has none) and
    the Header's wall-clock is disabled (it would misrepresent the sample
    timestamp).

    The theme and the configured log path persist across restarts:
    ``on_mount`` restores them from their config files
    (``_default_theme_path``/``_default_log_config_path``; ``theme_path``/
    ``log_config_path`` are keyword-only injection points for tests), and
    picking a theme or applying a log path writes those files. They are the
    TUI's only writes — the JSONL log is never touched, and every config I/O
    error is swallowed so the TUI never crashes on them.

    The log section (``l`` toggles it; hidden by default) renders the last 10
    lines of the user-configured llama-server log file via
    ``_format_log_lines`` — ``c`` opens the ``ConfigModal`` that sets the
    path. While visible it re-reads the file on every metrics refresh; until a
    path is configured it shows a configuration hint, and a missing or
    unreadable file degrades to ``n/a`` — the TUI never crashes on log I/O
    either.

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
    ``None``) fetches the served model name once at mount, and a second
    one-shot worker (when ``props_fetcher`` is not ``None``) fetches the
    ``/props`` metadata once; both run in their own worker groups so their
    exclusivity cannot cancel the sampling worker. The model line merges both
    results (name · quant · build · ctx); failures or empty results leave the
    ``n/a`` placeholder. ``model_fetcher`` receives the server URL and returns
    ``str | None`` (production wires ``llm.fetch_model_name``);
    ``props_fetcher`` receives the server URL and returns ``dict | None``
    (production wires ``llm.fetch_server_info``).

    Sparkline history (tokens/s, prompt tok/s, GPU util, CPU) is
    appended on the UI thread inside ``_apply_sample`` — a single
    writer, no locking. Bounded
    ``deque`` objects cap the history at ``_HISTORY_WINDOW`` samples. ``None``
    source values are skipped: a failed source is not zero activity and must
    not become a history point. The tokens/s and prompt/s rows additionally
    render this window's mean beside the live rate as ``(avg N)``. Sparklines
    carry raw values — 0.0 during a frozen tick is real data (the burst
    pattern is the point). VRAM and RAM are not sparklines: their rows render
    a live block bar (``_bar``) of the derived used/total percent, as does the
    llama panel's context row (context tokens vs the busiest slot's
    ``ctx_size``).

    The sampling worker also drains the sampler's completed-request buffer
    every tick and drops the summaries: the TUI is display-only and never
    writes them, and draining keeps the ``Sampler`` buffer bounded.
    """

    TITLE = "qwenmon"

    BINDINGS = [
        Binding("q", "quit", "Quit", priority=True),
        Binding("i", "show_interval_picker", "interval", priority=True),
        Binding("t", "show_theme_picker", "theme", priority=True),
        Binding("l", "toggle_log", "log", priority=True),
        Binding("c", "show_config", "config", priority=True),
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
    #log-panel,
    #system-panel {
        height: auto;
    }
    #gpu-panel,
    #system-panel,
    #llm-panel,
    #log-panel {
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
    #log-panel {
        width: 1fr;
        margin-top: 1;
    }
    /* ID specificity beats the global `Static { width: auto; }`, so #log is
       bounded by the panel width and its long lines wrap instead of
       overflowing the frame (content is unchanged — wrapping is visual). */
    #log {
        width: 1fr;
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
    """

    def __init__(
        self,
        config: Config,
        sampler: _TuiSampler,
        model_fetcher: Callable[[str], str | None] | None = None,
        props_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
        cpu_name_reader: Callable[[], str | None] | None = None,
        gpu_name_reader: Callable[[], str | None] | None = None,
        clock: Callable[[], datetime] | None = None,
        *,
        theme_path: Path | None = None,
        log_config_path: Path | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._sampler = sampler
        self._model_fetcher = model_fetcher
        self._props_fetcher = props_fetcher
        # Hardware-name readers for the GPU/System panel titles; None means
        # the reader is never called and the title falls back to GPU/System.
        self._cpu_name_reader = cpu_name_reader
        self._gpu_name_reader = gpu_name_reader
        self._clock: Callable[[], datetime] = clock if clock is not None else _utc_now
        self._sample: Sample | None = None
        # One-shot fetch results merged into the model line; None means the
        # fetch has not landed (or failed) — the line renders the other parts.
        self._model_name: str | None = None
        self._props: dict[str, Any] | None = None
        # Mutable runtime interval: starts at config.interval (may be
        # off-preset) and is rewritten by the picker on the UI thread; the
        # sampling worker only reads it (GIL-atomic float, no lock).
        self._interval: float = config.interval
        # Theme config file for persistence; None means the default path is
        # resolved lazily at use time (tests inject their own).
        self._theme_path = theme_path
        # Log-path config file for persistence (same injection rule) and the
        # current configured llama-server log path: None means unset, the
        # value is restored at mount and rewritten by the config modal.
        self._log_config_path = log_config_path
        self._log_path: str | None = None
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
                    yield Static(_NA, id="cpu-temp")
                    yield Static(_NA, id="swap")
            with Vertical(id="llm-panel"):
                yield Static(_NA, id="model")
                yield Static(_NA, id="phase")
                yield Static(_NA, id="tokens")
                yield self._sparkline_row("spark-tokens")
                yield Static(_NA, id="prompt-tokens")
                yield self._sparkline_row("spark-prompt-tokens")
                yield Static(_NA, id="ctx")
                yield Static("", id="slots")
            # The log section starts hidden; ``l`` toggles it. Its Static is
            # markup-free: log lines are data, and bracketed text must survive.
            log_panel = Vertical(Static(_NA, id="log", markup=False), id="log-panel")
            log_panel.display = False
            yield log_panel
        yield Footer(show_command_palette=False)

    @staticmethod
    def _sparkline_row(sparkline_id: str) -> Horizontal:
        """A sparkline line: the rolling-history widget plus its window-length label."""
        return Horizontal(
            Sparkline(id=sparkline_id),
            Static(f" {_HISTORY_WINDOW}s"),
            classes="sparkline-row",
        )

    def on_mount(self) -> None:
        self.query_one("#gpu-panel", Vertical).border_title = _hardware_title(
            self._gpu_name_reader, _short_gpu_name, "GPU"
        )
        self.query_one("#system-panel", Vertical).border_title = _hardware_title(
            self._cpu_name_reader, _short_cpu_name, "System"
        )
        self.query_one("#llm-panel", Vertical).border_title = _server_label(self._config.server_url)
        self.query_one("#log-panel", Vertical).border_title = "llama-server log"
        self._apply_interval_label()
        self._sampling_loop()
        if self._model_fetcher is not None:
            self._load_model()
        if self._props_fetcher is not None:
            self._load_props()
        self._restore_theme()
        self._restore_log_path()

    def _apply_interval_label(self) -> None:
        """Rewrite the ``i`` binding's Footer description to the live interval."""
        self._set_binding_description("show_interval_picker", f"interval: {self._interval:g} s")

    def _set_binding_description(self, action: str, label: str) -> None:
        """Rewrite the Footer description of the runtime binding with ``action``.

        Replaces the entry in the app's runtime bindings map (matched by
        action, not key) with ``dataclasses.replace(binding, description=...)``
        — ``Binding`` is a frozen dataclass — then publishes
        ``Screen.refresh_bindings`` on EVERY screen in the stack: a picker's
        dismiss callback runs before the pop, so refreshing only ``self.screen``
        could target the modal screen and be lost. The signal chain (Textual
        8.2) is ``refresh_bindings`` → ``bindings_updated_signal`` →
        ``Footer.bindings_changed`` → ``recompose``, re-rendering the Footer
        from ``screen.active_bindings`` (which merges the app bindings). Key
        dispatch is unaffected: same key/action, only the description changes.
        """
        for _key, bindings in self._bindings.key_to_bindings.items():
            for index, binding in enumerate(bindings):
                if binding.action == action:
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

    def action_show_theme_picker(self) -> None:
        """Open the theme picker modal; apply its result when dismissed."""
        self.push_screen(
            ThemePicker(self.theme, sorted(self.available_themes)), callback=self._apply_theme
        )

    def _apply_theme(self, name: str | None) -> None:
        """Picker dismiss callback: ``None`` (escape) is a no-op, else switch theme.

        The name is validated against ``available_themes`` defensively (the
        picker only offers valid names, but Textual raises ``InvalidThemeError``
        on unknown assignment). The choice is persisted best-effort: every
        filesystem error is swallowed — the TUI never crashes on config I/O.
        """
        if name is None:
            return
        if name not in self.available_themes:
            return
        self.theme = name
        self._save_theme(name)

    def _restore_theme(self) -> None:
        """Restore the saved theme at mount; any problem leaves the default standing.

        Reads the theme config file, strips the content, and assigns
        ``self.theme`` only when the name is a known theme. Anything else
        (missing file, unreadable file, garbage, unknown name) leaves
        Textual's own default resolution untouched — which naturally respects
        ``TEXTUAL_THEME`` (the ``theme`` reactive's default). All read errors
        are swallowed: the TUI never crashes on config I/O.
        """
        path = self._theme_path if self._theme_path is not None else _default_theme_path()
        try:
            name = path.read_text().strip()
        except (OSError, UnicodeDecodeError):
            return
        if name in self.available_themes:
            self.theme = name

    def _save_theme(self, name: str) -> None:
        """Persist the chosen theme name; every filesystem error is swallowed."""
        path = self._theme_path if self._theme_path is not None else _default_theme_path()
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{name}\n")

    def action_toggle_log(self) -> None:
        """Flip the log section's visibility; render it immediately when shown."""
        panel = self.query_one("#log-panel", Vertical)
        panel.display = not panel.display
        if panel.display:
            self._render_log()

    def _render_log(self) -> None:
        """Repaint the log section from the configured log file (never raises)."""
        self.query_one("#log", Static).update(_format_log_lines(self._log_path))

    def action_show_config(self) -> None:
        """Open the configuration modal; apply its result when dismissed."""
        self.push_screen(ConfigModal(self._log_path or ""), callback=self._apply_log_path)

    def _apply_log_path(self, value: str | None) -> None:
        """Config-modal dismiss callback: ``None`` (escape) is a no-op, else apply.

        The value is stored stripped (empty means unset) and persisted
        best-effort; a visible log section re-renders now so the new path
        takes effect without waiting for the next metrics tick.
        """
        if value is None:
            return
        stripped = value.strip()
        self._log_path = stripped or None
        self._save_log_path(stripped)
        if self.query_one("#log-panel").display:
            self._render_log()

    def _restore_log_path(self) -> None:
        """Restore the saved log path at mount; any problem leaves it unset.

        Reads the log-path config file and strips the content; missing, empty,
        or unreadable all mean unset. The value is stored as-is — a bogus path
        simply renders ``n/a`` in the log section. All read errors are
        swallowed: the TUI never crashes on config I/O.
        """
        path = (
            self._log_config_path
            if self._log_config_path is not None
            else _default_log_config_path()
        )
        try:
            value = path.read_text().strip()
        except (OSError, UnicodeDecodeError):
            return
        self._log_path = value or None

    def _save_log_path(self, value: str) -> None:
        """Persist the log path; every filesystem error is swallowed."""
        path = (
            self._log_config_path
            if self._log_config_path is not None
            else _default_log_config_path()
        )
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{value}\n")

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
            name = fetcher(self._config.server_url)
        except Exception:
            return
        if not name:
            return
        try:
            self.call_from_thread(self._apply_model_name, name)
        except Exception:
            # The app is shutting down; drop the result quietly.
            return

    @work(thread=True, exclusive=True, group="props")
    def _load_props(self) -> None:
        """One-shot worker: fetch the ``/props`` metadata and post it to the UI.

        Same pattern as ``_load_model``: own worker group, all failures
        (raising fetcher, ``None``, empty dict) leave the model line's props
        parts skipped, and every exception is swallowed so the app never
        crashes on metadata.
        """
        fetcher = self._props_fetcher
        if fetcher is None:
            return
        try:
            props = fetcher(self._config.server_url)
        except Exception:
            return
        if not props:
            return
        try:
            self.call_from_thread(self._apply_props, props)
        except Exception:
            # The app is shutting down; drop the result quietly.
            return

    def _apply_model_name(self, name: str) -> None:
        """UI-thread callback: store the fetched name and re-render the model line."""
        self._model_name = name
        self._render_model_line()

    def _apply_props(self, props: dict[str, Any]) -> None:
        """UI-thread callback: store the fetched ``/props`` payload and re-render."""
        self._props = props
        self._render_model_line()

    def _render_model_line(self) -> None:
        """Merge the one-shot fetch results into the model line (``n/a`` if all missing)."""
        self.query_one("#model", Static).update(_model_line(self._model_name, self._props))

    @work(thread=True, exclusive=True)
    def _sampling_loop(self) -> None:
        """Poll the sampler until shutdown; failures degrade to placeholder fields.

        Every tick also drains the sampler's completed-request buffer and
        drops the summaries (display-only TUI; keeps the buffer bounded).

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
            # Display-only: drop the completed-request summaries every tick
            # (even on a collect failure) so the Sampler's buffer stays
            # bounded — the TUI never writes them anywhere.
            with contextlib.suppress(Exception):
                self._sampler.drain_requests()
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
        vram_used = format_bytes(sample.vram_used_bytes)
        vram_total = format_bytes(sample.vram_total_bytes)
        vram_percent = _ratio_percent(sample.vram_used_bytes, sample.vram_total_bytes)
        ram_used_bytes = _mem_used_bytes(sample)
        ram_percent = _ratio_percent(ram_used_bytes, sample.mem_total_bytes)
        ram_used = format_bytes(ram_used_bytes)
        ctx_used, ctx_total = _context_usage(sample)
        if ctx_used is None:
            ctx_line = f"Ctx    {_NA}"
        else:
            ctx_percent = _ratio_percent(ctx_used, ctx_total)
            ctx_line = (
                f"Ctx    {_bar(ctx_percent)}  {_format_int(ctx_used)}/{_format_int(ctx_total)}"
            )
        lines = {
            "gpu-util": f"Load   {format_percent(sample.gpu_util_percent)}",
            "vram": f"VRAM   {_bar(vram_percent)}  {vram_used}/{vram_total}",
            "gpu-temp": f"Temp   {format_float(sample.gpu_temp_celsius, 1)} °C  "
            f"Pwr {format_float(sample.gpu_power_watts, 1)} W",
            "fan": f"Fan    {_bar(sample.fan_percent)}  {format_percent(sample.fan_percent)}  "
            f"{_format_int(sample.fan_rpm)} RPM",
            "phase": f"Phase  {sample.llm_phase or _NA}",
            "tokens": f"tokens/s   {_format_rate(sample.tokens_per_second)}"
            f"  (avg {_avg(self._tokens_history)})",
            "prompt-tokens": f"prompt/s   {_format_rate(sample.prompt_tokens_per_second)}"
            f"  (avg {_avg(self._prompt_tokens_history)})",
            "ctx": ctx_line,
            "cpu": f"CPU {format_percent(sample.cpu_percent)}",
            "cpu-temp": f"Temp   {format_float(sample.cpu_temp_celsius, 1)} °C",
            "ram": f"RAM    {_bar(ram_percent)}  {ram_used}/{format_bytes(sample.mem_total_bytes)}",
            "swap": f"Swap {format_bytes(sample.swap_free_bytes)} free",
        }
        for field_id, line in lines.items():
            self.query_one(f"#{field_id}", Static).update(line)
        self._refresh_slots(sample.slots)
        self.sub_title = f"{_format_sample_time(sample)} · {_metrics_status(sample)}"
        # The log section re-reads its file on every metrics tick while visible.
        if self.query_one("#log-panel").display:
            self._render_log()

    def _refresh_slots(self, slots: tuple[SlotState, ...] | None) -> None:
        """Repaint the per-slot rows; None/empty slots render no rows at all."""
        widget = self.query_one("#slots", Static)
        if not slots:
            widget.update("")
            widget.display = False
            return
        widget.update("\n".join(_format_slot_row(slot) for slot in slots))
        widget.display = True


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m qwenmon.tui``; always returns 0.

    Shares the daemon's CLI parser, so ``--output`` is accepted but ignored:
    the TUI only displays live samples and never writes to the JSONL log.
    """
    cfg = parse_args(argv)
    sampler = Sampler(cfg, SlotsClient())
    QwenmonTui(
        cfg,
        sampler,
        model_fetcher=fetch_model_name,
        props_fetcher=fetch_server_info,
        cpu_name_reader=hardware.read_cpu_name,
        gpu_name_reader=lambda: hardware.read_gpu_name(cfg.gpu_path),
    ).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
