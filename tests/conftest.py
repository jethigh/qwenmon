"""Shared pytest fixtures: fake sysfs, procfs, and llama-server HTTP data."""

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


class FakeOpener:
    """Injected opener returning queued bodies (str/bytes) or raising queued errors.

    Shared by the llama-server client tests (``test_llm.py``); no test ever
    touches live HTTP. Every ``(url, timeout)`` call is recorded for assertions.
    """

    def __init__(self, bodies: list[str | bytes | Exception]) -> None:
        self._bodies = list(bodies)
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, *, timeout: float) -> io.BytesIO:
        self.calls.append((url, timeout))
        item = self._bodies.pop(0)
        if isinstance(item, Exception):
            raise item
        return io.BytesIO(item if isinstance(item, bytes) else item.encode("utf-8"))


@pytest.fixture
def fake_gpu_tree(tmp_path: Path) -> Path:
    """Fake amdgpu sysfs device directory with realistic node values.

    Also carries a ``uevent`` node (driver + PCI ID); ``read_gpu`` ignores it —
    only ``read_gpu_name`` parses it.
    """
    (tmp_path / "gpu_busy_percent").write_text("85\n")
    (tmp_path / "mem_info_vram_used").write_text("4563402752\n")
    (tmp_path / "mem_info_vram_total").write_text("12884901888\n")
    (tmp_path / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:747E\n")
    hwmon = tmp_path / "hwmon" / "hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "temp1_input").write_text("58500\n")
    (hwmon / "power1_average").write_text("75500000\n")  # µW → 75.5 W
    (hwmon / "fan1_input").write_text("1850\n")
    return tmp_path


@pytest.fixture
def fake_pci_ids(tmp_path: Path) -> Path:
    """Small synthetic pci.ids database with real tab indentation.

    Contains a comment, a decoy vendor (``8086``) listing a device whose did
    collides with the AMD target ``747e`` (proves vendor scoping), the target
    vendor ``1002`` with devices ``2345``/``747e``, a two-tab subdevice line
    under ``747e`` that must never shadow the device line, and a decoy device
    with a different did after it.
    """
    db = tmp_path / "pci.ids"
    db.write_text(
        "# Synthetic pci.ids for tests\n"
        ";\n"
        "8086  Intel Corporation\n"
        "\t747e  Decoy device with colliding did\n"
        "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
        "\t2345  Navi 31 [Radeon Pro W7800]\n"
        "\t747e  Navi 32 [Radeon RX 7700 XT / 7800 XT]\n"
        "\t\t1002  Navi 32 [sub]\n"
        "\t9999  Decoy device after the block\n"
    )
    return db


@pytest.fixture
def fake_cpu_hwmon_tree(tmp_path: Path) -> Path:
    """Fake ``/sys/class/hwmon`` root with a k10temp sensor and an unrelated decoy.

    ``hwmon0`` is a k10temp (AMD Ryzen) sensor at 52300 milli-°C (52.3 °C);
    ``hwmon1`` is an nvme sensor that name-matching readers must ignore.
    Returns the root directory itself, mirroring the real ``/sys/class/hwmon``
    layout where the ``hwmon*`` sensor directories live directly inside it.
    """
    hwmon0 = tmp_path / "hwmon0"
    hwmon0.mkdir()
    (hwmon0 / "name").write_text("k10temp\n")
    (hwmon0 / "temp1_input").write_text("52300\n")
    hwmon1 = tmp_path / "hwmon1"
    hwmon1.mkdir()
    (hwmon1 / "name").write_text("nvme\n")
    (hwmon1 / "temp1_input").write_text("40000\n")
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


def _one_slot(
    *,
    slot_id: int = 0,
    task_id: int | None = -1,
    processing: bool = False,
    decoded: int = 0,
    remaining: int = 0,
    context: int = 0,
    prompt_processed: int = 0,
    cached: int = 0,
) -> dict[str, Any]:
    """One realistic llama-server ``/slots`` object with every field the client consumes.

    ``n_prompt_tokens`` is the upstream MISNOMER for the current context size
    (it grows with decoded tokens), so ``context`` feeds that key.
    """
    return {
        "id": slot_id,
        "id_task": task_id,
        "is_processing": processing,
        "n_ctx": 16384,
        "n_prompt_tokens": context,
        "n_prompt_tokens_processed": prompt_processed,
        "n_prompt_tokens_cache": cached,
        "next_token": [{"id": 0, "n_decoded": decoded, "n_remain": remaining}],
    }


@pytest.fixture
def slots_idle_payload() -> list[dict[str, Any]]:
    """One idle slot: no task in flight, counters at rest."""
    return [_one_slot()]


@pytest.fixture
def slots_prefill_payload() -> list[dict[str, Any]]:
    """One busy slot mid-prefill: processing, nothing decoded yet."""
    return [_one_slot(task_id=7, processing=True, context=256, prompt_processed=256)]


@pytest.fixture
def slots_decode_payload() -> list[dict[str, Any]]:
    """One busy slot mid-decode: processing with decoded tokens and a remainder."""
    return [
        _one_slot(
            task_id=7,
            processing=True,
            decoded=64,
            remaining=448,
            context=576,
            prompt_processed=512,
            cached=128,
        )
    ]


@pytest.fixture
def slots_completion_edge_pair() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(busy, idle) payloads of the SAME task: the busy→idle completion edge.

    The idle payload keeps ``id_task`` but resets the counters, matching
    llama-server behavior at task completion.
    """
    busy = _one_slot(
        task_id=7,
        processing=True,
        decoded=64,
        remaining=448,
        context=576,
        prompt_processed=512,
        cached=128,
    )
    idle = _one_slot(task_id=7)
    return [busy], [idle]


@pytest.fixture
def slots_task_reset_pair() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(task A busy, task B busy) payloads: task B replaced task A between polls."""
    task_a = _one_slot(
        task_id=7,
        processing=True,
        decoded=64,
        remaining=448,
        context=576,
        prompt_processed=512,
        cached=128,
    )
    task_b = _one_slot(task_id=8, processing=True, context=300, prompt_processed=300)
    return [task_a], [task_b]


@pytest.fixture
def slots_empty_payload() -> list[dict[str, Any]]:
    """A ``/slots`` payload with no slot objects at all."""
    return []


@pytest.fixture
def props_payload() -> dict[str, Any]:
    """Realistic llama-server ``/props`` body (the fields the model line consumes)."""
    return {
        "build_info": "b13230-922a3b4",
        "model_path": "/models/Qwen4-35B-UD-Q4_K_XL.gguf",
        "model_alias": "qwen4-35b-a3b",
        "model_ftype": 34,
        "total_slots": 1,
        "default_generation_settings": {"n_ctx": 16384, "n_parallel": 1},
    }


@pytest.fixture
def models_payload() -> dict[str, Any]:
    """llama-server ``/v1/models`` body: one path-bearing model id."""
    return {
        "object": "list",
        "data": [
            {
                "id": "/models/Qwen4-35B-UD-Q4_K_XL.gguf",
                "object": "model",
                "created": 1765756800,
                "owned_by": "llama.cpp",
            }
        ],
    }
