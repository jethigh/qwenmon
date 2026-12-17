"""Tests for __main__.py: loop injection seam, signal handling, per-tick survival."""

import json
import signal
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from qwenmon import __main__ as main_mod
from qwenmon.config import Config
from qwenmon.llm import RequestSummary, SlotsClient
from qwenmon.log_writer import LogWriter
from qwenmon.sampler import Sample

_INTERVAL = 0.25
_SERVER_URL = "http://example:9999"


@pytest.fixture(autouse=True)
def _clear_stop_flag() -> Iterator[None]:
    """Keep the module-level stop flag clear before and after every test."""
    main_mod._stop_requested = False
    yield
    main_mod._stop_requested = False


def _config(output: Path, requests_output: Path) -> Config:
    return Config(
        server_url=_SERVER_URL,
        interval=_INTERVAL,
        output=output,
        requests_output=requests_output,
        gpu_path=Path("/nonexistent-qwenmon-test"),  # never read: sampler is injected
    )


def _make_sample(timestamp: datetime) -> Sample:
    """Fully populated Sample for loop-level assertions."""
    return Sample(
        timestamp=timestamp,
        gpu_util_percent=85.0,
        vram_used_bytes=4563402752,
        vram_total_bytes=12884901888,
        gpu_temp_celsius=58.5,
        gpu_power_watts=75.0,
        fan_rpm=1850,
        fan_percent=37.0,
        cpu_percent=12.5,
        cpu_temp_celsius=52.3,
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
        slots=None,
    )


def _make_summary(timestamp: datetime) -> RequestSummary:
    """One completed-request summary for request-writer assertions."""
    return RequestSummary(
        timestamp=timestamp,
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


def _stamps(count: int) -> list[datetime]:
    return [datetime(2026, 12, 13, 12, 0, i, tzinfo=UTC) for i in range(count)]


class _FakeSampler:
    """Sampler stand-in: pops one queued result per tick, one queued drain per tick.

    A queued ``BaseException`` is raised instead of returned (scripts failures,
    including ``KeyboardInterrupt``); ``None`` simulates an activity-gated tick.
    The drain queue is optional: ticks without a queued drain return an empty
    tuple. Records every ``collect`` argument and every drain so tests can
    assert clock wiring and drain-on-every-tick behavior.
    """

    def __init__(
        self,
        results: list[Sample | None | BaseException],
        drains: list[tuple[RequestSummary, ...]] | None = None,
    ) -> None:
        self._results = list(results)
        self._drains = list(drains) if drains is not None else []
        self.calls: list[datetime] = []
        self.drains = 0

    def collect(self, now_utc: datetime) -> Sample | None:
        self.calls.append(now_utc)
        item = self._results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def drain_requests(self) -> tuple[RequestSummary, ...]:
        self.drains += 1
        return self._drains.pop(0) if self._drains else ()


class _FakeClock:
    """``clock`` stand-in: returns queued timestamps in order."""

    def __init__(self, stamps: list[datetime]) -> None:
        self._stamps = list(stamps)

    def __call__(self) -> datetime:
        return self._stamps.pop(0)


class _StopAfterTicks:
    """``should_stop`` stand-in: False for the first ``ticks`` checks, then True."""

    def __init__(self, ticks: int) -> None:
        self._checks_left = ticks

    def __call__(self) -> bool:
        self._checks_left -= 1
        return self._checks_left < 0


# --- _run_loop: writes, gating, pacing ---


def test_run_loop_writes_gate_passing_samples_and_skips_gated_ticks(tmp_path: Path) -> None:
    out = tmp_path / "log.jsonl"
    stamps = _stamps(3)
    samples = [_make_sample(stamp) for stamp in stamps]
    sampler = _FakeSampler([samples[0], None, samples[2]])  # middle tick is gated out
    sleeps: list[float] = []

    with LogWriter(out) as writer:
        main_mod._run_loop(
            _config(out, tmp_path / "requests.jsonl"),
            sampler,
            writer,
            sleep=sleeps.append,
            clock=_FakeClock(stamps),
            should_stop=_StopAfterTicks(3),
        )

    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # the gated tick wrote nothing
    records = [json.loads(line) for line in lines]
    assert records[0] == samples[0].to_dict()
    assert records[1] == samples[2].to_dict()
    assert records[0]["timestamp"] == stamps[0].isoformat()
    assert sampler.calls == stamps  # clock stamped every tick, including the gated one
    assert sleeps == [_INTERVAL] * 3


def test_run_loop_stops_after_exactly_n_ticks(tmp_path: Path) -> None:
    out = tmp_path / "log.jsonl"
    sampler = _FakeSampler([None, None, None])  # all gated
    sleeps: list[float] = []

    with LogWriter(out) as writer:
        main_mod._run_loop(
            _config(out, tmp_path / "requests.jsonl"),
            sampler,
            writer,
            sleep=sleeps.append,
            clock=_FakeClock(_stamps(3)),
            should_stop=_StopAfterTicks(3),
        )

    assert sleeps == [_INTERVAL] * 3  # exactly 3 sleeps: one per tick, then the stop check
    assert len(sampler.calls) == 3
    assert out.read_text(encoding="utf-8") == ""  # every tick gated: nothing written


# --- Request summaries: ungated writes, drain-per-tick, drop-without-writer ---


def test_run_loop_writes_request_summaries_ungated_even_on_gated_ticks(tmp_path: Path) -> None:
    """Summaries go to the requests file even when the sample itself was gated out."""
    out = tmp_path / "log.jsonl"
    requests_out = tmp_path / "requests.jsonl"
    stamps = _stamps(3)
    samples = [_make_sample(stamp) for stamp in stamps]
    summaries = [_make_summary(stamp) for stamp in stamps]
    # Tick 1: sample written + summary. Tick 2: gated out, but its summary
    # must still be written (ungated). Tick 3: sample + summary.
    sampler = _FakeSampler(
        [samples[0], None, samples[2]],
        drains=[(summaries[0],), (summaries[1],), (summaries[2],)],
    )

    with (
        LogWriter(out) as writer,
        LogWriter(requests_out) as request_writer,
    ):
        main_mod._run_loop(
            _config(out, requests_out),
            sampler,
            writer,
            request_writer,
            sleep=lambda seconds: None,
            clock=_FakeClock(stamps),
            should_stop=_StopAfterTicks(3),
        )

    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # the gated tick wrote no sample
    request_lines = requests_out.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in request_lines]
    assert records == [summary.to_dict() for summary in summaries]  # all three, ungated
    assert records[1]["timestamp"] == stamps[1].isoformat()
    assert sampler.drains == 3  # drained exactly once per tick


