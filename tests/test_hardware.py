"""Tests for sysfs/procfs hardware readers (Step 3): GPU, CPU times/percent, meminfo."""

import shutil
from pathlib import Path

import pytest
from conftest import ProcStatSnapshots

from qwenmon.hardware import (
    FAN_MAX_RPM,
    CpuTimes,
    GpuStats,
    MemInfo,
    cpu_percent,
    read_cpu_times,
    read_gpu,
    read_meminfo,
)


def test_read_gpu_happy_path(fake_gpu_tree: Path) -> None:
    stats = read_gpu(fake_gpu_tree)
    assert stats == GpuStats(
        util_percent=85.0,
        vram_used_bytes=4_563_402_752,
        vram_total_bytes=12_884_901_888,
        temp_celsius=58.5,
        power_watts=75.5,
        fan_rpm=1850,
        fan_percent=round(1850 / FAN_MAX_RPM * 100, 1),
    )
    assert isinstance(stats.util_percent, float)
    assert isinstance(stats.temp_celsius, float)
    assert isinstance(stats.power_watts, float)


def test_read_gpu_power_converts_micro_watts_rounded_to_one_decimal(fake_gpu_tree: Path) -> None:
    # power1_average is micro-watts: 12_345_678 µW → 12.3 W (round(x, 1)).
    (fake_gpu_tree / "hwmon" / "hwmon0" / "power1_average").write_text("12345678\n")
    stats = read_gpu(fake_gpu_tree)
    assert stats.power_watts == 12.3


def test_read_gpu_missing_nodes_yield_none_fields(fake_gpu_tree: Path) -> None:
    (fake_gpu_tree / "gpu_busy_percent").unlink()
    (fake_gpu_tree / "mem_info_vram_used").unlink()
    (fake_gpu_tree / "hwmon" / "hwmon0" / "fan1_input").unlink()
    (fake_gpu_tree / "hwmon" / "hwmon0" / "power1_average").unlink()
    stats = read_gpu(fake_gpu_tree)
    assert stats.util_percent is None
    assert stats.vram_used_bytes is None
    assert stats.fan_rpm is None
    assert stats.fan_percent is None  # no RPM available → no derived percent
    assert stats.power_watts is None
    # Untouched nodes still read fine.
    assert stats.vram_total_bytes == 12_884_901_888
    assert stats.temp_celsius == 58.5


def test_read_gpu_missing_hwmon_dir(fake_gpu_tree: Path) -> None:
    shutil.rmtree(fake_gpu_tree / "hwmon")
    stats = read_gpu(fake_gpu_tree)
    assert stats.temp_celsius is None
    assert stats.power_watts is None
    assert stats.fan_rpm is None
    assert stats.fan_percent is None
    assert stats.util_percent == 85.0


def test_read_gpu_missing_device_dir_never_raises(tmp_path: Path) -> None:
    stats = read_gpu(tmp_path / "no-such-card")
    assert stats == GpuStats(
        util_percent=None,
        vram_used_bytes=None,
        vram_total_bytes=None,
        temp_celsius=None,
        power_watts=None,
        fan_rpm=None,
        fan_percent=None,
    )


@pytest.mark.parametrize(
    ("node", "field"),
    [
        ("gpu_busy_percent", "util_percent"),
        ("mem_info_vram_used", "vram_used_bytes"),
        ("mem_info_vram_total", "vram_total_bytes"),
    ],
)
def test_read_gpu_malformed_node_yields_none(fake_gpu_tree: Path, node: str, field: str) -> None:
    (fake_gpu_tree / node).write_text("abc\n")
    stats = read_gpu(fake_gpu_tree)
    assert getattr(stats, field) is None


def test_read_gpu_malformed_hwmon_nodes(fake_gpu_tree: Path) -> None:
    hwmon = fake_gpu_tree / "hwmon" / "hwmon0"
    (hwmon / "temp1_input").write_text("warm\n")
    (hwmon / "power1_average").write_text("")
    (hwmon / "fan1_input").write_text("")
    stats = read_gpu(fake_gpu_tree)
    assert stats.temp_celsius is None
    assert stats.power_watts is None
    assert stats.fan_rpm is None
    assert stats.fan_percent is None
    assert stats.util_percent == 85.0


