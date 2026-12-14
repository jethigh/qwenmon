"""Tests for CLI/env config parsing (Step 2)."""

import sys
from pathlib import Path

import pytest

from qwenmon.config import Config, parse_args

ENV_VARS = (
    "QWENMON_METRICS_URL",
    "QWENMON_INTERVAL",
    "QWENMON_OUTPUT",
    "QWENMON_GPU_PATH",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure no ambient QWENMON_* env vars leak into any test."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_defaults_when_no_cli_or_env() -> None:
    cfg = parse_args([])
    assert cfg == Config(
        metrics_url="http://localhost:8080/metrics",
        interval=1.0,
        output=Path("qwenmon.jsonl"),
        gpu_path=Path("/sys/class/drm/card1/device"),
    )


def test_path_fields_are_path_instances() -> None:
    cfg = parse_args([])
    assert isinstance(cfg.output, Path)
    assert isinstance(cfg.gpu_path, Path)


def test_cli_overrides_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QWENMON_METRICS_URL", "http://env-host:9999/metrics")
    monkeypatch.setenv("QWENMON_INTERVAL", "5")
    monkeypatch.setenv("QWENMON_OUTPUT", str(tmp_path / "env.jsonl"))
    monkeypatch.setenv("QWENMON_GPU_PATH", str(tmp_path / "env-gpu"))
    cfg = parse_args(
        [
            "--metrics-url",
            "http://cli-host:1234/metrics",
            "--interval",
            "0.5",
            "--output",
            str(tmp_path / "cli.jsonl"),
            "--gpu-path",
            str(tmp_path / "cli-gpu"),
        ]
    )
    assert cfg.metrics_url == "http://cli-host:1234/metrics"
    assert cfg.interval == 0.5
    assert cfg.output == tmp_path / "cli.jsonl"
    assert cfg.gpu_path == tmp_path / "cli-gpu"


def test_env_used_when_cli_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QWENMON_METRICS_URL", "http://env-host:9999/metrics")
    monkeypatch.setenv("QWENMON_INTERVAL", "2.5")
    monkeypatch.setenv("QWENMON_OUTPUT", str(tmp_path / "env.jsonl"))
    monkeypatch.setenv("QWENMON_GPU_PATH", str(tmp_path / "env-gpu"))
    cfg = parse_args([])
    assert cfg.metrics_url == "http://env-host:9999/metrics"
    assert cfg.interval == 2.5
    assert cfg.output == tmp_path / "env.jsonl"
    assert cfg.gpu_path == tmp_path / "env-gpu"


def test_argv_none_reads_sys_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["qwenmon", "--interval", "3"])
    cfg = parse_args()
    assert cfg.interval == 3.0


@pytest.mark.parametrize("value", ["0", "-1"])
def test_non_positive_interval_exits(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--interval", value])
    assert excinfo.value.code == 2
    assert "interval must be > 0" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "inf", "1e400"])
def test_non_finite_interval_cli_exits(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--interval", value])
    assert excinfo.value.code == 2
    assert "interval must be > 0" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "inf", "1e400"])
def test_non_finite_interval_env_exits(
    monkeypatch: pytest.MonkeyPatch, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("QWENMON_INTERVAL", value)
    with pytest.raises(SystemExit) as excinfo:
        parse_args([])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "QWENMON_INTERVAL" in err
    assert "interval must be > 0" in err


def test_non_numeric_interval_exits(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--interval", "abc"])
    assert excinfo.value.code == 2
    assert "interval must be a number" in capsys.readouterr().err


def test_invalid_env_interval_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("QWENMON_INTERVAL", "not-a-number")
    with pytest.raises(SystemExit) as excinfo:
        parse_args([])
    assert excinfo.value.code == 2
    assert "QWENMON_INTERVAL" in capsys.readouterr().err


@pytest.mark.parametrize("bad_env", ["garbage", "nan"])
def test_cli_interval_wins_over_malformed_env(
    monkeypatch: pytest.MonkeyPatch, bad_env: str
) -> None:
    monkeypatch.setenv("QWENMON_INTERVAL", bad_env)
    cfg = parse_args(["--interval", "2"])
    assert cfg.interval == 2.0


def test_help_works_with_malformed_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("QWENMON_INTERVAL", "garbage")
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--help"])
    assert excinfo.value.code == 0
    assert "--interval" in capsys.readouterr().out