def test_run_loop_drops_summaries_when_request_writer_is_none(tmp_path: Path) -> None:
    """No request writer: the sampler is still drained every tick, results dropped."""
    out = tmp_path / "log.jsonl"
    stamps = _stamps(2)
    sampler = _FakeSampler(
        [_make_sample(stamp) for stamp in stamps],
        drains=[(_make_summary(stamps[0]),), (_make_summary(stamps[1]),)],
    )

    with LogWriter(out) as writer:
        main_mod._run_loop(
            _config(out, tmp_path / "requests.jsonl"),
            sampler,
            writer,
            sleep=lambda seconds: None,
            clock=_FakeClock(stamps),
            should_stop=_StopAfterTicks(2),
        )

    assert sampler.drains == 2  # drain still happens with no writer
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2  # samples unaffected
    assert not (tmp_path / "requests.jsonl").exists()  # nothing written anywhere


# --- Signal handling ---


def test_request_stop_sets_flag_and_handlers_install_and_restore() -> None:
    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)

    previous = main_mod._install_stop_handlers()
    try:
        assert signal.getsignal(signal.SIGINT) is main_mod._request_stop
        assert signal.getsignal(signal.SIGTERM) is main_mod._request_stop
        assert main_mod._stop_flag_is_set() is False
        main_mod._request_stop(signal.SIGINT, None)  # as if SIGINT arrived
        assert main_mod._stop_requested is True
        assert main_mod._stop_flag_is_set() is True
    finally:
        main_mod._restore_handlers(previous)

    assert signal.getsignal(signal.SIGINT) is original_int
    assert signal.getsignal(signal.SIGTERM) is original_term


# --- main: wiring, exit codes, end-to-end ---


def test_main_wires_config_sampler_and_writers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "log.jsonl"
    requests_out = tmp_path / "requests.jsonl"
    captured: dict[str, Any] = {}

    def record_run_loop(
        config: Config, sampler: object, writer: object, request_writer: object
    ) -> None:
        captured["config"] = config
        captured["sampler"] = sampler
        captured["writer"] = writer
        captured["request_writer"] = request_writer

    def record_sampler(config: Config, client: SlotsClient) -> _FakeSampler:
        captured["sampler_config"] = config
        captured["client"] = client
        return _FakeSampler([])

    monkeypatch.setattr(main_mod, "_run_loop", record_run_loop)
    monkeypatch.setattr(main_mod, "Sampler", record_sampler)
    handlers_before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

    rc = main_mod.main(
        [
            "--output",
            str(out),
            "--requests-output",
            str(requests_out),
            "--interval",
            "0.5",
            "--server-url",
            _SERVER_URL,
        ]
    )

    assert rc == 0
    config = captured["config"]
    assert config.output == out
    assert config.requests_output == requests_out
    assert config.interval == 0.5
    assert config.server_url == _SERVER_URL
    assert captured["sampler_config"] is config  # Sampler built from the parsed config
    assert isinstance(captured["client"], SlotsClient)
    assert isinstance(captured["sampler"], _FakeSampler)
    assert isinstance(captured["writer"], LogWriter)
    assert isinstance(captured["request_writer"], LogWriter)
    assert out.exists()  # LogWriter eagerly opens the sample output file
    assert requests_out.exists()  # and the requests output file
    handlers_after = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    assert handlers_after == handlers_before  # handlers restored on the way out


