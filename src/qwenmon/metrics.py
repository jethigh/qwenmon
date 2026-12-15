"""Prometheus scrape of the llama-server /metrics endpoint and interval deltas.

Consumed llama-server metric names (verified against upstream llama.cpp and the
project fixture in tests/conftest.py):

- Legacy ``llama:`` naming (what the fixture exposes):
  - ``llama:prompt_n`` / ``llama:predicted_n`` — token counters (with ``slot`` labels).
  - ``llama:prompt_per_second`` / ``llama:predicted_per_second`` — server-computed
    tokens/second gauges.
- Current upstream ``llamacpp:`` naming (llama.cpp builds since the metric rename):
  - ``llamacpp:prompt_tokens_total`` / ``llamacpp:tokens_predicted_total`` — counters.
  - ``llamacpp:prompt_tokens_seconds`` / ``llamacpp:predicted_tokens_seconds`` —
    server-computed tokens/second gauges.
- Requests-in-flight gauges (busy indicator, not throughput): ``llama:requests`` /
  ``llamacpp:requests_processing`` — reported as-is on every delta; absent means None.
- Current upstream busy-time accumulators (current family ONLY):
  ``llamacpp:prompt_seconds_total`` / ``llamacpp:tokens_predicted_seconds_total`` —
  server-busy seconds per phase. No legacy fallback exists: the legacy
  ``llama:prompt_ms`` / ``llama:predicted_ms`` names are MILLISECONDS (unit
  mismatch), and ``llama:prompt_seconds`` / ``llama:predicted_seconds`` are a
  different, non-accumulator family that stays unconsumed.

Both naming families are accepted; within a family the first name found wins.

Bulk-flush semantics (verified against llama-server build 13230, 2026-12-14): the
token counters AND both busy-time accumulators do NOT stream during a phase — they
flush in bulk when prompt eval / generation completes, so mid-phase ticks legitimately
see frozen counters. ``read_delta`` rate precedence is therefore:
(1) accumulator-normalized ``counter delta / busy-seconds delta`` — the true
phase-average rate, independent of scrape wall timing (fires even when wall == 0);
(2) a positive rate gauge — llama-server zeroes gauges the moment a slot goes idle,
so a zero reading must not suppress real throughput;
(3) ``counter delta / wall time`` when wall > 0; else None.
"""

import json
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse
from urllib.request import urlopen

# Legacy llama: naming (tests/conftest.py fixture) first, current llamacpp: second.
_PROMPT_COUNTERS = ("llama:prompt_n", "llamacpp:prompt_tokens_total")
_PREDICTED_COUNTERS = ("llama:predicted_n", "llamacpp:tokens_predicted_total")
_PROMPT_RATE_GAUGES = ("llama:prompt_per_second", "llamacpp:prompt_tokens_seconds")
_PREDICTED_RATE_GAUGES = ("llama:predicted_per_second", "llamacpp:predicted_tokens_seconds")
_REQUESTS_GAUGES = ("llama:requests", "llamacpp:requests_processing")
# Busy-time accumulators: current-family names only (legacy *_ms names are
# milliseconds — a unit mismatch — so there is deliberately no legacy fallback).
_PROMPT_TIME_ACCUM = "llamacpp:prompt_seconds_total"
_PREDICTED_TIME_ACCUM = "llamacpp:tokens_predicted_seconds_total"


class Opener(Protocol):
    """Fetch shape used by MetricsClient; injectable so tests never do live HTTP."""

    def __call__(self, url: str, *, timeout: float) -> Any: ...


@dataclass(frozen=True)
class LlmSnapshot:
    """Raw LLM token counters and wall time captured from a single scrape.

    ``wall_seconds`` is a ``time.monotonic()`` reading stamped at extraction; the
    difference between two snapshots is the interval used for counter-based rates.
    ``requests_processing`` is the in-flight request gauge of this scrape (None
    when the gauge metric is absent). ``prompt_seconds_total`` /
    ``predicted_seconds_total`` are the raw busy-time accumulator values of this
    scrape (None when absent); snapshots are internal state and never serialized,
    so raw floats (including possible NaN) are stored as parsed.
    """

    prompt_tokens: int
    predicted_tokens: int
    wall_seconds: float
    requests_processing: int | None
    prompt_seconds_total: float | None
    predicted_seconds_total: float | None


@dataclass(frozen=True)
class LlmDelta:
    """LLM throughput change between two scrapes; None fields mean no data."""

    tokens_per_second: float | None
    prompt_tokens_per_second: float | None
    prompt_tokens_delta: int | None
    predicted_tokens_delta: int | None
    requests_processing: int | None = None
    """In-flight request count from the current scrape's gauge; not a delta.

    ``None`` when the gauge metric is absent or on the first tick (no previous
    snapshot to pair with). ``0`` means the server is idle and is kept distinct
    from ``None``.
    """


