"""Sysfs and procfs readers for GPU, CPU, and memory stats (all paths injectable)."""

import re
from dataclasses import dataclass
from pathlib import Path

# Per-card calibration constant: maximum fan speed in RPM for this card's cooling
# solution (amdgpu exposes fan1_input RPM but not fan percent, so percent is
# derived against this value whenever the hwmon tree has no fan1_max node).
FAN_MAX_RPM = 5000


@dataclass(frozen=True)
class GpuStats:
    """Instantaneous GPU stats; unreadable or missing nodes are None."""

    util_percent: float | None
    vram_used_bytes: int | None
    vram_total_bytes: int | None
    temp_celsius: float | None
    power_watts: float | None
    fan_rpm: int | None
    fan_percent: float | None


@dataclass(frozen=True)
class CpuTimes:
    """Aggregate CPU time counters (jiffies) from one /proc/stat read."""

    user: int
    nice: int
    system: int
    idle: int
    iowait: int
    irq: int
    softirq: int
    stolen: int


@dataclass(frozen=True)
class MemInfo:
    """Memory and swap sizes in bytes from /proc/meminfo."""

    mem_total_bytes: int
    mem_available_bytes: int
    swap_total_bytes: int
    swap_free_bytes: int


def _read_int_node(path: Path) -> int | None:
    """Return the integer content of a sysfs/procfs node, or None if unreadable/malformed."""
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def read_gpu(gpu_path: Path) -> GpuStats:
    """Read GPU stats from an amdgpu sysfs tree; unreadable nodes become None.

    Never raises: every missing, unreadable, or malformed node degrades to a None
    field. The hwmon subdirectory is discovered via ``hwmon/hwmon*``; temperature
    comes from ``temp1_input`` (milli-°C → °C), power from ``power1_average``
    (micro-watts → W, rounded to one decimal), and fan speed from ``fan1_input``
    (RPM). ``fan_percent`` is derived as ``rpm / max_rpm * 100`` clamped to
    [0, 100], using ``fan1_max`` when present and valid, otherwise the
    ``FAN_MAX_RPM`` calibration constant; it is None when no RPM is available.
    """
    util = _read_int_node(gpu_path / "gpu_busy_percent")
    vram_used = _read_int_node(gpu_path / "mem_info_vram_used")
    vram_total = _read_int_node(gpu_path / "mem_info_vram_total")

    hwmon_candidates = sorted(p for p in gpu_path.glob("hwmon/hwmon*") if p.is_dir())
    hwmon = hwmon_candidates[0] if hwmon_candidates else None
    temp_milli_c = _read_int_node(hwmon / "temp1_input") if hwmon else None
    power_uw = _read_int_node(hwmon / "power1_average") if hwmon else None
    fan_rpm = _read_int_node(hwmon / "fan1_input") if hwmon else None
    fan_max = _read_int_node(hwmon / "fan1_max") if hwmon else None

    temp_celsius = temp_milli_c / 1000.0 if temp_milli_c is not None else None
    power_watts = round(power_uw / 1_000_000, 1) if power_uw is not None else None

    fan_percent: float | None = None
    if fan_rpm is not None:
        max_rpm = fan_max if fan_max is not None and fan_max > 0 else FAN_MAX_RPM
        clamped = min(100.0, max(0.0, fan_rpm / max_rpm * 100.0))
        fan_percent = round(clamped, 1)

    return GpuStats(
        util_percent=float(util) if util is not None else None,
        vram_used_bytes=vram_used,
        vram_total_bytes=vram_total,
        temp_celsius=temp_celsius,
        power_watts=power_watts,
        fan_rpm=fan_rpm,
        fan_percent=fan_percent,
    )