def test_main_end_to_end_stops_on_signal_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "log.jsonl"
    ticks = 3

    class SignalingSampler:
        """Returns samples; on the final tick it fires the SIGINT handler directly."""

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, now_utc: datetime) -> Sample | None:
            self.calls += 1
            if self.calls == ticks:
                main_mod._request_stop(signal.SIGINT, None)  # simulate SIGINT arriving
            return _make_sample(now_utc)

        def drain_requests(self) -> tuple[RequestSummary, ...]:
            return ()

    sampler = SignalingSampler()
    monkeypatch.setattr(main_mod, "Sampler", lambda config, client: sampler)

    rc = main_mod.main(
        [
            "--output",
            str(out),
            "--requests-output",
            str(tmp_path / "requests.jsonl"),
            "--interval",
            "0.001",
        ]
    )

    assert rc == 0  # clean shutdown on the stop request
    assert sampler.calls == ticks
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == ticks
    for line in lines:
        record = json.loads(line)
        assert record["gpu_util_percent"] == 85.0
        stamp = datetime.fromisoformat(record["timestamp"])
        assert stamp.utcoffset() == timedelta(0)  # UTC ISO-8601 invariant


def test_main_resets_stop_flag_before_running_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stop request left over from a previous in-process run must not skip the loop."""
    out = tmp_path / "log.jsonl"
    ticks = 2

    # Stale request from a "previous run": set after the autouse fixture cleared it.
    main_mod._stop_requested = True
    assert main_mod._stop_flag_is_set() is True

    class SignalingSampler:
        """Returns samples; on the final tick it fires a fresh SIGINT to stop the loop."""

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, now_utc: datetime) -> Sample | None:
            self.calls += 1
            if self.calls == ticks:
                main_mod._request_stop(signal.SIGINT, None)
            return _make_sample(now_utc)

        def drain_requests(self) -> tuple[RequestSummary, ...]:
            return ()

    sampler = SignalingSampler()
    monkeypatch.setattr(main_mod, "Sampler", lambda config, client: sampler)

    rc = main_mod.main(
        [
            "--output",
            str(out),
            "--requests-output",
            str(tmp_path / "requests.jsonl"),
            "--interval",
            "0.001",
        ]
    )

    assert sampler.calls == ticks  # the loop ran: main() reset the flag on entry
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == ticks
    assert rc == 0


def test_main_survives_per_tick_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "log.jsonl"
    ticks = 3

    class FlakySampler:
        """Raises RuntimeError on tick 2; requests a stop after the final tick."""

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, now_utc: datetime) -> Sample | None:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("tick 2 is broken")
            if self.calls == ticks:
                main_mod._request_stop(signal.SIGINT, None)
            return _make_sample(now_utc)

        def drain_requests(self) -> tuple[RequestSummary, ...]:
            return ()

    sampler = FlakySampler()
    monkeypatch.setattr(main_mod, "Sampler", lambda config, client: sampler)

    rc = main_mod.main(
        [
            "--output",
            str(out),
            "--requests-output",
            str(tmp_path / "requests.jsonl"),
            "--interval",
            "0.001",
        ]
    )

    err = capsys.readouterr().err
    assert "RuntimeError" in err
    assert "tick 2 is broken" in err
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # ticks 1 and 3 recorded; the failed tick wrote nothing
    assert sampler.calls == ticks  # the loop did not die on the bad tick
    assert rc == 0


def test_main_returns_zero_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "log.jsonl"
    first = _make_sample(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    sampler = _FakeSampler([first, KeyboardInterrupt()])
    monkeypatch.setattr(main_mod, "Sampler", lambda config, client: sampler)

    rc = main_mod.main(
        [
            "--output",
            str(out),
            "--requests-output",
            str(tmp_path / "requests.jsonl"),
            "--interval",
            "0.001",
        ]
    )

    assert rc == 0  # belt-and-braces: KI is caught around the loop, not propagated
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # the first tick was flushed before the interrupt


def test_main_propagates_systemexit_for_bad_interval() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main_mod.main(["--interval", "-1"])
    assert excinfo.value.code == 2
