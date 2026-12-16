"""llama-server HTTP clients: live per-slot state from ``/slots`` plus one-shot metadata.

Why ``/slots`` and not the Prometheus ``/metrics`` endpoint (ADR 0004): on
this llama-server build (b13230, verified 2026-12-15) the ``/metrics`` token
counters AND busy-time accumulators flush only at phase completion, so
mid-generation ticks see frozen data and no live rate exists. The ``/slots``
endpoint serves live per-slot state — ``n_decoded`` increments and
``n_remain`` counts down on every poll while a request is in flight — so real
mid-generation rates, prefill progress, and busy→idle completion edges are
observable at poll granularity.

Consumed ``/slots`` fields (per slot object; all parsed defensively because
the shape varies across llama.cpp builds):

- ``is_processing`` — request in flight on this slot (busy signal).
- ``id_task`` — per-slot task counter; a change means a new request started
  (the previous task ended).
- ``n_prompt_tokens`` — MISNOMER upstream: the CURRENT CONTEXT size, which
  grows with decoded tokens, not the prompt size (probe-verified: 33 → 429
  during one completion). Approximate prompt size = ``n_prompt_tokens`` minus
  ``n_decoded`` (± a few chat-template tokens, documented).
- ``n_prompt_tokens_processed`` — prompt-eval progress; rises during prefill,
  then freezes at the prompt size during decode.
- ``n_prompt_tokens_cache`` — prompt-cache token count for the task.
- ``n_ctx`` — the slot's context window size.
- ``next_token[0].n_decoded`` / ``next_token[0].n_remain`` — tokens decoded
  and remaining for the task; both reset at task completion.

Delta semantics: per-slot counters are per-task and reset at completion, so
deltas are only computed between two polls observing the SAME ``id_task`` on
the same slot; a negative delta (restart or missed reset) yields ``None``,
never a garbage rate. Aggregated rates are ``sum(valid deltas) / wall`` where
wall is the monotonic time between two successful polls; rates are ``None``
when no valid delta exists (first poll, all-reset, or fetch failure).

Request summaries: when a slot transitions busy→idle (same task) or busy
with a different task, the PREVIOUS (last busy) observation is finalized into
a ``RequestSummary``. Counters come from the last busy poll, so a completion
inside one poll interval undercounts by at most one interval's tokens;
``duration_seconds`` spans first-to-last busy observation and is likewise a
lower bound. ``observed_from_start`` is True only when the poll immediately
before the task's first busy observation showed the slot idle.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlparse
from urllib.request import urlopen

_PHASE_DECODE = "decode"
_PHASE_PREFILL = "prefill"
_PHASE_IDLE = "idle"


class Opener(Protocol):
    """Fetch shape used by the clients; injectable so tests never do live HTTP."""

    def __call__(self, url: str, *, timeout: float) -> Any: ...


def _as_int(value: Any) -> int | None:
    """Coerce a JSON scalar to int; None or non-numeric (booleans excluded) becomes None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _root_url(url: str) -> str | None:
    """``scheme://netloc`` of a URL, dropping any path; None when unusable.

    A proxy-path prefix would be lost — a documented limitation shared with
    the previous metrics-based derivation. A malformed URL (``urlparse``
    ValueError, e.g. an invalid IPv6 host) is unusable → None, never raises.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _endpoint(server_url: str, path: str) -> str | None:
    """Derive an endpoint URL from the server root; None when the root is unusable."""
    root = _root_url(server_url)
    if root is None:
        return None
    return root + path


@dataclass(frozen=True)
class SlotState:
    """Per-slot state at one poll (current values, not deltas).

    Field-to-``/slots`` mapping: ``context_tokens`` is ``n_prompt_tokens``
    (the current context size — the upstream name is a misnomer),
    ``prompt_processed`` is ``n_prompt_tokens_processed``, ``cached_tokens``
    is ``n_prompt_tokens_cache``, ``decoded_tokens`` / ``remaining_tokens``
    come from ``next_token[0]``. ``phase`` is derived: ``decode`` when
    processing with decoded tokens, ``prefill`` when processing without any
    yet, ``idle`` otherwise. ``None`` fields mean the upstream field was
    absent or non-numeric (defensive parsing across builds).
    """

    id: int
    processing: bool
    phase: str
    task_id: int | None
    context_tokens: int | None
    prompt_processed: int | None
    cached_tokens: int | None
    decoded_tokens: int | None
    remaining_tokens: int | None
    ctx_size: int | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict (all fields present, None stays null)."""
        return {
            "id": self.id,
            "processing": self.processing,
            "phase": self.phase,
            "task_id": self.task_id,
            "context_tokens": self.context_tokens,
            "prompt_processed": self.prompt_processed,
            "cached_tokens": self.cached_tokens,
            "decoded_tokens": self.decoded_tokens,
            "remaining_tokens": self.remaining_tokens,
            "ctx_size": self.ctx_size,
        }