def read_cpu_times(proc_stat_path: Path = Path("/proc/stat")) -> CpuTimes:
    """Read aggregate CPU time counters from a /proc/stat file.

    Parses the first line starting with ``"cpu "`` (the aggregate across all
    cores; per-core ``cpuN`` lines are skipped). Fields are user, nice, system,
    idle, iowait, irq, softirq, stolen; extra fields (guest, guest_nice) are
    ignored and missing trailing fields default to 0.

    Raises:
        OSError: if the file cannot be read or contains no aggregate ``cpu`` line.
        ValueError: if a counter field is not an integer.

    Callers (the sampler) own failure handling: catch these and record a null
    CPU percent instead of letting them terminate the monitoring loop.
    """
    cpu_line = next(
        (line for line in proc_stat_path.read_text().splitlines() if line.startswith("cpu ")),
        None,
    )
    if cpu_line is None:
        raise OSError(f"no aggregate 'cpu' line in {proc_stat_path}")
    values = [int(field) for field in cpu_line.split()[1:]]
    padded = (values + [0] * 8)[:8]
    return CpuTimes(*padded)


def _total_jiffies(times: CpuTimes) -> int:
    """Sum every counter field of one sample: the aggregate CPU total."""
    return (
        times.user
        + times.nice
        + times.system
        + times.idle
        + times.iowait
        + times.irq
        + times.softirq
        + times.stolen
    )


def cpu_percent(prev: CpuTimes, curr: CpuTimes) -> float | None:
    """Compute CPU utilization percent from two samples; None when the delta is invalid.

    Busy time is total minus idle and iowait. Returns None when the total jiffy
    delta is <= 0 (identical samples or counter reset), so callers record null
    rather than a misleading number.
    """
    prev_total = _total_jiffies(prev)
    curr_total = _total_jiffies(curr)
    total_delta = curr_total - prev_total
    if total_delta <= 0:
        return None
    busy_delta = (curr_total - curr.idle - curr.iowait) - (prev_total - prev.idle - prev.iowait)
    return round(busy_delta / total_delta * 100, 1)


def read_cpu_temp(hwmon_root: Path = Path("/sys/class/hwmon")) -> float | None:
    """Read the CPU package temperature from the kernel hwmon tree.

    Walks the sorted ``hwmon*`` candidate directories under ``hwmon_root`` and
    picks the first one whose ``name`` file matches a known driver in
    preference order: ``k10temp`` (AMD Ryzen) first, then ``coretemp`` (Intel).
    The temperature comes from the matched directory's ``temp1_input``
    (milli-°C → °C), the same conversion as GPU temperature.

    Never raises (mirrors ``read_gpu``): a missing root directory, a missing or
    unreadable ``name``/``temp1_input``, or malformed content all degrade to a
    None result. The first name match wins — if the matched directory's
    ``temp1_input`` is unusable the result is None rather than falling through
    to another driver; a driver with no matching directory is simply skipped.
    """
    for driver in ("k10temp", "coretemp"):
        for candidate in sorted(hwmon_root.glob("hwmon*")):
            if not candidate.is_dir():
                continue
            try:
                name = (candidate / "name").read_text().strip()
            except (OSError, ValueError):
                continue
            if name == driver:
                temp_milli_c = _read_int_node(candidate / "temp1_input")
                return temp_milli_c / 1000.0 if temp_milli_c is not None else None
    return None


def read_meminfo(proc_meminfo_path: Path = Path("/proc/meminfo")) -> MemInfo:
    """Read memory and swap sizes from a /proc/meminfo file (kB converted to bytes).

    Recognized keys: MemTotal, MemAvailable, SwapTotal, SwapFree; values are in
    kB and multiplied by 1024. Missing or malformed keys default to 0.

    Raises:
        OSError: if the file cannot be read. Callers (the sampler) own failure
            handling: catch it and record degraded fields instead of letting it
            terminate the monitoring loop.
    """
    kib_values: dict[str, int] = {}
    for line in proc_meminfo_path.read_text().splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            kib_values[key.strip()] = int(parts[0])
        except ValueError:
            continue
    return MemInfo(
        mem_total_bytes=kib_values.get("MemTotal", 0) * 1024,
        mem_available_bytes=kib_values.get("MemAvailable", 0) * 1024,
        swap_total_bytes=kib_values.get("SwapTotal", 0) * 1024,
        swap_free_bytes=kib_values.get("SwapFree", 0) * 1024,
    )


