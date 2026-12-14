"""Shared pytest fixtures: fake sysfs, procfs, and Prometheus data (never live sources)."""

from dataclasses import dataclass
from pathlib import Path

import pytest

_FAKE_PROC_STAT_FIRST = """\
cpu  4000 100 1000 70000 500 50 25 25 0 0
cpu0 2000  50  500 35000 250 25 12 12  0  0
intr 2647890 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
ctxt 9876543
btime 1750000000
processes 54321
procs_running 2
procs_blocked 0
"""

_FAKE_PROC_STAT_SECOND = """\
cpu  4050 100 1050 70700 500 50 25 25 0 0
cpu0 2025  50  500 35350 250 25 12 12  0  0
intr 2647890 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
ctxt 9876600
btime 1750000000
processes 54322
procs_running 1
procs_blocked 0
"""


@dataclass(frozen=True)
class ProcStatSnapshots:
    """Two /proc/stat file contents with a known aggregate-CPU delta of 12.5 percent."""

    first: str
    second: str
    expected_cpu_percent: float


@pytest.fixture
def fake_gpu_tree(tmp_path: Path) -> Path:
    """Fake amdgpu sysfs device directory with realistic node values."""
    (tmp_path / "gpu_busy_percent").write_text("85\n")
    (tmp_path / "mem_info_vram_used").write_text("4563402752\n")
    (tmp_path / "mem_info_vram_total").write_text("12884901888\n")
    hwmon = tmp_path / "hwmon" / "hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "temp1_input").write_text("58500\n")
    (hwmon / "fan1_input").write_text("1850\n")
    return tmp_path


@pytest.fixture
def fake_proc_stat() -> ProcStatSnapshots:
    """Two /proc/stat snapshots whose aggregate CPU delta is exactly 12.5 percent.

    Per-interval deltas on the aggregate cpu line: user 50, system 50, idle 700,
    every other field 0 (100 busy jiffies out of 800 total).
    """
    return ProcStatSnapshots(
        first=_FAKE_PROC_STAT_FIRST,
        second=_FAKE_PROC_STAT_SECOND,
        expected_cpu_percent=12.5,
    )


@pytest.fixture
def fake_meminfo() -> str:
    """Valid /proc/meminfo content (kB units) covering every field the daemon reads."""
    return """\
MemTotal:       32749876 kB
MemFree:         8234567 kB
MemAvailable:   24589120 kB
Buffers:          512345 kB
Cached:         12345678 kB
SwapCached:            0 kB
Active:          9876543 kB
Inactive:        5554321 kB
Dirty:               123 kB
SwapTotal:       8388604 kB
SwapFree:        7001234 kB
"""


@pytest.fixture
def fake_prometheus_text() -> str:
    """Realistic llama-server-style Prometheus body: comments, labeled and bare samples."""
    return """\
# HELP process_cpu_seconds_total Total user and system CPU time spent in seconds.
# TYPE process_cpu_seconds_total counter
process_cpu_seconds_total 12.34
# HELP llama:prompt_n Number of prompt tokens processed
# TYPE llama:prompt_n counter
llama:prompt_n{slot="0"} 512
# HELP llama:predicted_n Number of tokens predicted
# TYPE llama:predicted_n counter
llama:predicted_n{slot="0"} 2048
# HELP llama:prompt_seconds Total seconds spent on prompt processing
# TYPE llama:prompt_seconds counter
llama:prompt_seconds{slot="0"} 1.25
# HELP llama:predicted_seconds Total seconds spent on token generation
# TYPE llama:predicted_seconds counter
llama:predicted_seconds{slot="0"} 21.5
# HELP llama:prompt_per_second Prompt processing throughput in tokens per second
# TYPE llama:prompt_per_second gauge
llama:prompt_per_second 409.6
# HELP llama:predicted_per_second Generation throughput in tokens per second
# TYPE llama:predicted_per_second gauge
llama:predicted_per_second{slot="0"} 95.26
"""
