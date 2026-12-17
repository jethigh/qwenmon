"""Tests for sampler.py: orchestration, activity gate, Sample schema (fixture-driven)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcStatSnapshots

from qwenmon.config import Config
from qwenmon.llm import LlmState, RequestSummary, SlotsClient, SlotState
from qwenmon.sampler import Sample, Sampler

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
NOW_ISO = "2026-12-13T12:00:00+00:00"
URL = "http://localhost:8080"
# Tests must never read the live /sys tree (AGENTS.md): this nonexistent hwmon
# root makes read_cpu_temp degrade deterministically to None. The happy-path
# test injects the fake_cpu_hwmon_tree fixture instead.
_MISSING_HWMON = Path("/nonexistent-qwenmon-test-hwmon")

EXPECTED_KEYS = {
    "timestamp",
    "gpu_util_percent",
    "vram_used_bytes",
    "vram_total_bytes",
    "gpu_temp_celsius",
    "gpu_power_watts",
    "fan_rpm",
    "fan_percent",
    "cpu_percent",
    "cpu_temp_celsius",
    "mem_total_bytes",
    "mem_available_bytes",
    "swap_free_bytes",
    "tokens_per_second",
    "prompt_tokens_per_second",
    "prompt_tokens_delta",
    "predicted_tokens_delta",
    "busy_slots",
    "llm_phase",
    "cached_tokens_delta",
    "slots",
}

_BUSY_STATE = LlmState(
    slots=(),
    busy_slots=1,
    phase="decode",
    tokens_per_second=95.26,
    prompt_tokens_per_second=409.6,
    prompt_tokens_delta=128,
    predicted_tokens_delta=1024,
    cached_tokens_delta=64,
    completed_requests=(),
)
_ZERO_STATE = LlmState(
    slots=(),
    busy_slots=0,
    phase="idle",
    tokens_per_second=0.0,
    prompt_tokens_per_second=0.0,
    prompt_tokens_delta=0,
    predicted_tokens_delta=0,
    cached_tokens_delta=0,
    completed_requests=(),
)

_SLOT = SlotState(
    id=0,
    processing=True,
    phase="decode",
    task_id=7,
    context_tokens=576,
    prompt_processed=512,
    cached_tokens=128,
    decoded_tokens=64,
    remaining_tokens=448,
    ctx_size=16384,
)
_SUMMARY = RequestSummary(
    timestamp=NOW,
    slot=0,
    task_id=7,
    prompt_tokens=512,
    cached_tokens=128,
    decoded_tokens=64,
    duration_seconds=0.7,
    tokens_per_second=91.43,
    prefill_seconds=None,
    prefill_tokens_per_second=None,
    observed_from_start=True,
)

# Reachable /slots shapes where every rate/delta field is None: an empty payload
# (daemon start) and a task's first poll (no prior observation to delta against).
# Both carry confirmed busy/phase but can never satisfy the activity gate.
_FIRST_TICK_STATE = LlmState(
    slots=(),
    busy_slots=0,
    phase=None,
    tokens_per_second=None,
    prompt_tokens_per_second=None,
    prompt_tokens_delta=None,
    predicted_tokens_delta=None,
    cached_tokens_delta=None,
    completed_requests=(),
)
_FIRST_POLL_STATE = LlmState(
    slots=(_SLOT,),
    busy_slots=1,
    phase="decode",
    tokens_per_second=None,
    prompt_tokens_per_second=None,
    prompt_tokens_delta=None,
    predicted_tokens_delta=None,
    cached_tokens_delta=None,
    completed_requests=(),
)

# Gate-neutral procfs contents: zero CPU delta between ticks, known meminfo values.
VALID_STAT = "cpu  0 0 0 0 0 0 0 0 0 0\n"
VALID_MEMINFO = (
    "MemTotal:       32749876 kB\n"
    "MemAvailable:   24589120 kB\n"
    "SwapTotal:       8388604 kB\n"
    "SwapFree:        7001234 kB\n"
)


def _config(gpu_path: Path) -> Config:
    return Config(
        server_url=URL,
        interval=1.0,
        output=Path("qwenmon.jsonl"),
        requests_output=Path("qwenmon-requests.jsonl"),
        gpu_path=gpu_path,
    )


class StubClient(SlotsClient):
    """SlotsClient stand-in returning queued states; records the read arguments."""

    def __init__(self, states: list[LlmState | None]) -> None:
        super().__init__()
        self._states = list(states)
        self.reads: list[tuple[str, datetime]] = []

    def read(self, server_url: str, now_utc: datetime) -> LlmState | None:
        self.reads.append((server_url, now_utc))
        return self._states.pop(0)


def _sample(**overrides: Any) -> Sample:
    """A fully populated Sample, with per-test field overrides."""
    fields: dict[str, Any] = {
        "timestamp": NOW,
        "gpu_util_percent": 85.0,
        "vram_used_bytes": 4563402752,
        "vram_total_bytes": 12884901888,
        "gpu_temp_celsius": 58.5,
        "gpu_power_watts": 75.0,
        "fan_rpm": 1850,
        "fan_percent": 37.0,
        "cpu_percent": 12.5,
        "cpu_temp_celsius": 52.3,
        "mem_total_bytes": 32749876 * 1024,
        "mem_available_bytes": 24589120 * 1024,
        "swap_free_bytes": 7001234 * 1024,
        "tokens_per_second": 95.26,
        "prompt_tokens_per_second": 409.6,
        "prompt_tokens_delta": 128,
        "predicted_tokens_delta": 1024,
        "busy_slots": 1,
        "llm_phase": "decode",
        "cached_tokens_delta": 64,
        "slots": (_SLOT,),
    }
    fields.update(overrides)
    return Sample(**fields)


@pytest.fixture
def proc_files(tmp_path: Path) -> tuple[Path, Path]:
    """Valid fake /proc/stat and /proc/meminfo files (zero CPU delta; gate-neutral)."""
    stat = tmp_path / "proc_stat"
    mem = tmp_path / "proc_meminfo"
    stat.write_text(VALID_STAT)
    mem.write_text(VALID_MEMINFO)
    return stat, mem


def _set_gpu_util(gpu_tree: Path, util: str) -> None:
    (gpu_tree / "gpu_busy_percent").write_text(f"{util}\n")


# --- Sample.to_dict serialization ---


def test_to_dict_keys_match_schema_exactly() -> None:
    record = _sample().to_dict()
    assert set(record) == EXPECTED_KEYS
    assert len(record) == 21


def test_to_dict_timestamp_is_utc_iso_string() -> None:
    assert _sample().to_dict()["timestamp"] == NOW_ISO


def test_to_dict_naive_timestamp_is_treated_as_utc() -> None:
    naive = datetime(2026, 12, 13, 12, 0, 0)
    assert _sample(timestamp=naive).to_dict()["timestamp"] == NOW_ISO


def test_to_dict_none_fields_stay_none() -> None:
    record = _sample(gpu_temp_celsius=None, cpu_percent=None, tokens_per_second=None).to_dict()
    assert record["gpu_temp_celsius"] is None
    assert record["cpu_percent"] is None
    assert record["tokens_per_second"] is None
    assert json.loads(json.dumps(record)) == record


def test_to_dict_slots_serialize_as_objects_or_null() -> None:
    record = _sample().to_dict()
    assert record["slots"] == [_SLOT.to_dict()]
    assert json.loads(json.dumps(record, allow_nan=False)) == record
    empty = _sample(slots=()).to_dict()
    assert empty["slots"] == []  # reachable with no slot objects: empty array, not null
    unreachable = _sample(slots=None).to_dict()
    assert unreachable["slots"] is None


def test_to_dict_llm_display_fields_present() -> None:
    record = _sample().to_dict()
    assert record["busy_slots"] == 1
    assert record["llm_phase"] == "decode"
    assert record["cached_tokens_delta"] == 64


def test_to_dict_gpu_power_watts_present_and_null_capable() -> None:
    # Additive telemetry key: present with the fixture value, null when the
    # source failed, and still valid JSON either way.
    record = _sample().to_dict()
    assert record["gpu_power_watts"] == 75.0
    null_record = _sample(gpu_power_watts=None).to_dict()
    assert null_record["gpu_power_watts"] is None
    assert json.loads(json.dumps(null_record)) == null_record


def test_to_dict_cpu_temp_celsius_present_and_null_capable() -> None:
    # Additive telemetry key: present with the fixture value, null when the
    # hwmon source failed, and still valid JSON either way.
    record = _sample().to_dict()
    assert record["cpu_temp_celsius"] == 52.3
    null_record = _sample(cpu_temp_celsius=None).to_dict()
    assert null_record["cpu_temp_celsius"] is None
    assert json.loads(json.dumps(null_record)) == null_record


# --- Happy path and CPU delta state ---


def test_collect_happy_path_populates_every_field(
    fake_gpu_tree: Path,
    fake_cpu_hwmon_tree: Path,
    fake_proc_stat: ProcStatSnapshots,
    fake_meminfo: str,
    tmp_path: Path,
) -> None:
    stat = tmp_path / "stat"
    stat.write_text(fake_proc_stat.first)
    mem = tmp_path / "meminfo"
    mem.write_text(fake_meminfo)
    client = StubClient([_BUSY_STATE, _BUSY_STATE])
    sampler = Sampler(_config(fake_gpu_tree), client, stat, mem, hwmon_path=fake_cpu_hwmon_tree)

    first = sampler.collect(NOW)
    stat.write_text(fake_proc_stat.second)
    second = sampler.collect(NOW)

    assert first is not None  # busy GPU passes the gate on the warm-up tick
    assert first.cpu_percent is None  # no previous CPU reading yet
    assert second is not None
    assert second == Sample(
        timestamp=NOW,
        gpu_util_percent=85.0,
        vram_used_bytes=4563402752,
        vram_total_bytes=12884901888,
        gpu_temp_celsius=58.5,
        gpu_power_watts=75.5,  # fake_gpu_tree power1_average: 75500000 µW
        fan_rpm=1850,
        fan_percent=37.0,
        cpu_percent=fake_proc_stat.expected_cpu_percent,
        cpu_temp_celsius=52.3,  # fake_cpu_hwmon_tree k10temp temp1_input: 52300 milli-°C
        mem_total_bytes=32749876 * 1024,
        mem_available_bytes=24589120 * 1024,
        swap_free_bytes=7001234 * 1024,
        tokens_per_second=95.26,
        prompt_tokens_per_second=409.6,
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
        busy_slots=1,
        llm_phase="decode",
        cached_tokens_delta=64,
        slots=(),
    )
    record = second.to_dict()
    assert set(record) == EXPECTED_KEYS
    assert record["timestamp"] == NOW_ISO
    assert json.loads(json.dumps(record)) == record
    assert client.reads == [(URL, NOW), (URL, NOW)]  # server URL + tick stamped each read


def test_collect_cpu_delta_is_none_on_first_tick_then_percent(
    fake_gpu_tree: Path,
    fake_proc_stat: ProcStatSnapshots,
    tmp_path: Path,
) -> None:
    stat = tmp_path / "stat"
    stat.write_text(fake_proc_stat.first)
    mem = tmp_path / "meminfo"
    mem.write_text(VALID_MEMINFO)
    sampler = Sampler(
        _config(fake_gpu_tree),
        StubClient([_ZERO_STATE, _ZERO_STATE]),
        stat,
        mem,
        hwmon_path=_MISSING_HWMON,
    )

    first = sampler.collect(NOW)
    assert first is not None
    assert first.cpu_percent is None

    stat.write_text(fake_proc_stat.second)
    second = sampler.collect(NOW)
    assert second is not None
    assert second.cpu_percent == fake_proc_stat.expected_cpu_percent == 12.5


# --- Activity gate ---


def test_gate_idle_gpu_with_zero_deltas_returns_none(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_ZERO_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    assert sampler.collect(NOW) is None


def test_gate_busy_gpu_with_unavailable_llm_source_returns_sample(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([None]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.gpu_util_percent == 85.0
    assert sample.tokens_per_second is None
    assert sample.prompt_tokens_per_second is None
    assert sample.prompt_tokens_delta is None
    assert sample.predicted_tokens_delta is None


def test_gate_idle_gpu_with_nonzero_delta_returns_sample(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(
        slots=(),
        busy_slots=0,
        phase=None,
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=0,
        predicted_tokens_delta=1024,  # generation activity, no prompt activity
        cached_tokens_delta=None,
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.gpu_util_percent == 0.0
    assert sample.predicted_tokens_delta == 1024


def test_gate_negative_delta_counts_as_activity(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(  # counter reset: nonzero, so still activity
        slots=(),
        busy_slots=0,
        phase=None,
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=-5,
        predicted_tokens_delta=0,
        cached_tokens_delta=None,
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.prompt_tokens_delta == -5


def test_gate_missing_gpu_read_with_delta_returns_sample(
    tmp_path: Path, proc_files: tuple[Path, Path]
) -> None:
    missing_gpu = tmp_path / "missing-gpu"  # read_gpu degrades to all-None GpuStats
    stat, mem = proc_files
    sampler = Sampler(
        _config(missing_gpu), StubClient([_BUSY_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.gpu_util_percent is None
    assert sample.vram_used_bytes is None
    assert sample.tokens_per_second == 95.26


def test_gate_all_idle_returns_none(fake_gpu_tree: Path, proc_files: tuple[Path, Path]) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_ZERO_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    assert sampler.collect(NOW) is None

    sampler_none = Sampler(
        _config(fake_gpu_tree), StubClient([None]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    assert sampler_none.collect(NOW) is None


def test_gate_never_opens_on_busy_display_signal(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    # ADR 0002 lock-in: a busy server with stalled counters must NOT open the
    # gate by itself — busy_slots, llm_phase, cached_tokens_delta, and slots
    # are display-only.
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(
        slots=(_SLOT,),
        busy_slots=2,
        phase="decode",
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        cached_tokens_delta=512,  # nonzero cache activity alone must not gate
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state, state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    ungated = sampler.collect_sample(NOW)
    assert ungated.busy_slots == 2  # propagated for display
    assert ungated.llm_phase == "decode"
    assert ungated.cached_tokens_delta == 512
    assert ungated.slots == (_SLOT,)

    assert sampler.collect(NOW) is None  # gate unchanged: no GPU/delta activity


# --- collect_sample / collect split ---


@pytest.mark.parametrize(
    "state",
    [
        _ZERO_STATE,
        None,  # /slots endpoint unreachable: all LLM fields are None
    ],
)
def test_collect_sample_returns_sample_on_idle_tick(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], state: LlmState | None
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state, state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sample = sampler.collect_sample(NOW)
    assert sample is not None  # collect_sample never applies the gate
    assert isinstance(sample, Sample)
    assert sample.gpu_util_percent == 0.0
    assert sample.tokens_per_second is None or sample.tokens_per_second == 0.0
    assert sample.predicted_tokens_delta in (None, 0)

    assert sampler.collect(NOW) is None  # the gate still suppresses the idle tick


@pytest.mark.parametrize(
    ("state", "expected_busy_slots", "expected_phase", "expected_slots"),
    [
        # Daemon start: /slots reachable but empty — nothing to delta against,
        # and no parsed slots means phase stays None.
        (_FIRST_TICK_STATE, 0, None, ()),
        # A task's first poll: busy and phase are confirmed, but every rate
        # and delta is None until a second poll of the same task exists.
        (_FIRST_POLL_STATE, 1, "decode", (_SLOT,)),
    ],
)
def test_collect_sample_propagates_none_deltas_and_gate_stays_closed(
    fake_gpu_tree: Path,
    proc_files: tuple[Path, Path],
    state: LlmState,
    expected_busy_slots: int,
    expected_phase: str | None,
    expected_slots: tuple[SlotState, ...],
) -> None:
    # Reachable all-None-delta shapes (Step 3 audit): collect_sample must
    # propagate the confirmed display fields with None deltas, while the gate
    # still suppresses the tick — None never counts as activity, and busy
    # slots / phase never gate on their own (ADR 0002).
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state, state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sample = sampler.collect_sample(NOW)
    assert sample is not None  # collect_sample never applies the gate
    assert sample.tokens_per_second is None
    assert sample.prompt_tokens_per_second is None
    assert sample.prompt_tokens_delta is None
    assert sample.predicted_tokens_delta is None
    assert sample.busy_slots == expected_busy_slots  # confirmed fields propagate
    assert sample.llm_phase == expected_phase
    assert sample.cached_tokens_delta is None
    assert sample.slots == expected_slots

    assert sampler.collect(NOW) is None  # GPU 0 + all-None deltas: gate suppresses


def test_collect_sample_and_collect_agree_on_busy_tick(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files

    def _fresh_sampler() -> Sampler:
        return Sampler(
            _config(fake_gpu_tree), StubClient([_BUSY_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
        )

    sample = _fresh_sampler().collect_sample(NOW)
    gated = _fresh_sampler().collect(NOW)

    assert gated is not None
    assert gated == sample  # same underlying data, gate lets busy ticks through
    assert sample.gpu_util_percent == 85.0
    assert sample.tokens_per_second == 95.26
    assert sample.predicted_tokens_delta == 1024


def test_collect_sample_propagates_llm_display_fields(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(
        slots=(_SLOT,),
        busy_slots=2,
        phase="prefill",
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        cached_tokens_delta=3,
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sample = sampler.collect_sample(NOW)
    assert sample.busy_slots == 2
    assert sample.llm_phase == "prefill"
    assert sample.cached_tokens_delta == 3
    assert sample.slots == (_SLOT,)
    record = sample.to_dict()
    assert record["busy_slots"] == 2
    assert record["llm_phase"] == "prefill"
    assert record["cached_tokens_delta"] == 3
    assert record["slots"] == [_SLOT.to_dict()]
    assert json.loads(json.dumps(record, allow_nan=False)) == record


def test_collect_sample_llm_fields_zero_stay_zero(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_ZERO_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sample = sampler.collect_sample(NOW)
    assert sample.busy_slots == 0  # idle server: distinct from None (unreachable)
    assert sample.llm_phase == "idle"
    assert sample.cached_tokens_delta == 0
    assert sample.to_dict()["busy_slots"] == 0


def test_collect_sample_llm_fields_none_when_unreachable(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([None]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sample = sampler.collect_sample(NOW)
    assert sample.busy_slots is None
    assert sample.llm_phase is None
    assert sample.cached_tokens_delta is None
    assert sample.slots is None
    record = sample.to_dict()
    assert record["busy_slots"] is None
    assert record["llm_phase"] is None
    assert record["cached_tokens_delta"] is None
    assert record["slots"] is None


# --- Request-summary drain buffering ---


def test_drain_requests_empty_by_default(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_BUSY_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    assert sampler.drain_requests() == ()


def test_drain_requests_returns_buffered_summaries_once(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    state = LlmState(
        slots=(),
        busy_slots=0,
        phase="idle",
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=None,
        predicted_tokens_delta=None,
        cached_tokens_delta=None,
        completed_requests=(_SUMMARY,),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sampler.collect_sample(NOW)
    assert sampler.drain_requests() == (_SUMMARY,)
    assert sampler.drain_requests() == ()  # buffer cleared: each summary returned once


def test_drain_requests_accumulates_across_ticks(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    first = LlmState(
        slots=(),
        busy_slots=0,
        phase="idle",
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=None,
        predicted_tokens_delta=None,
        cached_tokens_delta=None,
        completed_requests=(),
    )
    second = LlmState(
        slots=(),
        busy_slots=0,
        phase="idle",
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=None,
        predicted_tokens_delta=None,
        cached_tokens_delta=None,
        completed_requests=(_SUMMARY,),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([first, second]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    sampler.collect_sample(NOW)
    assert sampler.drain_requests() == ()  # nothing completed on tick 1
    sampler.collect_sample(NOW)
    assert sampler.drain_requests() == (_SUMMARY,)  # tick 2's completion is drained


def test_gated_collect_still_buffers_summaries(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    # The activity gate suppresses the sample record only; completed-request
    # summaries must survive a gated tick (they are written ungated by main).
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(
        slots=(),
        busy_slots=0,
        phase="idle",
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        cached_tokens_delta=0,
        completed_requests=(_SUMMARY,),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )

    assert sampler.collect(NOW) is None  # gated out
    assert sampler.drain_requests() == (_SUMMARY,)  # but buffered and drainable


# --- Source failure tolerance ---


def test_collect_survives_missing_proc_stat(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    _, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree),
        StubClient([_ZERO_STATE]),
        tmp_path / "missing-stat",
        mem,
        hwmon_path=_MISSING_HWMON,
    )
    sample = sampler.collect(NOW)
    assert sample is not None  # busy GPU still passes the gate
    assert sample.cpu_percent is None
    assert sample.gpu_util_percent == 85.0
    assert sample.mem_total_bytes == 32749876 * 1024


@pytest.mark.parametrize(
    "content",
    [
        "no aggregate cpu line at all\n",  # OSError from read_cpu_times
        "cpu  abc 1 2 3 4 5 6 7 8 9\n",  # ValueError from read_cpu_times
    ],
)
def test_collect_survives_malformed_proc_stat(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path, content: str
) -> None:
    stat = tmp_path / "stat"
    stat.write_text(content)
    _, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_ZERO_STATE]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.cpu_percent is None


@pytest.mark.parametrize("failure", ["missing_file", "no_aggregate_line", "non_int_counters"])
def test_collect_preserves_cpu_prev_state_across_failed_read(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path, failure: str
) -> None:
    stat = tmp_path / "stat"
    _, mem = proc_files
    stat.write_text("cpu  100 0 0 900 0 0 0 0\n")  # stat A
    sampler = Sampler(
        _config(fake_gpu_tree),
        StubClient([_ZERO_STATE] * 3),
        stat,
        mem,
        hwmon_path=_MISSING_HWMON,
    )

    first = sampler.collect(NOW)
    assert first is not None  # busy GPU passes the gate
    assert first.cpu_percent is None  # warm-up tick: no previous reading yet

    if failure == "missing_file":
        stat.unlink()  # FileNotFoundError (OSError)
    elif failure == "no_aggregate_line":
        stat.write_text("cpu0  100 0 0 900 0 0 0 0\n")  # per-core lines only -> OSError
    else:  # "non_int_counters"
        stat.write_text("cpu  abc 0 0 900 0 0 0 0\n")  # ValueError
    second = sampler.collect(NOW)
    assert second is not None
    assert second.cpu_percent is None

    stat.write_text("cpu  200 0 0 950 0 0 0 0\n")  # stat B; prev must still be A
    third = sampler.collect(NOW)
    assert third is not None
    # Cross-gap arithmetic A -> B: total 1000 -> 1150 (delta 150),
    # busy 100 -> 200 (delta 100) -> 100 / 150 * 100 = 66.7, not None.
    assert third.cpu_percent == 66.7


def test_collect_survives_missing_meminfo(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    stat, _ = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree),
        StubClient([_ZERO_STATE]),
        stat,
        tmp_path / "missing-meminfo",
        hwmon_path=_MISSING_HWMON,
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.mem_total_bytes is None
    assert sample.mem_available_bytes is None
    assert sample.swap_free_bytes is None
    assert sample.cpu_percent is None  # unrelated source unaffected


def test_collect_missing_hwmon_root_degrades_cpu_temp_to_none(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    stat, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree),
        StubClient([_BUSY_STATE]),
        stat,
        mem,
        hwmon_path=tmp_path / "no-such-hwmon",  # read_cpu_temp never raises: degrades to None
    )
    sample = sampler.collect(NOW)
    assert sample is not None  # busy GPU still passes the gate
    assert sample.cpu_temp_celsius is None
    assert sample.gpu_util_percent == 85.0  # unrelated sources stay populated
    assert sample.tokens_per_second == 95.26
    assert sample.mem_total_bytes == 32749876 * 1024


def test_collect_sample_source_failure_returns_none_fields_without_raising(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    missing_gpu = tmp_path / "missing-gpu"  # read_gpu degrades to all-None GpuStats
    stat = tmp_path / "stat"
    stat.write_text("no aggregate cpu line\n")  # read_cpu_times raises OSError
    sampler = Sampler(
        _config(missing_gpu),
        StubClient([None]),  # /slots endpoint unavailable
        stat,
        tmp_path / "missing-meminfo",
        hwmon_path=_MISSING_HWMON,
    )

    sample = sampler.collect_sample(NOW)  # must not raise on any source failure
    assert sample is not None
    assert sample.timestamp == NOW
    assert sample.gpu_util_percent is None
    assert sample.vram_used_bytes is None
    assert sample.vram_total_bytes is None
    assert sample.gpu_temp_celsius is None
    assert sample.gpu_power_watts is None
    assert sample.fan_rpm is None
    assert sample.fan_percent is None
    assert sample.cpu_percent is None
    assert sample.cpu_temp_celsius is None
    assert sample.mem_total_bytes is None
    assert sample.mem_available_bytes is None
    assert sample.swap_free_bytes is None
    assert sample.tokens_per_second is None
    assert sample.prompt_tokens_per_second is None
    assert sample.prompt_tokens_delta is None
    assert sample.predicted_tokens_delta is None
    assert sample.busy_slots is None
    assert sample.llm_phase is None
    assert sample.cached_tokens_delta is None
    assert sample.slots is None
    record = sample.to_dict()
    assert set(record) == EXPECTED_KEYS
    assert json.loads(json.dumps(record)) == record


# --- Non-finite sanitization (Step 4 audit carry-forward) ---


def test_collect_sanitizes_non_finite_llm_rates(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    state = LlmState(
        slots=(),
        busy_slots=1,
        phase="decode",
        tokens_per_second=float("nan"),
        prompt_tokens_per_second=float("inf"),
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
        cached_tokens_delta=64,
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.tokens_per_second is None
    assert sample.prompt_tokens_per_second is None
    assert sample.prompt_tokens_delta == 128  # int deltas are unaffected
    assert sample.predicted_tokens_delta == 1024
    record = sample.to_dict()
    assert record["tokens_per_second"] is None
    assert record["prompt_tokens_per_second"] is None
    payload = json.dumps(record, allow_nan=False)  # raises if NaN/Inf leaked through
    assert "NaN" not in payload
    assert "Infinity" not in payload
    assert json.loads(payload) == record


def test_non_finite_rates_never_count_as_activity(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    state = LlmState(  # sanitizes to all-None rates; zero int deltas
        slots=(),
        busy_slots=0,
        phase="idle",
        tokens_per_second=float("nan"),
        prompt_tokens_per_second=float("inf"),
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        cached_tokens_delta=0,
        completed_requests=(),
    )
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([state]), stat, mem, hwmon_path=_MISSING_HWMON
    )
    assert sampler.collect(NOW) is None