# pci.ids database locations (Debian/Ubuntu first, Fedora/Arch fallback); the
# first existing path wins when no explicit path is given.
_PCI_IDS_CANDIDATES: tuple[Path, ...] = (
    Path("/usr/share/misc/pci.ids"),
    Path("/usr/share/hwdata/pci.ids"),
)

# Vendor header at column 0; the optional "C " prefix is tolerated for pci.ids
# format variants (class-section lines like "C 00  Class ..." have only two hex
# digits and cannot match the four-digit group).
_PCI_VENDOR_LINE_RE = re.compile(r"^(?:C )?([0-9a-fA-F]{4})[ \t]")
# Device entry: exactly one leading tab (two-tab subvendor/subdevice lines are
# never device lines and must not shadow them).
_PCI_DEVICE_LINE_RE = re.compile(r"^\t([0-9a-fA-F]{4})[ \t]+(.*)$")


def read_cpu_name(proc_cpuinfo_path: Path = Path("/proc/cpuinfo")) -> str | None:
    """Read the CPU model name from a /proc/cpuinfo file.

    Returns the value of the first ``model name`` line (the key match is
    case-insensitive, the value is stripped). Never raises (mirrors ``read_gpu``):
    a missing or unreadable file, or an empty value, degrades to None.
    """
    try:
        text = proc_cpuinfo_path.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == "model name":
            return value.strip() or None
    return None


def _uevent_pci_id(gpu_path: Path) -> tuple[str, str] | None:
    """Return the lowercased ``(vendor, device)`` hex pair from a sysfs ``uevent`` node.

    Never raises: a missing/unreadable node or a malformed first ``PCI_ID=`` line
    (non-hex group, wrong number of groups, empty group) degrades to None.
    """
    try:
        text = (gpu_path / "uevent").read_text()
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        if not line.startswith("PCI_ID="):
            continue
        vendor, sep, device = line[len("PCI_ID=") :].partition(":")
        if not sep:
            return None
        try:
            int(vendor, 16)
            int(device, 16)
        except ValueError:
            return None
        return vendor.lower(), device.lower()
    return None


def _pci_ids_device_name(pci_ids_path: Path, vendor_id: str, device_id: str) -> str | None:
    """Scan a pci.ids database for the device name under ``vendor_id``.

    Both ids are lowercase hex strings. Only device lines inside the target
    vendor's block count (vendor-scoped), and only the first match with a
    non-empty name is returned. Never raises: a missing/unreadable database or
    an absent device degrades to None.
    """
    try:
        text = pci_ids_path.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    in_block = False
    for line in text.splitlines():
        if not line.strip() or line[0] in "#;":
            continue
        if line.startswith("\t\t"):
            continue  # subvendor/subdevice entries never shadow device lines
        if line.startswith("\t"):
            if not in_block:
                continue
            match = _PCI_DEVICE_LINE_RE.match(line)
            if match is None:
                continue
            name = match.group(2).strip()
            if match.group(1).lower() == device_id and name:
                return name
            continue
        match = _PCI_VENDOR_LINE_RE.match(line)
        in_block = match is not None and match.group(1).lower() == vendor_id
    return None


def read_gpu_name(gpu_path: Path, pci_ids_path: Path | None = None) -> str | None:
    """Resolve the GPU marketing name from sysfs plus the system pci.ids database.

    Step 1 reads the ``uevent`` node under ``gpu_path`` for the ``PCI_ID=<vid>:<did>``
    hex pair. Step 2 scans the pci.ids database — the explicit ``pci_ids_path`` when
    given, otherwise the first existing candidate in ``_PCI_IDS_CANDIDATES`` — for
    the device entry under that vendor and returns its name.

    Never raises (mirrors ``read_gpu``): a missing/malformed uevent, a missing or
    unreadable database, or a device absent from the database all degrade to None.
    """
    pci_id = _uevent_pci_id(gpu_path)
    if pci_id is None:
        return None
    vendor_id, device_id = pci_id
    database = pci_ids_path
    if database is None:
        database = next((path for path in _PCI_IDS_CANDIDATES if path.exists()), None)
    if database is None:
        return None
    return _pci_ids_device_name(database, vendor_id, device_id)
