"""Tests for CLI/env config parsing (server URL, requests output, aliases)."""

import sys
from pathlib import Path

import pytest

from qwenmon.config import Config, parse_args

ENV_VARS = (
    "QWENMON_SERVER_URL",
    "QWENMON_METRICS_URL",
    "QWENMON_INTERVAL",
    "QWENMON_OUTPUT",
    "QWENMON_REQUESTS_OUTPUT",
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
        server_url="http://localhost:8080",
        interval=1.0,
        output=Path("qwenmon.jsonl"),
        requests_output=Path("qwenmon-requests.jsonl"),
        gpu_path=Path("/sys/class/drm/card1/device"),
    )


def test_path_fields_are_path_instances() -> None:
    cfg = parse_args([])
    assert isinstance(cfg.output, Path)
    assert isinstance(cfg.requests_output, Path)
    assert isinstance(cfg.gpu_path, Path)


def test_cli_overrides_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QWENMON_SERVER_URL", "http://env-host:9999")
    monkeypatch.setenv("QWENMON_INTERVAL", "5")
    monkeypatch.setenv("QWENMON_OUTPUT", str(tmp_path / "env.jsonl"))
    monkeypatch.setenv("QWENMON_REQUESTS_OUTPUT", str(tmp_path / "env-requests.jsonl"))
    monkeypatch.setenv("QWENMON_GPU_PATH", str(tmp_path / "env-gpu"))
    cfg = parse_args(
        [
            "--server-url",
            "http://cli-host:1234",
            "--interval",
            "0.5",
            "--output",
            str(tmp_path / "cli.jsonl"),
            "--requests-output",
            str(tmp_path / "cli-requests.jsonl"),
            "--gpu-path",
            str(tmp_path / "cli-gpu"),
        ]
    )
    assert cfg.server_url == "http://cli-host:1234"
    assert cfg.interval == 0.5
    assert cfg.output == tmp_path / "cli.jsonl"
    assert cfg.requests_output == tmp_path / "cli-requests.jsonl"
    assert cfg.gpu_path == tmp_path / "cli-gpu"


def test_env_used_when_cli_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QWENMON_SERVER_URL", "http://env-host:9999")
    monkeypatch.setenv("QWENMON_INTERVAL", "2.5")
    monkeypatch.setenv("QWENMON_OUTPUT", str(tmp_path / "env.jsonl"))
    monkeypatch.setenv("QWENMON_REQUESTS_OUTPUT", str(tmp_path / "env-requests.jsonl"))
    monkeypatch.setenv("QWENMON_GPU_PATH", str(tmp_path / "env-gpu"))
    cfg = parse_args([])
    assert cfg.server_url == "http://env-host:9999"
    assert cfg.interval == 2.5
    assert cfg.output == tmp_path / "env.jsonl"
    assert cfg.requests_output == tmp_path / "env-requests.jsonl"
    assert cfg.gpu_path == tmp_path / "env-gpu"


def test_metrics_url_cli_sets_server_url() -> None:
    """The legacy --metrics-url flag is accepted as an alias for --server-url."""
    cfg = parse_args(["--metrics-url", "http://legacy:8080/metrics"])
    assert cfg.server_url == "http://legacy:8080/metrics"


def test_metrics_url_env_sets_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy QWENMON_METRICS_URL env var is accepted as an alias."""
    monkeypatch.setenv("QWENMON_METRICS_URL", "http://legacy:8080/metrics")
    cfg = parse_args([])
    assert cfg.server_url == "http://legacy:8080/metrics"


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        # --server-url beats the legacy flag and both env vars.
        (
            ["--server-url", "http://cli-server:1", "--metrics-url", "http://cli-legacy:2"],
            {
                "QWENMON_SERVER_URL": "http://env-server:3",
                "QWENMON_METRICS_URL": "http://env-legacy:4",
            },
            "http://cli-server:1",
        ),
        # --server-url beats both env vars even without the legacy flag.
        (
            ["--server-url", "http://cli-server:1"],
            {
                "QWENMON_SERVER_URL": "http://env-server:3",
                "QWENMON_METRICS_URL": "http://env-legacy:4",
            },
            "http://cli-server:1",
        ),
        # --metrics-url beats QWENMON_SERVER_URL.
        (
            ["--metrics-url", "http://cli-legacy:2"],
            {
                "QWENMON_SERVER_URL": "http://env-server:3",
                "QWENMON_METRICS_URL": "http://env-legacy:4",
            },
            "http://cli-legacy:2",
        ),
        # QWENMON_SERVER_URL beats QWENMON_METRICS_URL.
        (
            [],
            {
                "QWENMON_SERVER_URL": "http://env-server:3",
                "QWENMON_METRICS_URL": "http://env-legacy:4",
            },
            "http://env-server:3",
        ),
        # Any CLI flag beats any env var.
        (
            ["--metrics-url", "http://cli-legacy:2"],
            {
                "QWENMON_SERVER_URL": "http://env-server:3",
                "QWENMON_METRICS_URL": "http://env-legacy:4",
            },
            "http://cli-legacy:2",
        ),
        # Only the legacy env var set.
        ([], {"QWENMON_METRICS_URL": "http://env-legacy:4"}, "http://env-legacy:4"),
        # Nothing set: the built-in default.
        ([], {}, "http://localhost:8080"),
    ],
    ids=[
        "server-url-beats-legacy-flag-and-env",
        "server-url-beats-env",
        "metrics-url-beats-server-env",
        "server-env-beats-metrics-env",
        "cli-beats-env",
        "metrics-env-only",
        "default",
    ],
)
def test_server_url_precedence(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], env: dict[str, str], expected: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    cfg = parse_args(argv)
    assert cfg.server_url == expected


def test_requests_output_cli_overrides_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QWENMON_REQUESTS_OUTPUT", str(tmp_path / "env-requests.jsonl"))
    cfg = parse_args(["--requests-output", str(tmp_path / "cli-requests.jsonl")])
    assert cfg.requests_output == tmp_path / "cli-requests.jsonl"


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
