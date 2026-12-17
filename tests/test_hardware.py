"""Tests for sysfs/procfs hardware readers (Step 3): GPU, CPU times/percent/temp, meminfo, names."""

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
    read_cpu_name,
    read_cpu_temp,
    read_cpu_times,
    read_gpu,
    read_gpu_name,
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


# --- read_cpu_temp: hwmon name-matched CPU temperature sensor ---


def test_read_cpu_temp_happy_path_k10temp(fake_cpu_hwmon_tree: Path) -> None:
    temp = read_cpu_temp(fake_cpu_hwmon_tree)
    assert temp == 52.3
    assert isinstance(temp, float)


def test_read_cpu_temp_ignores_unrelated_hwmon_drivers(tmp_path: Path) -> None:
    # The nvme decoy sorts FIRST so an implementation that picks the first
    # directory regardless of ``name`` would return 40.0 and fail this test;
    # only name-matched selection reaches the k10temp sensor at 52.3 °C.
    nvme = tmp_path / "hwmon0"
    nvme.mkdir()
    (nvme / "name").write_text("nvme\n")
    (nvme / "temp1_input").write_text("40000\n")
    k10temp = tmp_path / "hwmon1"
    k10temp.mkdir()
    (k10temp / "name").write_text("k10temp\n")
    (k10temp / "temp1_input").write_text("52300\n")
    assert read_cpu_temp(tmp_path) == 52.3


def test_read_cpu_temp_falls_back_to_coretemp(tmp_path: Path) -> None:
    hwmon = tmp_path / "hwmon0"
    hwmon.mkdir()
    (hwmon / "name").write_text("coretemp\n")
    (hwmon / "temp1_input").write_text("47500\n")
    assert read_cpu_temp(tmp_path) == 47.5


def test_read_cpu_temp_prefers_k10temp_over_coretemp(tmp_path: Path) -> None:
    # hwmon0 is coretemp and hwmon1 is k10temp: directory order would pick
    # hwmon0 first, but driver preference order must win.
    coretemp = tmp_path / "hwmon0"
    coretemp.mkdir()
    (coretemp / "name").write_text("coretemp\n")
    (coretemp / "temp1_input").write_text("61000\n")
    k10temp = tmp_path / "hwmon1"
    k10temp.mkdir()
    (k10temp / "name").write_text("k10temp\n")
    (k10temp / "temp1_input").write_text("52300\n")
    assert read_cpu_temp(tmp_path) == 52.3


def test_read_cpu_temp_missing_root_dir_returns_none(tmp_path: Path) -> None:
    assert read_cpu_temp(tmp_path / "no-such-hwmon") is None


def test_read_cpu_temp_dir_without_name_file_is_skipped(tmp_path: Path) -> None:
    hwmon = tmp_path / "hwmon0"
    hwmon.mkdir()
    (hwmon / "temp1_input").write_text("52300\n")
    assert read_cpu_temp(tmp_path) is None


def test_read_cpu_temp_missing_temp1_input_returns_none(tmp_path: Path) -> None:
    hwmon = tmp_path / "hwmon0"
    hwmon.mkdir()
    (hwmon / "name").write_text("k10temp\n")
    assert read_cpu_temp(tmp_path) is None


def test_read_cpu_temp_malformed_temp1_input_returns_none(tmp_path: Path) -> None:
    hwmon = tmp_path / "hwmon0"
    hwmon.mkdir()
    (hwmon / "name").write_text("k10temp\n")
    (hwmon / "temp1_input").write_text("warm\n")
    assert read_cpu_temp(tmp_path) is None


def test_read_cpu_temp_no_fall_through_on_unusable_match(tmp_path: Path) -> None:
    # The first name match wins: a k10temp dir with malformed temp1_input
    # yields None even though a healthy coretemp dir exists.
    k10temp = tmp_path / "hwmon0"
    k10temp.mkdir()
    (k10temp / "name").write_text("k10temp\n")
    (k10temp / "temp1_input").write_text("warm\n")
    coretemp = tmp_path / "hwmon1"
    coretemp.mkdir()
    (coretemp / "name").write_text("coretemp\n")
    (coretemp / "temp1_input").write_text("47500\n")
    assert read_cpu_temp(tmp_path) is None


# --- read_cpu_name: /proc/cpuinfo model name ---


