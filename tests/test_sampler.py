"""Tests for sampler.py: orchestration, activity gate, Sample schema (fixture-driven)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcStatSnapshots

from qwenmon.config import Config
from qwenmon.metrics import LlmDelta, MetricsClient
from qwenmon.sampler import Sample, Sampler

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
NOW_ISO = "2026-12-13T12:00:00+00:00"
URL = "http://localhost:8080/metrics"

EXPECTED_KEYS = {
    "timestamp",
    "gpu_util_percent",
    "vram_used_bytes",
    "vram_total_bytes",
    "gpu_temp_celsius",
    "fan_rpm",
    "fan_percent",
    "cpu_percent",
    "mem_total_bytes",
    "mem_available_bytes",
    "swap_free_bytes",
    "tokens_per_second",
    "prompt_tokens_per_second",
    "prompt_tokens_delta",
    "predicted_tokens_delta",
    "requests_processing",
}

_BUSY_DELTA = LlmDelta(
    tokens_per_second=95.26,
    prompt_tokens_per_second=409.6,
    prompt_tokens_delta=128,
    predicted_tokens_delta=1024,
)
_ZERO_DELTA = LlmDelta(
    tokens_per_second=0.0,
    prompt_tokens_per_second=0.0,
    prompt_tokens_delta=0,
    predicted_tokens_delta=0,
)
_ALL_NONE_DELTA = LlmDelta(None, None, None, None)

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
        metrics_url=URL,
        interval=1.0,
        output=Path("qwenmon.jsonl"),
        gpu_path=gpu_path,
    )


class StubClient(MetricsClient):
    """MetricsClient stand-in returning queued deltas; records the requested URLs."""

    def __init__(self, deltas: list[LlmDelta | None]) -> None:
        super().__init__()
        self._deltas = list(deltas)
        self.urls: list[str] = []

    def read_delta(self, url: str) -> LlmDelta | None:
        self.urls.append(url)
        return self._deltas.pop(0)


def _sample(**overrides: Any) -> Sample:
    """A fully populated Sample, with per-test field overrides."""
    fields: dict[str, Any] = {
        "timestamp": NOW,
        "gpu_util_percent": 85.0,
        "vram_used_bytes": 4563402752,
        "vram_total_bytes": 12884901888,
        "gpu_temp_celsius": 58.5,
        "fan_rpm": 1850,
        "fan_percent": 37.0,
        "cpu_percent": 12.5,
        "mem_total_bytes": 32749876 * 1024,
        "mem_available_bytes": 24589120 * 1024,
        "swap_free_bytes": 7001234 * 1024,
        "tokens_per_second": 95.26,
        "prompt_tokens_per_second": 409.6,
        "prompt_tokens_delta": 128,
        "predicted_tokens_delta": 1024,
        "requests_processing": 2,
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
    assert len(record) == 16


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


# --- Happy path and CPU delta state ---


def test_collect_happy_path_populates_every_field(
    fake_gpu_tree: Path,
    fake_proc_stat: ProcStatSnapshots,
    fake_meminfo: str,
    tmp_path: Path,
) -> None:
    stat = tmp_path / "stat"
    stat.write_text(fake_proc_stat.first)
    mem = tmp_path / "meminfo"
    mem.write_text(fake_meminfo)
    client = StubClient([_BUSY_DELTA, _BUSY_DELTA])
    sampler = Sampler(_config(fake_gpu_tree), client, stat, mem)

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
        fan_rpm=1850,
        fan_percent=37.0,
        cpu_percent=fake_proc_stat.expected_cpu_percent,
        mem_total_bytes=32749876 * 1024,
        mem_available_bytes=24589120 * 1024,
        swap_free_bytes=7001234 * 1024,
        tokens_per_second=95.26,
        prompt_tokens_per_second=409.6,
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
        requests_processing=None,  # _BUSY_DELTA carries no requests gauge
    )
    record = second.to_dict()
    assert set(record) == EXPECTED_KEYS
    assert record["timestamp"] == NOW_ISO
    assert json.loads(json.dumps(record)) == record
    assert client.urls == [URL, URL]  # configured metrics URL forwarded each tick


def test_collect_cpu_delta_is_none_on_first_tick_then_percent(
    fake_gpu_tree: Path,
    fake_proc_stat: ProcStatSnapshots,
    tmp_path: Path,
) -> None:
    stat = tmp_path / "stat"
    stat.write_text(fake_proc_stat.first)
    mem = tmp_path / "meminfo"
    mem.write_text(VALID_MEMINFO)
    sampler = Sampler(_config(fake_gpu_tree), StubClient([_ZERO_DELTA, _ZERO_DELTA]), stat, mem)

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
    sampler = Sampler(_config(fake_gpu_tree), StubClient([_ZERO_DELTA]), stat, mem)
    assert sampler.collect(NOW) is None


def test_gate_busy_gpu_with_unavailable_metrics_returns_sample(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    sampler = Sampler(_config(fake_gpu_tree), StubClient([None]), stat, mem)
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
    delta = LlmDelta(None, None, 0, 1024)  # generation activity, no prompt activity
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.gpu_util_percent == 0.0
    assert sample.predicted_tokens_delta == 1024


def test_gate_negative_delta_counts_as_activity(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    delta = LlmDelta(None, None, -5, 0)  # counter reset: nonzero, so still activity
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.prompt_tokens_delta == -5


def test_gate_missing_gpu_read_with_delta_returns_sample(
    tmp_path: Path, proc_files: tuple[Path, Path]
) -> None:
    missing_gpu = tmp_path / "missing-gpu"  # read_gpu degrades to all-None GpuStats
    stat, mem = proc_files
    sampler = Sampler(_config(missing_gpu), StubClient([_BUSY_DELTA]), stat, mem)
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.gpu_util_percent is None
    assert sample.vram_used_bytes is None
    assert sample.tokens_per_second == 95.26


def test_gate_all_idle_returns_none(fake_gpu_tree: Path, proc_files: tuple[Path, Path]) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(_config(fake_gpu_tree), StubClient([_ALL_NONE_DELTA]), stat, mem)
    assert sampler.collect(NOW) is None

    sampler_none = Sampler(_config(fake_gpu_tree), StubClient([None]), stat, mem)
    assert sampler_none.collect(NOW) is None


def test_gate_ignores_requests_processing_busy_signal(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    # ADR 0002 lock-in: an in-flight request must NOT open the gate by itself.
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    delta = LlmDelta(
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        requests_processing=1,
    )
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta, delta]), stat, mem)

    ungated = sampler.collect_sample(NOW)
    assert ungated.requests_processing == 1  # propagated for display

    assert sampler.collect(NOW) is None  # gate unchanged: no GPU/delta activity


# --- collect_sample / collect split ---


@pytest.mark.parametrize(
    "delta",
    [
        _ZERO_DELTA,
        _ALL_NONE_DELTA,
        None,  # metrics endpoint unavailable: all four LLM fields are None
    ],
)
def test_collect_sample_returns_sample_on_idle_tick(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], delta: LlmDelta | None
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta, delta]), stat, mem)

    sample = sampler.collect_sample(NOW)
    assert sample is not None  # collect_sample never applies the gate
    assert isinstance(sample, Sample)
    assert sample.gpu_util_percent == 0.0
    assert sample.tokens_per_second is None or sample.tokens_per_second == 0.0
    assert sample.predicted_tokens_delta in (None, 0)

    assert sampler.collect(NOW) is None  # the gate still suppresses the idle tick


def test_collect_sample_and_collect_agree_on_busy_tick(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files

    def _fresh_sampler() -> Sampler:
        return Sampler(_config(fake_gpu_tree), StubClient([_BUSY_DELTA]), stat, mem)

    sample = _fresh_sampler().collect_sample(NOW)
    gated = _fresh_sampler().collect(NOW)

    assert gated is not None
    assert gated == sample  # same underlying data, gate lets busy ticks through
    assert sample.gpu_util_percent == 85.0
    assert sample.tokens_per_second == 95.26
    assert sample.predicted_tokens_delta == 1024


def test_collect_sample_propagates_requests_processing(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    delta = LlmDelta(
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        requests_processing=2,
    )
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)

    sample = sampler.collect_sample(NOW)
    assert sample.requests_processing == 2
    record = sample.to_dict()
    assert record["requests_processing"] == 2
    assert json.loads(json.dumps(record, allow_nan=False)) == record


def test_collect_sample_requests_processing_zero_stays_zero(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    delta = LlmDelta(
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
        requests_processing=0,  # idle server: distinct from None (gauge absent)
    )
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)

    sample = sampler.collect_sample(NOW)
    assert sample.requests_processing == 0
    assert sample.to_dict()["requests_processing"] == 0


def test_collect_sample_requests_processing_none_when_delta_unavailable(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    _set_gpu_util(fake_gpu_tree, "0")
    stat, mem = proc_files
    sampler = Sampler(_config(fake_gpu_tree), StubClient([None]), stat, mem)

    sample = sampler.collect_sample(NOW)
    assert sample.requests_processing is None
    assert sample.to_dict()["requests_processing"] is None


def test_collect_sample_source_failure_returns_none_fields_without_raising(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    missing_gpu = tmp_path / "missing-gpu"  # read_gpu degrades to all-None GpuStats
    stat = tmp_path / "stat"
    stat.write_text("no aggregate cpu line\n")  # read_cpu_times raises OSError
    sampler = Sampler(
        _config(missing_gpu),
        StubClient([None]),  # metrics endpoint unavailable
        stat,
        tmp_path / "missing-meminfo",
    )

    sample = sampler.collect_sample(NOW)  # must not raise on any source failure
    assert sample is not None
    assert sample.timestamp == NOW
    assert sample.gpu_util_percent is None
    assert sample.vram_used_bytes is None
    assert sample.vram_total_bytes is None
    assert sample.gpu_temp_celsius is None
    assert sample.fan_rpm is None
    assert sample.fan_percent is None
    assert sample.cpu_percent is None
    assert sample.mem_total_bytes is None
    assert sample.mem_available_bytes is None
    assert sample.swap_free_bytes is None
    assert sample.tokens_per_second is None
    assert sample.prompt_tokens_per_second is None
    assert sample.prompt_tokens_delta is None
    assert sample.predicted_tokens_delta is None
    assert sample.requests_processing is None
    record = sample.to_dict()
    assert set(record) == EXPECTED_KEYS
    assert json.loads(json.dumps(record)) == record


# --- Source failure tolerance ---


def test_collect_survives_missing_proc_stat(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path], tmp_path: Path
) -> None:
    _, mem = proc_files
    sampler = Sampler(
        _config(fake_gpu_tree), StubClient([_ZERO_DELTA]), tmp_path / "missing-stat", mem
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
    sampler = Sampler(_config(fake_gpu_tree), StubClient([_ZERO_DELTA]), stat, mem)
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
    sampler = Sampler(_config(fake_gpu_tree), StubClient([_ZERO_DELTA] * 3), stat, mem)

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
        _config(fake_gpu_tree), StubClient([_ZERO_DELTA]), stat, tmp_path / "missing-meminfo"
    )
    sample = sampler.collect(NOW)
    assert sample is not None
    assert sample.mem_total_bytes is None
    assert sample.mem_available_bytes is None
    assert sample.swap_free_bytes is None
    assert sample.cpu_percent is None  # unrelated source unaffected


# --- Non-finite sanitization (Step 4 audit carry-forward) ---


def test_collect_sanitizes_non_finite_llm_rates(
    fake_gpu_tree: Path, proc_files: tuple[Path, Path]
) -> None:
    stat, mem = proc_files
    delta = LlmDelta(
        tokens_per_second=float("nan"),
        prompt_tokens_per_second=float("inf"),
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
    )
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)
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
    delta = LlmDelta(float("nan"), float("inf"), 0, 0)  # sanitizes to all-None
    sampler = Sampler(_config(fake_gpu_tree), StubClient([delta]), stat, mem)
    assert sampler.collect(NOW) is None
