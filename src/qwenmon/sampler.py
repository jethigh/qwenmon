"""Per-tick orchestration: hardware and LLM state collection with the activity gate."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qwenmon.config import Config
from qwenmon.hardware import (
    CpuTimes,
    MemInfo,
    cpu_percent,
    read_cpu_temp,
    read_cpu_times,
    read_gpu,
    read_meminfo,
)
from qwenmon.llm import RequestSummary, SlotsClient, SlotState


@dataclass(frozen=True)
class Sample:
    """One activity-gated sample; serializes to a single JSONL record (21 keys).

    Every non-timestamp field is ``None`` when its source was unavailable,
    unreadable, or produced a non-finite value; ``None`` serializes to JSON null.
    """

    timestamp: datetime
    gpu_util_percent: float | None
    vram_used_bytes: int | None
    vram_total_bytes: int | None
    gpu_temp_celsius: float | None
    gpu_power_watts: float | None
    fan_rpm: int | None
    fan_percent: float | None
    cpu_percent: float | None
    cpu_temp_celsius: float | None
    mem_total_bytes: int | None
    mem_available_bytes: int | None
    swap_free_bytes: int | None
    tokens_per_second: float | None
    prompt_tokens_per_second: float | None
    prompt_tokens_delta: int | None
    predicted_tokens_delta: int | None
    busy_slots: int | None
    llm_phase: str | None
    cached_tokens_delta: int | None
    slots: tuple[SlotState, ...] | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict; timestamp becomes UTC ISO-8601, None stays null.

        Callers pass aware UTC datetimes; a naive timestamp is treated as UTC
        (the UTC offset is attached at serialization time) so the record always
        carries an unambiguous offset. ``slots`` serializes to a list of
        ``SlotState.to_dict()`` objects (possibly empty), or null when the
        ``/slots`` endpoint was unreachable.
        """
        timestamp = self.timestamp
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return {
            "timestamp": timestamp.isoformat(),
            "gpu_util_percent": self.gpu_util_percent,
            "vram_used_bytes": self.vram_used_bytes,
            "vram_total_bytes": self.vram_total_bytes,
            "gpu_temp_celsius": self.gpu_temp_celsius,
            "gpu_power_watts": self.gpu_power_watts,
            "fan_rpm": self.fan_rpm,
            "fan_percent": self.fan_percent,
            "cpu_percent": self.cpu_percent,
            "cpu_temp_celsius": self.cpu_temp_celsius,
            "mem_total_bytes": self.mem_total_bytes,
            "mem_available_bytes": self.mem_available_bytes,
            "swap_free_bytes": self.swap_free_bytes,
            "tokens_per_second": self.tokens_per_second,
            "prompt_tokens_per_second": self.prompt_tokens_per_second,
            "prompt_tokens_delta": self.prompt_tokens_delta,
            "predicted_tokens_delta": self.predicted_tokens_delta,
            "busy_slots": self.busy_slots,
            "llm_phase": self.llm_phase,
            "cached_tokens_delta": self.cached_tokens_delta,
            "slots": None if self.slots is None else [slot.to_dict() for slot in self.slots],
        }


def _sanitize(value: float | None) -> float | None:
    """Return the value only if it is a finite float; None or non-finite becomes None.

    Non-finite values (NaN/Inf) reaching a Sample field would make ``json.dumps``
    emit the invalid JSON tokens ``NaN``/``Infinity``, so they are dropped here.
    """
    if value is None or not math.isfinite(value):
        return None
    return value


def _is_active(gpu_util: float | None, llm_values: tuple[float | int | None, ...]) -> bool:
    """Activity gate: record iff GPU utilization is above zero or any LLM delta is nonzero.

    ``gpu_util`` and the four LLM delta values must already be sanitized: a None
    (failed or missing source) never counts as activity, and neither does a zero.
    """
    if gpu_util is not None and gpu_util > 0:
        return True
    return any(value is not None and value != 0 for value in llm_values)


