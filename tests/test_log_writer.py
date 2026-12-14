"""Tests for log_writer.py: append-only JSONL writes, flush/close, UTF-8."""

import json
from pathlib import Path
from typing import Any

import pytest

from qwenmon.log_writer import LogWriter

SAMPLE_A: dict[str, Any] = {
    "timestamp": "2026-12-13T12:00:00+00:00",
    "gpu_util_percent": 85.0,
    "vram_used_bytes": 4563402752,
    "tokens_per_second": 95.26,
    "fan_rpm": None,
}
SAMPLE_B: dict[str, Any] = {
    "timestamp": "2026-12-13T12:00:01+00:00",
    "gpu_util_percent": 0.0,
    "vram_used_bytes": 1024,
    "tokens_per_second": None,
    "fan_rpm": 1850,
}
SAMPLE_C: dict[str, Any] = {
    "timestamp": "2026-12-13T12:00:02+00:00",
    "gpu_util_percent": 42.5,
    "mem_available_bytes": 24589120 * 1024,
    "predicted_tokens_delta": 1024,
}


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


# --- Happy path ---


def test_write_three_samples_produces_three_valid_json_lines(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    for sample in (SAMPLE_A, SAMPLE_B, SAMPLE_C):
        writer.write(sample)
    writer.close()

    lines = _read_lines(path)
    assert len(lines) == 3
    assert [json.loads(line) for line in lines] == [SAMPLE_A, SAMPLE_B, SAMPLE_C]


def test_written_file_ends_with_newline(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    writer.close()

    assert path.read_text(encoding="utf-8").endswith("\n")


def test_flush_per_line_survives_without_close(tmp_path: Path) -> None:
    """Each write flushes, so content is on disk before close (crash safety)."""
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    assert _read_lines(path) == [json.dumps(SAMPLE_A, ensure_ascii=False)]
    writer.close()


# --- Append semantics ---


def test_two_writers_on_same_path_accumulate_without_truncation(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"

    first = LogWriter(path)
    first.write(SAMPLE_A)
    first.close()

    second = LogWriter(path)  # must not truncate the existing file
    second.write(SAMPLE_B)
    second.close()

    lines = _read_lines(path)
    assert len(lines) == 2
    assert [json.loads(line) for line in lines] == [SAMPLE_A, SAMPLE_B]


def test_append_preserves_preexisting_content(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    path.write_text('{"legacy": true}\n', encoding="utf-8")

    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    writer.close()

    lines = _read_lines(path)
    assert len(lines) == 2
    assert json.loads(lines[0]) == {"legacy": True}
    assert json.loads(lines[1]) == SAMPLE_A


# --- Parent directory creation ---


def test_creates_nested_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "nested" / "dirs" / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    writer.close()

    assert path.exists()
    assert [json.loads(line) for line in _read_lines(path)] == [SAMPLE_A]


def test_existing_parent_directory_is_fine(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)  # parent is tmp_path, which already exists
    writer.write(SAMPLE_A)
    writer.close()

    assert [json.loads(line) for line in _read_lines(path)] == [SAMPLE_A]


# --- allow_nan=False contract (sampler sanitizes upstream) ---


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_write_non_finite_raises_value_error(tmp_path: Path, bad: float) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    sample: dict[str, Any] = {"timestamp": "2026-12-13T12:00:00+00:00", "rate": bad}
    with pytest.raises(ValueError):
        writer.write(sample)
    writer.close()


def test_non_finite_write_leaves_file_untouched(tmp_path: Path) -> None:
    """The failed write must not leave a partial or corrupt line behind."""
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    with pytest.raises(ValueError):
        writer.write({"rate": float("nan")})
    writer.close()

    lines = _read_lines(path)
    assert lines == [json.dumps(SAMPLE_A, ensure_ascii=False)]


# --- close() semantics ---


def test_double_close_is_a_noop(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    writer.close()
    writer.close()  # must not raise


def test_close_after_zero_writes_is_safe(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.close()  # eager open created the file; closing must be safe
    writer.close()

    assert path.exists()
    assert path.read_text(encoding="utf-8") == ""


def test_write_after_close_raises_value_error(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    writer.write(SAMPLE_A)
    writer.close()

    with pytest.raises(ValueError):
        writer.write(SAMPLE_B)


# --- UTF-8 / ensure_ascii=False ---


def test_non_ascii_values_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    sample: dict[str, Any] = {
        "timestamp": "2026-12-13T12:00:00+00:00",
        "model": "Qwen4 — 35B「テスト」",
        "note": "café über",
    }
    writer = LogWriter(path)
    writer.write(sample)
    writer.close()

    lines = _read_lines(path)
    assert lines == [json.dumps(sample, ensure_ascii=False)]  # raw UTF-8, not \uXXXX escapes
    assert "\\u" not in lines[0]
    assert json.loads(lines[0]) == sample


# --- Context manager ---


def test_context_manager_writes_and_closes(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    with LogWriter(path) as writer:
        assert isinstance(writer, LogWriter)
        writer.write(SAMPLE_A)
        writer.write(SAMPLE_B)

    assert [json.loads(line) for line in _read_lines(path)] == [SAMPLE_A, SAMPLE_B]


def test_write_after_context_exit_raises_value_error(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    with LogWriter(path) as writer:
        writer.write(SAMPLE_A)

    with pytest.raises(ValueError):
        writer.write(SAMPLE_B)


def test_context_manager_closes_on_exception(tmp_path: Path) -> None:
    path = tmp_path / "qwenmon.jsonl"
    writer = LogWriter(path)
    with pytest.raises(RuntimeError), writer:
        writer.write(SAMPLE_A)
        raise RuntimeError("boom")

    # The first write was flushed before the exception; the writer is closed.
    assert [json.loads(line) for line in _read_lines(path)] == [SAMPLE_A]
    with pytest.raises(ValueError):
        writer.write(SAMPLE_B)
