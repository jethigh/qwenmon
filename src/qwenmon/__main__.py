"""Daemon entry point: fixed-interval sampling loop with signal handling."""

import contextlib
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import FrameType
from typing import Any, Protocol

from qwenmon.config import Config, parse_args
from qwenmon.llm import RequestSummary, SlotsClient
from qwenmon.log_writer import LogWriter
from qwenmon.sampler import Sample, Sampler

_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)

# Module-level stop flag: the SIGINT/SIGTERM handlers set it, the loop polls it.
_stop_requested = False


class _SamplerLike(Protocol):
    """The collect/drain shape the loop needs; ``Sampler`` satisfies it, tests inject fakes."""

    def collect(self, now_utc: datetime) -> Sample | None: ...

    def drain_requests(self) -> tuple[RequestSummary, ...]: ...


def _utc_now() -> datetime:
    """Current time as an aware UTC datetime (the loop's default clock)."""
    return datetime.now(UTC)


def _request_stop(signum: int, frame: FrameType | None) -> None:
    """SIGINT/SIGTERM handler: request a clean shutdown of the sampling loop."""
    global _stop_requested
    _stop_requested = True


def _stop_flag_is_set() -> bool:
    """Default ``should_stop`` for ``_run_loop``: reads the module-level flag."""
    return _stop_requested


def _install_stop_handlers() -> dict[int, Any]:
    """Install the stop handler for SIGINT/SIGTERM; return the previous handlers.

    Feed the returned mapping to ``_restore_handlers`` so the process keeps
    whatever ownership of those signals it had before (needed by tests and by
    embedding ``main`` in a larger program).
    """
    previous: dict[int, Any] = {}
    for sig in _STOP_SIGNALS:
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _request_stop)
    return previous


def _restore_handlers(previous: dict[int, Any]) -> None:
    """Restore handlers captured by ``_install_stop_handlers``."""
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def _run_loop(
    config: Config,
    sampler: _SamplerLike,
    writer: LogWriter,
    request_writer: LogWriter | None = None,
    *,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], datetime] = _utc_now,
    should_stop: Callable[[], bool] = _stop_flag_is_set,
) -> None:
    """Poll-collect-write loop: one tick per iteration until ``should_stop()`` is true.

    Injection seam: ``sleep``, ``clock``, and ``should_stop`` default to the real
    behaviors (``time.sleep``, wall-clock UTC, the module stop flag set by the
    signal handlers) and are keyword-only so tests can replace them with fakes —
    the loop then runs deterministically without live timing, hardware, or
    signals. Per-tick exceptions (from collect or write) are reported on stderr
    and the loop continues; only a stop request ends it.

    Request summaries: after every collect the sampler is drained and each
    completed-request summary is written to ``request_writer`` — ungated, so
    summaries survive even when the sample itself was gated out. When
    ``request_writer`` is None the drain still happens (keeping the sampler
    buffer bounded) and the results are dropped.
    """
    while not should_stop():
        try:
            sample = sampler.collect(clock())
            if sample is not None:
                writer.write(sample.to_dict())
            summaries = sampler.drain_requests()
            if request_writer is not None:
                for summary in summaries:
                    request_writer.write(summary.to_dict())
        except Exception as exc:
            print(f"qwenmon: tick failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sleep(config.interval)


def main(argv: list[str] | None = None) -> int:
    """Run the monitoring loop until SIGINT/SIGTERM; returns the process exit code."""
    global _stop_requested
    _stop_requested = False  # never inherit a stop request from a previous in-process run
    config = parse_args(argv)
    sampler = Sampler(config, SlotsClient())
    previous_handlers = _install_stop_handlers()
    try:
        # contextlib.suppress is belt-and-braces: a SIGINT that arrives without
        # handler coverage still exits cleanly with 0 instead of a traceback.
        # LogWriter opens eagerly, so both output files fail fast on a bad path.
        with (
            LogWriter(config.output) as writer,
            LogWriter(config.requests_output) as request_writer,
            contextlib.suppress(KeyboardInterrupt),
        ):
            _run_loop(config, sampler, writer, request_writer)
    finally:
        _restore_handlers(previous_handlers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
