"""CLI argument and environment variable parsing for the daemon."""

import argparse
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SERVER_URL = "http://localhost:8080"
DEFAULT_INTERVAL = 1.0
DEFAULT_OUTPUT = "qwenmon.jsonl"
DEFAULT_REQUESTS_OUTPUT = "qwenmon-requests.jsonl"
DEFAULT_GPU_PATH = "/sys/class/drm/card1/device"


@dataclass(frozen=True)
class Config:
    """Immutable daemon configuration resolved from CLI args and env fallbacks."""

    server_url: str
    interval: float
    output: Path
    requests_output: Path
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


def _resolve_server_url(cli_server_url: str | None, cli_metrics_url: str | None) -> str:
    """Apply the server-URL precedence chain, returning the first value that is set.

    Precedence: ``--server-url`` > ``--metrics-url`` > ``QWENMON_SERVER_URL`` >
    ``QWENMON_METRICS_URL`` > :data:`DEFAULT_SERVER_URL`. The legacy
    ``--metrics-url``/``QWENMON_METRICS_URL`` values are accepted as aliases; the
    value is stored verbatim (endpoint paths are derived from the root elsewhere).
    """
    for candidate in (
        cli_server_url,
        cli_metrics_url,
        os.environ.get("QWENMON_SERVER_URL"),
        os.environ.get("QWENMON_METRICS_URL"),
    ):
        if candidate is not None:
            return candidate
    return DEFAULT_SERVER_URL


def parse_args(argv: list[str] | None = None) -> Config:
    """Parse CLI arguments into a Config; invalid values raise SystemExit.

    CLI flags: --server-url, --metrics-url (legacy alias), --interval, --output,
    --requests-output, --gpu-path. Env fallbacks: QWENMON_SERVER_URL,
    QWENMON_METRICS_URL (legacy alias), QWENMON_INTERVAL, QWENMON_OUTPUT,
    QWENMON_REQUESTS_OUTPUT, QWENMON_GPU_PATH.
    Precedence: CLI > env > built-in default; for the server URL the full chain
    is ``--server-url`` > ``--metrics-url`` > ``QWENMON_SERVER_URL`` >
    ``QWENMON_METRICS_URL`` > default (both flags given: ``--server-url`` wins).
    QWENMON_INTERVAL is resolved only when --interval is absent, so a valid CLI
    flag wins over a malformed env value. ``argv=None`` defers to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(
        prog="qwenmon",
        description="Poll GPU/system stats and llama-server throughput into a JSONL log.",
    )
    parser.add_argument(
        "--server-url",
        default=None,
        help="llama-server root URL; endpoint paths are derived from it (env: QWENMON_SERVER_URL)",
    )
    parser.add_argument(
        "--metrics-url",
        default=None,
        help="legacy alias for --server-url; ignored when --server-url is also given "
        "(env: QWENMON_METRICS_URL)",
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
        "--requests-output",
        type=Path,
        default=Path(os.environ.get("QWENMON_REQUESTS_OUTPUT", DEFAULT_REQUESTS_OUTPUT)),
        help="request-summary JSONL log file path (env: QWENMON_REQUESTS_OUTPUT)",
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
        server_url=_resolve_server_url(args.server_url, args.metrics_url),
        interval=interval,
        output=args.output,
        requests_output=args.requests_output,
        gpu_path=args.gpu_path,
    )