@dataclass(frozen=True)
class RequestSummary:
    """One completed (or interrupted) request, finalized at its busy→idle edge.

    Counters and duration derive from the busy observations only (last busy
    poll and first busy poll), so both are lower bounds bounded by the poll
    interval. ``prompt_tokens`` is the approximate prompt size (context minus
    decoded at the last busy poll, clamped at 0). ``observed_from_start`` is
    True only when the slot was seen idle in the poll immediately before this
    task's first busy observation; a daemon started mid-request, or a task
    that replaced another busy task between polls, reports False.
    """

    timestamp: datetime
    slot: int
    task_id: int | None
    prompt_tokens: int | None
    cached_tokens: int | None
    decoded_tokens: int | None
    duration_seconds: float | None
    tokens_per_second: float | None
    prefill_seconds: float | None
    prefill_tokens_per_second: float | None
    observed_from_start: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict; timestamp becomes UTC ISO-8601."""
        timestamp = self.timestamp
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return {
            "timestamp": timestamp.isoformat(),
            "slot": self.slot,
            "task_id": self.task_id,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "decoded_tokens": self.decoded_tokens,
            "duration_seconds": self.duration_seconds,
            "tokens_per_second": self.tokens_per_second,
            "prefill_seconds": self.prefill_seconds,
            "prefill_tokens_per_second": self.prefill_tokens_per_second,
            "observed_from_start": self.observed_from_start,
        }


@dataclass(frozen=True)
class LlmState:
    """One successful ``/slots`` poll: slot states, aggregates, completed requests.

    ``busy_slots`` counts ``is_processing`` slots (0 = idle; an unreachable
    endpoint yields ``None`` states upstream instead). ``phase`` aggregates
    the slots: ``decode`` when any slot decodes, else ``prefill``, else
    ``idle`` when at least one slot was parsed, else ``None`` (payload had
    no slot objects). Rates and deltas are per-interval (vs the previous
    poll of the same tasks) and ``None`` without a valid previous
    observation.
    """

    slots: tuple[SlotState, ...]
    busy_slots: int
    phase: str | None
    tokens_per_second: float | None
    prompt_tokens_per_second: float | None
    prompt_tokens_delta: int | None
    predicted_tokens_delta: int | None
    cached_tokens_delta: int | None
    completed_requests: tuple[RequestSummary, ...]


@dataclass
class _TaskObservation:
    """Per-task bookkeeping for one slot, alive while the task is observed.

    ``first_wall`` is the monotonic stamp of the task's first busy poll;
    ``last_growth_wall`` tracks the last poll where ``n_prompt_tokens_processed``
    grew (prefill-progress evidence for the summary's prefill window).
    """

    first_wall: float
    observed_from_start: bool
    last_growth_wall: float | None = None


@dataclass
class _SlotMemory:
    """Previous poll's state for one slot plus its in-flight task bookkeeping."""

    state: SlotState
    task: _TaskObservation | None


def _first_next_token(raw: dict[str, Any]) -> dict[str, Any] | None:
    """The ``next_token[0]`` object of a raw slot dict, or None when absent."""
    next_token = raw.get("next_token")
    if isinstance(next_token, list) and next_token and isinstance(next_token[0], dict):
        return next_token[0]
    return None


def parse_slots(payload: Any) -> list[SlotState]:
    """Parse a decoded ``/slots`` payload into slot states; non-list payload gives [].

    Each list item must be a JSON object; unusable items are skipped. Field
    extraction is defensive: every ``/slots`` key is optional and a missing
    or non-numeric value becomes ``None`` (``processing`` becomes ``False``).
    The slot ``id`` falls back to the list index when absent.
    """
    if not isinstance(payload, list):
        return []
    states: list[SlotState] = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, dict):
            continue
        next_token = _first_next_token(raw)
        processing = raw.get("is_processing") is True
        decoded = _as_int(next_token.get("n_decoded")) if next_token is not None else None
        if processing:
            phase = _PHASE_DECODE if (decoded or 0) > 0 else _PHASE_PREFILL
        else:
            phase = _PHASE_IDLE
        slot_id = _as_int(raw.get("id"))
        states.append(
            SlotState(
                id=slot_id if slot_id is not None else index,
                processing=processing,
                phase=phase,
                task_id=_as_int(raw.get("id_task")),
                context_tokens=_as_int(raw.get("n_prompt_tokens")),
                prompt_processed=_as_int(raw.get("n_prompt_tokens_processed")),
                cached_tokens=_as_int(raw.get("n_prompt_tokens_cache")),
                decoded_tokens=decoded,
                remaining_tokens=(
                    _as_int(next_token.get("n_remain")) if next_token is not None else None
                ),
                ctx_size=_as_int(raw.get("n_ctx")),
            )
        )
    return states


