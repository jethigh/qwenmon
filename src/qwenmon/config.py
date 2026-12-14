"""CLI argument and environment variable parsing for the daemon."""

import argparse
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_METRICS_URL = "http://localhost:8080/metrics"
DEFAULT_INTERVAL = 1.0
DEFAULT_OUTPUT = "qwenmon.jsonl"
DEFAULT_GPU_PATH = "/sys/class/drm/card1/device"


@dataclass(frozen=True)
class Config:
    """Immutable daemon configuration resolved from CLI args and env fallbacks."""

    metrics_url: str
    interval: float
    output: Path
    gpu_path: Path


def _positive_interval(value: str) -> float:
    """Argparse type callable: parse interval, rejecting non-finite or non-positive numbers."""
    try:
        parsed = float(value)
    except ValueError as exc:
        msg = f"interval must be a number, got {value!r}"
        raise argparse.ArgumentTypeError(msg) from exc
    if not math.isfinite(parsed) or parsed <= 0:
        msg = f"interval must be > 0, got {parsed}"
        raise argparse.ArgumentTypeError(msg)
    return parsed


def _interval_env_default() -> float:
    """Resolve QWENMON_INTERVAL into a float; invalid values exit with code 2 and a stderr message.

    Called lazily after argv parsing so an explicit --interval flag wins even when
    the env value is malformed.
    """
    raw = os.environ.get("QWENMON_INTERVAL")
    if raw is None:
        return DEFAULT_INTERVAL
    try:
        return _positive_interval(raw)
    except argparse.ArgumentTypeError as exc:
        print(f"qwenmon: error: invalid QWENMON_INTERVAL: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def parse_args(argv: list[str] | None = None) -> Config:
    """Parse CLI arguments into a Config; invalid values raise SystemExit.

    CLI flags: --metrics-url, --interval, --output, --gpu-path. Env fallbacks:
    QWENMON_METRICS_URL, QWENMON_INTERVAL, QWENMON_OUTPUT, QWENMON_GPU_PATH.
    Precedence: CLI > env > built-in default. QWENMON_INTERVAL is resolved only
    when --interval is absent, so a valid CLI flag wins over a malformed env
    value. ``argv=None`` defers to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(
        prog="qwenmon",
        description="Poll GPU/system stats and llama-server throughput into a JSONL log.",
    )
    parser.add_argument(
        "--metrics-url",
        default=os.environ.get("QWENMON_METRICS_URL", DEFAULT_METRICS_URL),
        help="llama-server --metrics endpoint (env: QWENMON_METRICS_URL)",
    )
    parser.add_argument(
        "--interval",
        type=_positive_interval,
        default=None,
        help="sampling interval in seconds, > 0 (env: QWENMON_INTERVAL)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(os.environ.get("QWENMON_OUTPUT", DEFAULT_OUTPUT)),
        help="JSONL log file path (env: QWENMON_OUTPUT)",
    )
    parser.add_argument(
        "--gpu-path",
        type=Path,
        default=Path(os.environ.get("QWENMON_GPU_PATH", DEFAULT_GPU_PATH)),
        help="amdgpu sysfs device directory (env: QWENMON_GPU_PATH)",
    )
    args = parser.parse_args(argv)
    interval: float = args.interval if args.interval is not None else _interval_env_default()
    return Config(
        metrics_url=args.metrics_url,
        interval=interval,
        output=args.output,
        gpu_path=args.gpu_path,
    )