def _split_name_labels(line: str) -> tuple[str, str] | None:
    """Split ``name{labels} rest`` or ``name rest`` into (name, rest); None if malformed.

    The label block is located with a quote-aware scan so ``}`` inside a quoted
    label value does not terminate it early.
    """
    brace = line.find("{")
    if brace < 0:
        parts = line.split(None, 1)
        if not parts or not parts[0]:
            return None
        return parts[0], parts[1] if len(parts) > 1 else ""
    name = line[:brace].strip()
    if not name:
        return None
    in_quotes = False
    escaped = False
    for index in range(brace, len(line)):
        char = line[index]
        if escaped:
            escaped = False
        elif char == "\\" and in_quotes:
            escaped = True
        elif char == '"':
            in_quotes = not in_quotes
        elif char == "}" and not in_quotes:
            return name, line[index + 1 :].strip()
    return None  # unterminated label block


def parse_prometheus(text: str) -> dict[str, float]:
    """Parse Prometheus text exposition into a flat ``name -> value`` map.

    Rules: ``#`` comment lines and blank lines are skipped; ``name value``,
    ``name{label="x"} value`` and an optional trailing timestamp token (ignored)
    are accepted; values parse as float (ints, floats, scientific notation); any
    other line is silently ignored. Labels are dropped: if several label variants
    of the same metric name appear, the last one wins (a deliberate simplification
    — llama-server's token series are per-slot aggregates we sum, not dimensions
    we pivot on).
    """
    result: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        split = _split_name_labels(line)
        if split is None:
            continue
        name, rest = split
        fields = rest.split()
        if not fields:
            continue
        try:
            value = float(fields[0])
        except ValueError:
            continue
        result[name] = value
    return result


def _first_present(sampled: dict[str, float], names: tuple[str, ...]) -> float | None:
    """Return the first metric value present for any of ``names``, else None."""
    for name in names:
        if name in sampled:
            return sampled[name]
    return None


def _positive_gauge(gauge: float | None) -> float | None:
    """The gauge when it is present and strictly positive, else None.

    llama-server resets rate gauges to 0 the moment slots go idle; a zero
    reading must not suppress the counter-derived rate.
    """
    return gauge if gauge is not None and gauge > 0 else None


def _derive_rate(
    counter_delta: int,
    prev_seconds: float | None,
    curr_seconds: float | None,
    gauge: float | None,
    wall: float,
) -> float | None:
    """Throughput rate with the bulk-flush precedence chain (see module docstring).

    1. Accumulator-normalized: ``counter_delta / (curr_seconds - prev_seconds)``
       when both busy-time accumulators are present and the busy-seconds delta is
       strictly positive — the true phase-average rate, independent of scrape wall
       timing. Fires even when ``wall == 0`` because counters and accumulators
       flush at the same phase-completion boundary. NaN (comparison fails) and
       negative (server restart/reset) busy-seconds deltas fall through.
    2. The positive rate gauge (``_positive_gauge``).
    3. ``counter_delta / wall`` when ``wall > 0``.
    4. None.
    """
    if prev_seconds is not None and curr_seconds is not None:
        busy_seconds = curr_seconds - prev_seconds
        if busy_seconds > 0:
            return counter_delta / busy_seconds
    positive = _positive_gauge(gauge)
    if positive is not None:
        return positive
    if wall > 0:
        return counter_delta / wall
    return None


def extract_llm_metrics(sampled: dict[str, float]) -> LlmSnapshot | None:
    """Extract LLM token counters from a parsed scrape; None when no LLM metrics.

    Consumes the token counters listed in the module docstring (``llama:prompt_n``
    / ``llama:predicted_n`` or their ``llamacpp:`` equivalents). A counter family
    absent from the scrape is treated as 0 so deltas stay consistent across
    scrapes; None is returned only when no LLM counter metric is present at all.
    The requests-in-flight gauge is carried through as-is: absent means None,
    present 0 means idle. The busy-time accumulators are extracted from the
    ``llamacpp:`` names ONLY (``llamacpp:prompt_seconds_total`` /
    ``llamacpp:tokens_predicted_seconds_total``); there is no legacy fallback
    because ``llama:prompt_ms`` / ``llama:predicted_ms`` are milliseconds and
    would silently corrupt the normalized rate. Absent accumulator names yield
    None, which disables the accumulator-normalization step for that scrape.
    ``wall_seconds`` is stamped with ``time.monotonic()`` at extraction time.
    """
    prompt = _first_present(sampled, _PROMPT_COUNTERS)
    predicted = _first_present(sampled, _PREDICTED_COUNTERS)
    if prompt is None and predicted is None:
        return None
    requests = _first_present(sampled, _REQUESTS_GAUGES)
    return LlmSnapshot(
        prompt_tokens=int(prompt or 0.0),
        predicted_tokens=int(predicted or 0.0),
        wall_seconds=time.monotonic(),
        requests_processing=None if requests is None else int(requests),
        prompt_seconds_total=sampled.get(_PROMPT_TIME_ACCUM),
        predicted_seconds_total=sampled.get(_PREDICTED_TIME_ACCUM),
    )