def test_read_gpu_fan_percent_uses_fan1_max_when_present(fake_gpu_tree: Path) -> None:
    (fake_gpu_tree / "hwmon" / "hwmon0" / "fan1_max").write_text("2000\n")
    stats = read_gpu(fake_gpu_tree)
    assert stats.fan_percent == 92.5  # 1850 / 2000 * 100


def test_read_gpu_fan_percent_clamped_to_100(fake_gpu_tree: Path) -> None:
    (fake_gpu_tree / "hwmon" / "hwmon0" / "fan1_max").write_text("1000\n")
    stats = read_gpu(fake_gpu_tree)
    assert stats.fan_percent == 100.0


def test_read_gpu_fan_percent_uses_constant_without_fan1_max(fake_gpu_tree: Path) -> None:
    # The fixture tree has no fan1_max node → FAN_MAX_RPM calibration constant applies.
    stats = read_gpu(fake_gpu_tree)
    assert stats.fan_percent == round(1850 / FAN_MAX_RPM * 100, 1)


@pytest.mark.parametrize("fan1_max", ["zero", "0"])
def test_read_gpu_invalid_fan1_max_falls_back_to_constant(
    fake_gpu_tree: Path, fan1_max: str
) -> None:
    (fake_gpu_tree / "hwmon" / "hwmon0" / "fan1_max").write_text(f"{fan1_max}\n")
    stats = read_gpu(fake_gpu_tree)
    assert stats.fan_percent == round(1850 / FAN_MAX_RPM * 100, 1)


def test_read_cpu_times_parses_aggregate_line(
    tmp_path: Path, fake_proc_stat: ProcStatSnapshots
) -> None:
    stat_file = tmp_path / "stat"
    stat_file.write_text(fake_proc_stat.first)
    assert read_cpu_times(stat_file) == CpuTimes(
        user=4000, nice=100, system=1000, idle=70000, iowait=500, irq=50, softirq=25, stolen=25
    )


def test_read_cpu_times_short_line_pads_missing_fields_with_zeros(tmp_path: Path) -> None:
    stat_file = tmp_path / "stat"
    stat_file.write_text("cpu  100 200 300\n")
    assert read_cpu_times(stat_file) == CpuTimes(
        user=100, nice=200, system=300, idle=0, iowait=0, irq=0, softirq=0, stolen=0
    )


def test_cpu_percent_fixture_snapshots(tmp_path: Path, fake_proc_stat: ProcStatSnapshots) -> None:
    first = tmp_path / "stat-first"
    first.write_text(fake_proc_stat.first)
    second = tmp_path / "stat-second"
    second.write_text(fake_proc_stat.second)
    percent = cpu_percent(read_cpu_times(first), read_cpu_times(second))
    assert percent == fake_proc_stat.expected_cpu_percent  # 12.5


def test_cpu_percent_identical_samples_returns_none() -> None:
    times = CpuTimes(user=100, nice=0, system=50, idle=800, iowait=10, irq=5, softirq=5, stolen=0)
    assert cpu_percent(times, times) is None


def test_read_cpu_times_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_cpu_times(tmp_path / "no-such-stat")


def test_read_cpu_times_without_cpu_line_raises_oserror(tmp_path: Path) -> None:
    stat_file = tmp_path / "stat"
    stat_file.write_text("intr 123 456\nctxt 789\n")
    with pytest.raises(OSError):
        read_cpu_times(stat_file)


def test_read_meminfo_converts_kib_to_bytes(tmp_path: Path, fake_meminfo: str) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(fake_meminfo)
    assert read_meminfo(meminfo) == MemInfo(
        mem_total_bytes=32749876 * 1024,
        mem_available_bytes=24589120 * 1024,
        swap_total_bytes=8388604 * 1024,
        swap_free_bytes=7001234 * 1024,
    )


def test_read_meminfo_missing_keys_default_to_zero(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       1024 kB\n")
    assert read_meminfo(meminfo) == MemInfo(
        mem_total_bytes=1024 * 1024,
        mem_available_bytes=0,
        swap_total_bytes=0,
        swap_free_bytes=0,
    )


def test_read_meminfo_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_meminfo(tmp_path / "no-such-meminfo")