def _aggregate_phase(states: tuple[SlotState, ...]) -> str | None:
    """Aggregate phase: decode > prefill > idle; None when no slots were parsed."""
    phases = {state.phase for state in states}
    if _PHASE_DECODE in phases:
        return _PHASE_DECODE
    if _PHASE_PREFILL in phases:
        return _PHASE_PREFILL
    if states:
        return _PHASE_IDLE
    return None


def _nonneg_delta(current: int | None, previous: int | None) -> int | None:
    """Counter delta when both sides are present and non-negative; else None."""
    if current is None or previous is None:
        return None
    delta = current - previous
    return delta if delta >= 0 else None


def _rate(elapsed: float | None, total: int) -> float | None:
    """Aggregate rate: total over the poll interval; None without a positive elapsed."""
    if elapsed is None or elapsed <= 0:
        return None
    return total / elapsed


def _build_summary(
    prev: SlotState,
    task: _TaskObservation | None,
    wall: float,
    now_utc: datetime,
) -> RequestSummary:
    """Finalize a RequestSummary from the last busy observation of a task.

    ``duration_seconds`` spans the first-to-last busy observation (lower
    bound); the decode rate divides decoded tokens by it. Prefill duration
    spans the first busy observation to the last poll where
    ``n_prompt_tokens_processed`` grew — None when no growth was observed
    (fully cached prompt, or prefill completed within one poll interval).
    """
    duration: float | None = None
    rate: float | None = None
    prefill_seconds: float | None = None
    prefill_rate: float | None = None
    if task is not None:
        duration = wall - task.first_wall
        if duration > 0 and prev.decoded_tokens is not None:
            rate = prev.decoded_tokens / duration
        if task.last_growth_wall is not None and prev.context_tokens is not None:
            prefill_seconds = task.last_growth_wall - task.first_wall
            if prefill_seconds > 0:
                prefill_rate = prev.context_tokens / prefill_seconds
    prompt_tokens: int | None = None
    if prev.context_tokens is not None:
        prompt_tokens = max(0, prev.context_tokens - (prev.decoded_tokens or 0))
    return RequestSummary(
        timestamp=now_utc,
        slot=prev.id,
        task_id=prev.task_id,
        prompt_tokens=prompt_tokens,
        cached_tokens=prev.cached_tokens,
        decoded_tokens=prev.decoded_tokens,
        duration_seconds=duration,
        tokens_per_second=rate,
        prefill_seconds=prefill_seconds,
        prefill_tokens_per_second=prefill_rate,
        observed_from_start=task.observed_from_start if task is not None else False,
    )