def fetch_model_name(
    metrics_url: str, *, opener: Opener = urlopen, timeout: float = 2.0
) -> str | None:
    """Fetch the running model's name from llama-server's ``/v1/models`` endpoint.

    The server root is derived from ``metrics_url`` via ``urlparse`` as
    ``"{scheme}://{netloc}/v1/models"`` — the metrics path is dropped, so a
    proxy-path prefix would be lost (documented limitation). The first model's
    ``id`` is returned as a basename: a path-bearing id like
    ``/models/Qwen4-35B.gguf`` renders as ``Qwen4-35B.gguf``; a slash-free id
    is returned as-is.

    Returns None on ANY failure — a metrics URL without scheme or netloc, a
    network/HTTP error, a non-JSON body, or a payload lacking a non-empty
    string first-model ``id`` — and never raises.
    """
    try:
        parsed = urlparse(metrics_url)
        if not parsed.scheme or not parsed.netloc:
            return None  # unusable derivation; the real opener would reject it too
        root = f"{parsed.scheme}://{parsed.netloc}/v1/models"
        response = opener(root, timeout=timeout)
        body = response.read()
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            return None
        first = data[0]
        if not isinstance(first, dict):
            return None
        model_id = first.get("id")
        if not isinstance(model_id, str) or not model_id:
            return None
        return model_id.rsplit("/", 1)[-1]
    except Exception:
        return None


class MetricsClient:
    """Scrapes a metrics URL and computes deltas versus the previous scrape.

    Contract: the first successful scrape with LLM counters stores the snapshot and
    returns an all-None ``LlmDelta`` (no interval exists yet). From the second
    scrape on, counter deltas are reported. Because counters and busy-time
    accumulators flush in bulk at phase completion (module docstring), rates are
    derived in precedence order: accumulator-normalized phase average
    (counter delta / busy-seconds delta), then a positive server gauge, then
    counter delta divided by the monotonic wall-time delta. Any fetch/decode/
    extract failure or a scrape without LLM counters returns None and leaves the
    previous snapshot untouched; ``read_delta`` never raises.
    """

    def __init__(self, opener: Opener = urlopen, timeout: float = 2.0) -> None:
        """Store the opener and per-request timeout; delta state starts empty."""
        self._opener = opener
        self._timeout = timeout
        self._prev: LlmSnapshot | None = None

    def read_delta(self, url: str) -> LlmDelta | None:
        """Fetch and parse url; returns None on any fetch or parse failure."""
        try:
            response = self._opener(url, timeout=self._timeout)
            body = response.read().decode("utf-8")
            sampled = parse_prometheus(body)
            snapshot = extract_llm_metrics(sampled)
        except Exception:
            return None
        if snapshot is None:
            return None
        prev = self._prev
        if prev is None:
            self._prev = snapshot
            return LlmDelta(
                tokens_per_second=None,
                prompt_tokens_per_second=None,
                prompt_tokens_delta=None,
                predicted_tokens_delta=None,
                requests_processing=None,
            )
        wall = snapshot.wall_seconds - prev.wall_seconds
        prompt_delta = snapshot.prompt_tokens - prev.prompt_tokens
        predicted_delta = snapshot.predicted_tokens - prev.predicted_tokens
        tokens_ps = _derive_rate(
            predicted_delta,
            prev.predicted_seconds_total,
            snapshot.predicted_seconds_total,
            _first_present(sampled, _PREDICTED_RATE_GAUGES),
            wall,
        )
        prompt_ps = _derive_rate(
            prompt_delta,
            prev.prompt_seconds_total,
            snapshot.prompt_seconds_total,
            _first_present(sampled, _PROMPT_RATE_GAUGES),
            wall,
        )
        self._prev = snapshot
        return LlmDelta(
            tokens_per_second=tokens_ps,
            prompt_tokens_per_second=prompt_ps,
            prompt_tokens_delta=prompt_delta,
            predicted_tokens_delta=predicted_delta,
            requests_processing=snapshot.requests_processing,
        )