def test_read_cpu_name_happy_path(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(
        "processor\t: 0\n"
        "vendor_id\t: AuthenticAMD\n"
        "cpu family\t: 25\n"
        "model name\t: AMD Ryzen 5 5600X 6-Core Processor\n"
        "cache size\t: 32768 KB\n"
    )
    assert read_cpu_name(cpuinfo) == "AMD Ryzen 5 5600X 6-Core Processor"


def test_read_cpu_name_missing_file_returns_none(tmp_path: Path) -> None:
    assert read_cpu_name(tmp_path / "no-such-cpuinfo") is None


def test_read_cpu_name_without_model_name_line_returns_none(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("processor\t: 0\nvendor_id\t: AuthenticAMD\n")
    assert read_cpu_name(cpuinfo) is None


def test_read_cpu_name_empty_value_returns_none(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("model name\t: \nvendor_id\t: AuthenticAMD\n")
    assert read_cpu_name(cpuinfo) is None


def test_read_cpu_name_trims_whitespace(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("model name\t:   AMD Ryzen 5 5600X 6-Core Processor  \n")
    assert read_cpu_name(cpuinfo) == "AMD Ryzen 5 5600X 6-Core Processor"


def test_read_cpu_name_matches_key_case_insensitively(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("Model Name\t: AMD Ryzen 5 5600X 6-Core Processor\n")
    assert read_cpu_name(cpuinfo) == "AMD Ryzen 5 5600X 6-Core Processor"


# --- read_gpu_name: sysfs uevent PCI ID + pci.ids database scan ---


def test_read_gpu_name_happy_path(fake_gpu_tree: Path, fake_pci_ids: Path) -> None:
    # uevent carries PCI_ID=1002:747E (uppercase E); the database device line
    # is lowercase — the hex comparison is case-insensitive.
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"


@pytest.mark.parametrize("pci_id", ["1002:747E", "1002:747e"])
def test_read_gpu_name_pci_id_hex_case_normalized(
    fake_gpu_tree: Path, fake_pci_ids: Path, pci_id: str
) -> None:
    (fake_gpu_tree / "uevent").write_text(f"DRIVER=amdgpu\nPCI_ID={pci_id}\n")
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"


def test_read_gpu_name_decoy_vendor_same_did_not_returned(
    fake_gpu_tree: Path, fake_pci_ids: Path
) -> None:
    # The decoy 8086 block lists a device with did 747e BEFORE the target
    # vendor block: a parser that ignores vendor lines would return the decoy.
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"


def test_read_gpu_name_missing_database_returns_none(fake_gpu_tree: Path, tmp_path: Path) -> None:
    assert read_gpu_name(fake_gpu_tree, tmp_path / "no-such-pci.ids") is None


def test_read_gpu_name_device_absent_from_database_returns_none(
    fake_gpu_tree: Path, fake_pci_ids: Path
) -> None:
    (fake_gpu_tree / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:ffff\n")
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) is None


def test_read_gpu_name_missing_uevent_returns_none(fake_gpu_tree: Path, fake_pci_ids: Path) -> None:
    (fake_gpu_tree / "uevent").unlink()
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) is None


@pytest.mark.parametrize(
    "uevent",
    [
        "DRIVER=amdgpu\n",  # no PCI_ID line
        "total garbage\nnot a uevent\n",  # garbage
        "PCI_ID=1002\n",  # missing device group
        "PCI_ID=:747e\n",  # empty vendor group
        "PCI_ID=1002:\n",  # empty device group
        "PCI_ID=zzzz:747e\n",  # non-hex vendor
        "PCI_ID=1002:zzzz\n",  # non-hex device
        "PCI_ID=1002:747e:extra\n",  # too many groups
    ],
)
def test_read_gpu_name_malformed_uevent_returns_none(
    fake_gpu_tree: Path, fake_pci_ids: Path, uevent: str
) -> None:
    (fake_gpu_tree / "uevent").write_text(uevent)
    assert read_gpu_name(fake_gpu_tree, fake_pci_ids) is None


def test_read_gpu_name_subdevice_lines_never_shadow_device_lines(
    fake_gpu_tree: Path, tmp_path: Path
) -> None:
    # A two-tab subvendor/subdevice line whose first group equals the target
    # did, placed BEFORE the real device line: a parser that lstrips leading
    # tabs would return the fake subdevice name instead.
    db = tmp_path / "pci.ids"
    db.write_text(
        "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
        "\t\t747e  Fake subdevice that must not be returned\n"
        "\t747e  Navi 32 [Radeon RX 7700 XT / 7800 XT]\n"
    )
    assert read_gpu_name(fake_gpu_tree, db) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"


def test_read_gpu_name_ignores_comment_lines_inside_block(
    fake_gpu_tree: Path, tmp_path: Path
) -> None:
    db = tmp_path / "pci.ids"
    db.write_text(
        "# leading comment\n"
        "; another comment\n"
        "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
        "#\tcomment inside the vendor block\n"
        "\t747e  Navi 32 [Radeon RX 7700 XT / 7800 XT]\n"
    )
    assert read_gpu_name(fake_gpu_tree, db) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"


def test_read_gpu_name_tolerates_c_prefixed_vendor_line(
    fake_gpu_tree: Path, tmp_path: Path
) -> None:
    # pci.ids format variants may prefix vendor lines with "C "; the block must
    # still be entered for the target vendor.
    db = tmp_path / "pci.ids"
    db.write_text(
        "C 1002\tAdvanced Micro Devices, Inc. [AMD/ATI]\n"
        "\t747e  Navi 32 [Radeon RX 7700 XT / 7800 XT]\n"
    )
    assert read_gpu_name(fake_gpu_tree, db) == "Navi 32 [Radeon RX 7700 XT / 7800 XT]"