class SlotsClient:
    """Polls ``/slots`` and derives live rates, phases, and request summaries.

    Contract (mirrors the previous MetricsClient): ``read`` never raises; any
    fetch/decode/parse failure returns ``None`` and leaves the previous
    observation state untouched. The first poll of a task carries ``None``
    deltas (no interval yet) but a confirmed ``busy_slots`` and ``phase``.
    Per-slot deltas require the same ``id_task`` in both polls; negative
    deltas (reset) yield ``None``. Slots that vanish from the payload are
    forgotten without an edge summary (no completion evidence). Completed
    requests accumulate in ``LlmState.completed_requests`` — callers drain
    them every tick (the Sampler buffers them and exposes ``drain_requests``).

    The monotonic clock is injectable for deterministic tests.
    """

    def __init__(
        self,
        opener: Opener = urlopen,
        timeout: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Store the opener, per-request timeout, and monotonic clock."""
        self._opener = opener
        self._timeout = timeout
        self._clock = clock
        self._slots: dict[int, _SlotMemory] = {}
        self._last_wall: float | None = None

    def read(self, server_url: str, now_utc: datetime) -> LlmState | None:
        """Fetch and parse the slots endpoint; None on any fetch or parse failure."""
        url = _endpoint(server_url, "/slots")
        if url is None:
            return None
        try:
            response = self._opener(url, timeout=self._timeout)
            payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, list):
            return None  # top level not an array (error object, HTML, ...): unreachable
        wall = self._clock()
        return self._update(parse_slots(payload), wall, now_utc)

    def _update(self, states: list[SlotState], wall: float, now_utc: datetime) -> LlmState:
        """Merge one poll into the slot memory; returns the aggregate LlmState."""
        completed: list[RequestSummary] = []
        memory: dict[int, _SlotMemory] = {}
        prompt_delta = 0
        predicted_delta = 0
        cached_delta = 0
        has_prompt = False
        has_predicted = False
        has_cached = False
        for state in states:
            key = state.id
            prev_memory = self._slots.get(key)
            prev = prev_memory.state if prev_memory is not None else None
            same_task = prev is not None and prev.task_id == state.task_id
            task = prev_memory.task if prev_memory is not None else None
            if (
                prev is not None
                and prev.processing
                and (not state.processing or state.task_id != prev.task_id)
            ):
                completed.append(_build_summary(prev, task, wall, now_utc))
                task = None
            prompt_d = predicted_d = cached_d = None
            if same_task and prev is not None:
                prompt_d = _nonneg_delta(state.prompt_processed, prev.prompt_processed)
                predicted_d = _nonneg_delta(state.decoded_tokens, prev.decoded_tokens)
                cached_d = _nonneg_delta(state.cached_tokens, prev.cached_tokens)
            if state.processing:
                if task is None or not same_task:
                    observed_from_start = prev is not None and not prev.processing
                    task = _TaskObservation(
                        first_wall=wall, observed_from_start=observed_from_start
                    )
                elif prompt_d is not None and prompt_d > 0 and state.prompt_processed is not None:
                    task.last_growth_wall = wall
            if prompt_d is not None:
                has_prompt = True
                prompt_delta += prompt_d
            if predicted_d is not None:
                has_predicted = True
                predicted_delta += predicted_d
            if cached_d is not None:
                has_cached = True
                cached_delta += cached_d
            memory[key] = _SlotMemory(state=state, task=task)
        self._slots = memory
        elapsed = None if self._last_wall is None else wall - self._last_wall
        self._last_wall = wall
        return LlmState(
            slots=tuple(states),
            busy_slots=sum(1 for state in states if state.processing),
            phase=_aggregate_phase(tuple(states)),
            tokens_per_second=_rate(elapsed, predicted_delta) if has_predicted else None,
            prompt_tokens_per_second=_rate(elapsed, prompt_delta) if has_prompt else None,
            prompt_tokens_delta=prompt_delta if has_prompt else None,
            predicted_tokens_delta=predicted_delta if has_predicted else None,
            cached_tokens_delta=cached_delta if has_cached else None,
            completed_requests=tuple(completed),
        )


def fetch_server_info(
    server_url: str, *, opener: Opener = urlopen, timeout: float = 2.0
) -> dict[str, Any] | None:
    """Fetch llama-server's ``/props`` metadata; None on ANY failure, never raises.

    Returns the raw parsed payload (a dict) so callers pick the fields they
    need — ``model_alias``, ``model_ftype``, ``build_info``, ``total_slots``,
    ``default_generation_settings.n_ctx``. The server root is derived from
    ``server_url`` (path component dropped), so a proxy-path prefix is lost
    (documented limitation).
    """
    url = _endpoint(server_url, "/props")
    if url is None:
        return None
    try:
        response = opener(url, timeout=timeout)
        payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def fetch_model_name(
    server_url: str, *, opener: Opener = urlopen, timeout: float = 2.0
) -> str | None:
    """Fetch the running model's name from llama-server's ``/v1/models`` endpoint.

    The server root is derived from ``server_url`` (path component dropped),
    so a proxy-path prefix would be lost (documented limitation). The first
    model's ``id`` is returned as a basename: a path-bearing id like
    ``/models/Qwen4-35B.gguf`` renders as ``Qwen4-35B.gguf``; a slash-free id
    is returned as-is.

    Returns None on ANY failure — an unusable URL, a network/HTTP error, a
    non-JSON body, or a payload lacking a non-empty string first-model
    ``id`` — and never raises.
    """
    url = _endpoint(server_url, "/v1/models")
    if url is None:
        return None
    try:
        response = opener(url, timeout=timeout)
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