class Sampler:
    """Collects hardware and LLM state each tick and applies the activity gate.

    All sources are injected: the GPU sysfs tree comes from ``config.gpu_path``,
    the procfs files from ``proc_stat_path``/``proc_meminfo_path``, the CPU
    temperature from the hwmon tree at ``hwmon_path``, and the LLM state from
    the injected ``SlotsClient``. Source failures degrade to None fields and
    never raise; only the activity gate can suppress a tick.

    Collection is split in two: :meth:`collect_sample` always reads every
    source and returns a fully populated ``Sample`` (None fields for failed or
    unavailable sources), while :meth:`collect` delegates to it and applies the
    activity gate.

    Activity gate: a tick is recorded iff GPU utilization is greater than 0, or
    any of the four LLM delta fields (``tokens_per_second``,
    ``prompt_tokens_per_second``, ``prompt_tokens_delta``,
    ``predicted_tokens_delta``) is not None and not equal to 0. A repeated
    identical counter (zero deltas) therefore does not count as activity, and
    neither does a failed source (None). Non-finite values are sanitized to
    None before the gate, so they never count as activity and never reach
    ``json.dumps`` as NaN/Infinity.

    ``busy_slots``, ``llm_phase``, ``cached_tokens_delta``, and ``slots`` are
    propagated into every ``Sample`` for display purposes but intentionally do
    NOT feed the activity gate (ADR 0002): a busy-but-stalled server must not
    by itself cause samples to be recorded.

    Completed-request summaries: every successful ``/slots`` poll may carry
    ``RequestSummary`` objects finalized at busy→idle edges;
    :meth:`collect_sample` buffers them and :meth:`drain_requests` pops the
    buffer for the caller (the daemon writes them to the requests JSONL,
    ungated by the activity gate).
    """

    def __init__(
        self,
        config: Config,
        client: SlotsClient,
        proc_stat_path: Path = Path("/proc/stat"),
        proc_meminfo_path: Path = Path("/proc/meminfo"),
        hwmon_path: Path = Path("/sys/class/hwmon"),
    ) -> None:
        self._config = config
        self._client = client
        self._proc_stat_path = proc_stat_path
        self._proc_meminfo_path = proc_meminfo_path
        self._hwmon_path = hwmon_path
        self._gpu_path = config.gpu_path
        self._prev_cpu: CpuTimes | None = None
        self._pending_requests: list[RequestSummary] = []

    def collect_sample(self, now_utc: datetime) -> Sample:
        """Collect one sample from every source without applying the activity gate.

        Always returns a fully populated ``Sample``: fields whose source was
        unavailable or failed degrade to ``None`` instead of raising, so the
        caller always receives a record regardless of source health. When the
        ``/slots`` poll succeeds, any ``completed_requests`` it carries are
        buffered for :meth:`drain_requests`.
        """
        gpu = read_gpu(self._gpu_path)

        mem: MemInfo | None
        try:
            mem = read_meminfo(self._proc_meminfo_path)
        except OSError:
            mem = None

        cpu_value: float | None = None
        curr_cpu: CpuTimes | None
        try:
            curr_cpu = read_cpu_times(self._proc_stat_path)
        except (OSError, ValueError):
            curr_cpu = None
        if curr_cpu is not None:
            if self._prev_cpu is not None:
                cpu_value = cpu_percent(self._prev_cpu, curr_cpu)
            self._prev_cpu = curr_cpu

        cpu_temp = _sanitize(read_cpu_temp(self._hwmon_path))  # never raises: failure is None

        state = self._client.read(self._config.server_url, now_utc)
        if state is not None:
            self._pending_requests.extend(state.completed_requests)

        gpu_util = _sanitize(gpu.util_percent)
        gpu_temp = _sanitize(gpu.temp_celsius)
        fan_percent = _sanitize(gpu.fan_percent)
        tokens_per_second = _sanitize(state.tokens_per_second) if state is not None else None
        prompt_tokens_per_second = (
            _sanitize(state.prompt_tokens_per_second) if state is not None else None
        )
        prompt_tokens_delta = state.prompt_tokens_delta if state is not None else None
        predicted_tokens_delta = state.predicted_tokens_delta if state is not None else None
        busy_slots = state.busy_slots if state is not None else None
        llm_phase = state.phase if state is not None else None
        cached_tokens_delta = state.cached_tokens_delta if state is not None else None
        slots = state.slots if state is not None else None

        return Sample(
            timestamp=now_utc,
            gpu_util_percent=gpu_util,
            vram_used_bytes=gpu.vram_used_bytes,
            vram_total_bytes=gpu.vram_total_bytes,
            gpu_temp_celsius=gpu_temp,
            gpu_power_watts=_sanitize(gpu.power_watts),
            fan_rpm=gpu.fan_rpm,
            fan_percent=fan_percent,
            cpu_percent=_sanitize(cpu_value),
            cpu_temp_celsius=cpu_temp,
            mem_total_bytes=mem.mem_total_bytes if mem is not None else None,
            mem_available_bytes=mem.mem_available_bytes if mem is not None else None,
            swap_free_bytes=mem.swap_free_bytes if mem is not None else None,
            tokens_per_second=tokens_per_second,
            prompt_tokens_per_second=prompt_tokens_per_second,
            prompt_tokens_delta=prompt_tokens_delta,
            predicted_tokens_delta=predicted_tokens_delta,
            busy_slots=busy_slots,
            llm_phase=llm_phase,
            cached_tokens_delta=cached_tokens_delta,
            slots=slots,
        )

    def collect(self, now_utc: datetime) -> Sample | None:
        """Collect one gated sample; returns None when the activity gate suppresses the tick.

        Delegates collection to :meth:`collect_sample` and applies the activity
        gate to the sanitized fields of the resulting sample. Completed-request
        summaries are buffered even on gated ticks (the gate only suppresses the
        sample record, never the summaries).
        """
        sample = self.collect_sample(now_utc)
        llm_values = (
            sample.tokens_per_second,
            sample.prompt_tokens_per_second,
            sample.prompt_tokens_delta,
            sample.predicted_tokens_delta,
        )
        if not _is_active(sample.gpu_util_percent, llm_values):
            return None
        return sample

    def drain_requests(self) -> tuple[RequestSummary, ...]:
        """Pop and return the buffered completed-request summaries.

        Returns the summaries buffered by the :meth:`collect_sample` calls
        since the previous drain, in buffer order; an empty tuple when nothing
        completed. The buffer is cleared, so each summary is returned exactly
        once.
        """
        if not self._pending_requests:
            return ()
        drained = tuple(self._pending_requests)
        self._pending_requests.clear()
        return drained
