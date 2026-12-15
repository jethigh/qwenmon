"""Tests for metrics.py: Prometheus parser, LLM extraction, MetricsClient deltas."""

import io
import time
from urllib.error import URLError

from qwenmon.metrics import (
    LlmDelta,
    MetricsClient,
    extract_llm_metrics,
    fetch_model_name,
    parse_prometheus,
)

URL = "http://localhost:8080/metrics"

_COUNTERS_ONLY = """\
# HELP llama:prompt_n Number of prompt tokens processed
# TYPE llama:prompt_n counter
llama:prompt_n{{slot="0"}} {prompt}
# TYPE llama:predicted_n counter
llama:predicted_n{{slot="0"}} {predicted}
"""

_COUNTERS_WITH_GAUGES = (
    _COUNTERS_ONLY
    + """\
# TYPE llama:prompt_per_second gauge
llama:prompt_per_second {prompt_ps}
# TYPE llama:predicted_per_second gauge
llama:predicted_per_second{{slot="0"}} {predicted_ps}
"""
)

_LLAMACPP_BODY = """\
# TYPE llamacpp:prompt_tokens_total counter
llamacpp:prompt_tokens_total {prompt}
# TYPE llamacpp:tokens_predicted_total counter
llamacpp:tokens_predicted_total {predicted}
# TYPE llamacpp:prompt_tokens_seconds gauge
llamacpp:prompt_tokens_seconds {prompt_ps}
# TYPE llamacpp:predicted_tokens_seconds gauge
llamacpp:predicted_tokens_seconds {predicted_ps}
"""

_LLAMACPP_BODY_WITH_ACC = (
    _LLAMACPP_BODY
    + """\
# TYPE llamacpp:prompt_seconds_total counter
llamacpp:prompt_seconds_total {prompt_acc}
# TYPE llamacpp:tokens_predicted_seconds_total counter
llamacpp:tokens_predicted_seconds_total {predicted_acc}
"""
)


class FakeOpener:
    """Injected opener returning queued bodies (str/bytes) or raising queued errors."""

    def __init__(self, bodies: list[str | bytes | Exception]) -> None:
        self._bodies = list(bodies)
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, *, timeout: float) -> io.BytesIO:
        self.calls.append((url, timeout))
        item = self._bodies.pop(0)
        if isinstance(item, Exception):
            raise item
        return io.BytesIO(item if isinstance(item, bytes) else item.encode("utf-8"))


def test_parse_skips_comments_and_blank_lines() -> None:
    text = "# HELP x desc\n# TYPE x gauge\n\nx_total 3\n   \n"
    assert parse_prometheus(text) == {"x_total": 3.0}


def test_parse_labeled_and_bare_forms() -> None:
    text = 'llama:prompt_n{slot="0"} 512\nllama:predicted_per_second 95.26\n'
    assert parse_prometheus(text) == {"llama:prompt_n": 512.0, "llama:predicted_per_second": 95.26}


def test_parse_ignores_garbage_lines() -> None:
    text = "garbage line here\nname_without_value\nbroken{unclosed 5\n{orphan} 3\n"
    assert parse_prometheus(text) == {}


def test_parse_ignores_timestamp_suffix() -> None:
    assert parse_prometheus("llama:prompt_n 512 1699999999999\n") == {"llama:prompt_n": 512.0}


def test_parse_value_forms() -> None:
    text = "a 512\nb 1.25\nc 1e3\nd 2.5E-2\ne -7.5\n"
    assert parse_prometheus(text) == {
        "a": 512.0,
        "b": 1.25,
        "c": 1000.0,
        "d": 0.025,
        "e": -7.5,
    }


def test_parse_label_variant_last_wins() -> None:
    text = 'llama:prompt_n{slot="0"} 5\nllama:prompt_n{slot="1"} 7\n'
    assert parse_prometheus(text) == {"llama:prompt_n": 7.0}


def test_parse_brace_inside_quoted_label_value() -> None:
    text = 'weird{note="a}b"} 9\n'
    assert parse_prometheus(text) == {"weird": 9.0}


def test_parse_full_fixture(fake_prometheus_text: str) -> None:
    assert parse_prometheus(fake_prometheus_text) == {
        "process_cpu_seconds_total": 12.34,
        "llama:prompt_n": 512.0,
        "llama:predicted_n": 2048.0,
        "llama:prompt_seconds": 1.25,
        "llama:predicted_seconds": 21.5,
        "llama:prompt_per_second": 409.6,
        "llama:predicted_per_second": 95.26,
    }


def test_extract_full_fixture(fake_prometheus_text: str) -> None:
    snapshot = extract_llm_metrics(parse_prometheus(fake_prometheus_text))
    assert snapshot is not None
    assert snapshot.prompt_tokens == 512
    assert snapshot.predicted_tokens == 2048
    assert snapshot.wall_seconds > 0


def test_extract_empty_scrape_returns_none() -> None:
    assert extract_llm_metrics({}) is None


def test_extract_non_llm_scrape_returns_none() -> None:
    assert extract_llm_metrics({"process_cpu_seconds_total": 12.34}) is None


def test_extract_llamacpp_naming() -> None:
    sampled = {"llamacpp:prompt_tokens_total": 7.0, "llamacpp:tokens_predicted_total": 32.0}
    snapshot = extract_llm_metrics(sampled)
    assert snapshot is not None
    assert (snapshot.prompt_tokens, snapshot.predicted_tokens) == (7, 32)


def test_extract_missing_counter_family_is_zero() -> None:
    snapshot = extract_llm_metrics({"llama:prompt_n": 10.0})
    assert snapshot is not None
    assert (snapshot.prompt_tokens, snapshot.predicted_tokens) == (10, 0)


def test_extract_legacy_name_wins_over_llamacpp() -> None:
    sampled = {"llama:prompt_n": 1.0, "llamacpp:prompt_tokens_total": 2.0}
    snapshot = extract_llm_metrics(sampled)
    assert snapshot is not None
    assert snapshot.prompt_tokens == 1


def test_extract_requests_processing_values() -> None:
    base = {"llamacpp:prompt_tokens_total": 10.0}
    snapshot = extract_llm_metrics({**base, "llamacpp:requests_processing": 3.0})
    assert snapshot is not None
    assert snapshot.requests_processing == 3

    snapshot = extract_llm_metrics({**base, "llamacpp:requests_processing": 0.0})
    assert snapshot is not None
    assert snapshot.requests_processing == 0  # idle server, distinct from None

    snapshot = extract_llm_metrics(base)
    assert snapshot is not None
    assert snapshot.requests_processing is None  # gauge absent from the scrape


def test_extract_legacy_requests_name_wins() -> None:
    sampled = {
        "llama:prompt_n": 1.0,
        "llama:requests": 5.0,
        "llamacpp:requests_processing": 2.0,
    }
    snapshot = extract_llm_metrics(sampled)
    assert snapshot is not None
    assert snapshot.requests_processing == 5


def test_extract_time_accumulators_current_family_only() -> None:
    sampled = {
        "llamacpp:prompt_tokens_total": 10.0,
        "llamacpp:prompt_seconds_total": 1.25,
        "llamacpp:tokens_predicted_seconds_total": 21.5,
    }
    snapshot = extract_llm_metrics(sampled)
    assert snapshot is not None
    assert snapshot.prompt_seconds_total == 1.25
    assert snapshot.predicted_seconds_total == 21.5

    # Legacy names are NOT consumed: llama:*_ms are milliseconds (unit mismatch
    # with the llamacpp busy-seconds accumulators), so they must stay out.
    legacy = {
        "llama:prompt_n": 10.0,
        "llama:prompt_ms": 1250.0,
        "llama:predicted_ms": 21500.0,
    }
    snapshot = extract_llm_metrics(legacy)
    assert snapshot is not None
    assert snapshot.prompt_seconds_total is None
    assert snapshot.predicted_seconds_total is None

    absent = {"llamacpp:prompt_tokens_total": 10.0}
    snapshot = extract_llm_metrics(absent)
    assert snapshot is not None
    assert snapshot.prompt_seconds_total is None
    assert snapshot.predicted_seconds_total is None


def test_read_delta_first_call_stores_snapshot_and_returns_none_rates() -> None:
    body = _COUNTERS_ONLY.format(prompt=512, predicted=2048)
    opener = FakeOpener([body])
    client = MetricsClient(opener=opener)
    delta = client.read_delta(URL)
    assert delta == LlmDelta(None, None, None, None)
    prev = client._prev
    assert prev is not None
    assert (prev.prompt_tokens, prev.predicted_tokens) == (512, 2048)
    assert prev.wall_seconds > 0
    assert opener.calls == [(URL, 2.0)]


def test_read_delta_custom_timeout_is_forwarded() -> None:
    opener = FakeOpener([_COUNTERS_ONLY.format(prompt=1, predicted=1)])
    MetricsClient(opener=opener, timeout=0.5).read_delta(URL)
    assert opener.calls == [(URL, 0.5)]


def test_read_delta_requests_processing_first_tick_none_then_current() -> None:
    body_first = _LLAMACPP_BODY.format(prompt=100, predicted=200, prompt_ps=0, predicted_ps=0)
    body_second = body_first + "llamacpp:requests_processing 2\n"
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    first = client.read_delta(URL)
    assert first is not None
    assert first.requests_processing is None  # first tick: no interval, gauge withheld
    delta = client.read_delta(URL)
    assert delta is not None
    assert delta.requests_processing == 2  # the current scrape's gauge, not a delta


def test_read_delta_prefers_server_gauges_and_computes_counter_deltas() -> None:
    body_first = _COUNTERS_WITH_GAUGES.format(
        prompt=512, predicted=2048, prompt_ps=409.6, predicted_ps=95.26
    )
    body_second = _COUNTERS_WITH_GAUGES.format(
        prompt=640, predicted=3072, prompt_ps=400.0, predicted_ps=100.5
    )
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=100.5,
        prompt_tokens_per_second=400.0,
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
    )


def test_read_delta_counter_based_rates_when_no_gauges(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _COUNTERS_ONLY.format(prompt=512, predicted=2048)
    body_second = _COUNTERS_ONLY.format(prompt=640, predicted=3072)
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    now[0] = 1004.0
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=256.0,  # 1024 predicted tokens over 4 s
        prompt_tokens_per_second=32.0,  # 128 prompt tokens over 4 s
        prompt_tokens_delta=128,
        predicted_tokens_delta=1024,
    )


def test_read_delta_zero_gauges_fall_back_to_counter_rates(monkeypatch) -> None:
    """Regression (live probe 2026-12-14): a zero rate gauge must not suppress the
    counter-derived rate.

    llama-server zeroes ``*_tokens_seconds`` the moment slots go idle; the old
    gauge-preference logic reported tokens/sec 0.0 even though the counters moved
    +4 prompt / +16 predicted between the two scrapes.
    """
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY.format(prompt=100, predicted=200, prompt_ps=0, predicted_ps=0)
    body_second = _LLAMACPP_BODY.format(prompt=104, predicted=216, prompt_ps=0, predicted_ps=0)
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)  # first tick: stores the snapshot, all-None delta
    now[0] = 1002.0
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=8.0,  # 16 predicted tokens over 2 s
        prompt_tokens_per_second=2.0,  # 4 prompt tokens over 2 s
        prompt_tokens_delta=4,
        predicted_tokens_delta=16,
    )


def test_read_delta_zero_wall_time_zero_gauges_yield_none_rates(monkeypatch) -> None:
    """wall == 0 (two scrapes inside one monotonic tick): zero gauges fall back to
    None rates instead of dividing by zero; the counter deltas are still reported."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])  # never advances: wall == 0
    body_first = _LLAMACPP_BODY.format(prompt=100, predicted=200, prompt_ps=0, predicted_ps=0)
    body_second = _LLAMACPP_BODY.format(prompt=104, predicted=216, prompt_ps=0, predicted_ps=0)
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=None,
        prompt_tokens_per_second=None,
        prompt_tokens_delta=4,
        predicted_tokens_delta=16,
    )


def test_read_delta_zero_wall_time_positive_gauge_still_reported(monkeypatch) -> None:
    """wall == 0: a positive gauge is reported as-is (gauges need no wall time,
    consistent with prior semantics); the counter deltas stay intact."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY.format(prompt=100, predicted=200, prompt_ps=1.0, predicted_ps=2.0)
    body_second = _LLAMACPP_BODY.format(
        prompt=104, predicted=216, prompt_ps=409.6, predicted_ps=95.26
    )
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=95.26,
        prompt_tokens_per_second=409.6,
        prompt_tokens_delta=4,
        predicted_tokens_delta=16,
    )


def test_read_delta_flush_tick_uses_accumulator_normalization(monkeypatch) -> None:
    """Regression (Diagnosis D probe, task 6285): the bulk-flush tick must report
    the accumulator-normalized phase average, not the scrape-wall artifact.

    The probe saw predicted +512 with tokens_predicted_seconds_total +24.412 s:
    the honest rate is 512 / 24.412 ≈ 20.97 t/s (server log: 20.93), while the
    wall-based ratio 512 / 1.0 s would claim a bogus 512 t/s.
    """
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179035,
        predicted=14450,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=496.185,
        predicted_acc=864.842,
    )
    body_second = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179067,
        predicted=14962,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=496.873,
        predicted_acc=889.254,
    )
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    now[0] = 1001.0
    delta = client.read_delta(URL)
    busy = 889.254 - 864.842  # the true decode wall, straight from the accumulator
    prompt_busy = 496.873 - 496.185
    assert delta == LlmDelta(
        tokens_per_second=512 / busy,
        prompt_tokens_per_second=32 / prompt_busy,
        prompt_tokens_delta=32,
        predicted_tokens_delta=512,
    )
    assert delta is not None
    assert delta.tokens_per_second != 512.0  # the wall artifact this fix removes
    assert delta.prompt_tokens_per_second != 32.0


def test_read_delta_frozen_decode_tick_keeps_zero_rate_semantics(monkeypatch) -> None:
    """Mid-generation ticks: counters AND accumulators frozen, gauges 0 →
    rates 0.0 (not None) and zero deltas — unchanged idle semantics."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179035,
        predicted=14450,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=496.185,
        predicted_acc=864.842,
    )
    client = MetricsClient(opener=FakeOpener([body, body]))
    client.read_delta(URL)
    now[0] = 1001.0
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=0.0,
        prompt_tokens_per_second=0.0,
        prompt_tokens_delta=0,
        predicted_tokens_delta=0,
    )


def test_read_delta_without_accumulators_keeps_gauge_then_wall_precedence(
    monkeypatch,
) -> None:
    """No accumulator lines in the scrape → Fix C behavior is fully preserved:
    a positive gauge wins over counter math; a zero gauge falls back to
    counter delta / wall."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY.format(
        prompt=100, predicted=200, prompt_ps=400.0, predicted_ps=95.26
    )
    body_gauge = _LLAMACPP_BODY.format(
        prompt=128, predicted=304, prompt_ps=400.0, predicted_ps=95.26
    )
    body_zero = _LLAMACPP_BODY.format(prompt=132, predicted=320, prompt_ps=0, predicted_ps=0)
    client = MetricsClient(opener=FakeOpener([body_first, body_gauge, body_zero]))
    client.read_delta(URL)

    now[0] = 1001.0
    gauge_tick = client.read_delta(URL)
    assert gauge_tick == LlmDelta(  # positive gauge wins over the 104/28 wall math
        tokens_per_second=95.26,
        prompt_tokens_per_second=400.0,
        prompt_tokens_delta=28,
        predicted_tokens_delta=104,
    )

    now[0] = 1002.0
    wall_tick = client.read_delta(URL)
    assert wall_tick == LlmDelta(  # zero gauge + no accumulators → wall fallback
        tokens_per_second=16.0,
        prompt_tokens_per_second=4.0,
        prompt_tokens_delta=4,
        predicted_tokens_delta=16,
    )


def test_read_delta_reset_or_nan_accumulator_delta_falls_through(monkeypatch) -> None:
    """accΔ <= 0 (server restart/reset) or NaN → the ratio is skipped and the
    gauge/wall fallback applies; no crash, no negative or NaN rate."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=100,
        predicted=200,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=100.0,
        predicted_acc=100.0,
    )
    body_reset = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=200, predicted=300, prompt_ps=0, predicted_ps=0, prompt_acc=50.0, predicted_acc=50.0
    )
    client = MetricsClient(opener=FakeOpener([body_first, body_reset]))
    client.read_delta(URL)
    now[0] = 1002.0
    reset_tick = client.read_delta(URL)
    assert reset_tick == LlmDelta(  # negative accΔ skipped → wall fallback 100/2
        tokens_per_second=50.0,
        prompt_tokens_per_second=50.0,
        prompt_tokens_delta=100,
        predicted_tokens_delta=100,
    )

    body_nan = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=200,
        predicted=300,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc="nan",
        predicted_acc="nan",
    )
    client_nan = MetricsClient(opener=FakeOpener([body_first, body_nan]))
    client_nan.read_delta(URL)
    now[0] = 1004.0
    nan_tick = client_nan.read_delta(URL)
    assert nan_tick == LlmDelta(  # NaN accΔ fails the > 0 test → wall fallback
        tokens_per_second=50.0,
        prompt_tokens_per_second=50.0,
        prompt_tokens_delta=100,
        predicted_tokens_delta=100,
    )


def test_read_delta_first_tick_with_accumulators_returns_all_none() -> None:
    """The first-tick contract is unchanged even with accumulator lines present;
    the accumulators are stored on the snapshot for the next tick."""
    body = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179035,
        predicted=14450,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=496.185,
        predicted_acc=864.842,
    )
    client = MetricsClient(opener=FakeOpener([body]))
    delta = client.read_delta(URL)
    assert delta == LlmDelta(None, None, None, None)
    prev = client._prev
    assert prev is not None
    assert prev.prompt_seconds_total == 496.185
    assert prev.predicted_seconds_total == 864.842


def test_read_delta_accumulator_rate_wins_over_positive_gauge(monkeypatch) -> None:
    """Precedence check (a before b): when accΔ > 0 AND the gauge is positive,
    the accumulator-normalized phase average is reported, not the gauge."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179035,
        predicted=14450,
        prompt_ps=0,
        predicted_ps=0,
        prompt_acc=496.185,
        predicted_acc=864.842,
    )
    body_second = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=179067,
        predicted=14962,
        prompt_ps=400.0,
        predicted_ps=99.0,
        prompt_acc=496.873,
        predicted_acc=889.254,
    )
    client = MetricsClient(opener=FakeOpener([body_first, body_second]))
    client.read_delta(URL)
    now[0] = 1001.0
    delta = client.read_delta(URL)
    busy = 889.254 - 864.842
    prompt_busy = 496.873 - 496.185
    assert delta == LlmDelta(
        tokens_per_second=512 / busy,  # NOT the 99.0 gauge
        prompt_tokens_per_second=32 / prompt_busy,  # NOT the 400.0 gauge
        prompt_tokens_delta=32,
        predicted_tokens_delta=512,
    )


def test_read_delta_failure_with_accumulator_bodies_preserves_prev(monkeypatch) -> None:
    """End-to-end via FakeOpener: a failed scrape between accumulator-bearing
    scrapes leaves prev intact by identity, and the next tick normalizes across
    the gap with the accumulated busy seconds."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=100, predicted=200, prompt_ps=0, predicted_ps=0, prompt_acc=10.0, predicted_acc=20.0
    )
    body_second = _LLAMACPP_BODY_WITH_ACC.format(
        prompt=200, predicted=400, prompt_ps=0, predicted_ps=0, prompt_acc=11.0, predicted_acc=25.0
    )
    opener = FakeOpener([body_first, URLError("connection refused"), body_second])
    client = MetricsClient(opener=opener)
    client.read_delta(URL)
    prev_after_first = client._prev
    assert client.read_delta(URL) is None
    assert client._prev is prev_after_first  # failed scrape never replaces state

    now[0] = 1003.0
    delta = client.read_delta(URL)
    busy = 25.0 - 20.0
    prompt_busy = 11.0 - 10.0
    assert delta == LlmDelta(
        tokens_per_second=200 / busy,  # 200 tokens over 5 busy seconds, not the 3 s wall
        prompt_tokens_per_second=100 / prompt_busy,
        prompt_tokens_delta=100,
        predicted_tokens_delta=200,
    )


def test_read_delta_failure_returns_none_and_preserves_prev(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body_first = _COUNTERS_ONLY.format(prompt=100, predicted=200)
    body_second = _COUNTERS_ONLY.format(prompt=150, predicted=300)
    opener = FakeOpener(
        [body_first, URLError("connection refused"), TimeoutError("timed out"), body_second]
    )
    client = MetricsClient(opener=opener)
    client.read_delta(URL)
    prev_after_first = client._prev
    assert client.read_delta(URL) is None
    assert client.read_delta(URL) is None
    assert client._prev is prev_after_first  # failed scrapes never replace state
    now[0] = 1002.0
    delta = client.read_delta(URL)
    assert delta == LlmDelta(
        tokens_per_second=50.0,  # 100 predicted tokens over 2 s vs the pre-failure snapshot
        prompt_tokens_per_second=25.0,
        prompt_tokens_delta=50,
        predicted_tokens_delta=100,
    )


def test_read_delta_malformed_body_returns_none() -> None:
    opener = FakeOpener([b"\xff\xfe not utf-8 at all"])
    client = MetricsClient(opener=opener)
    assert client.read_delta(URL) is None
    assert client._prev is None


def test_read_delta_garbage_text_returns_none_and_preserves_prev() -> None:
    body_first = _COUNTERS_ONLY.format(prompt=10, predicted=20)
    opener = FakeOpener([body_first, "not metrics at all\n", "process_cpu_seconds_total 1.0\n"])
    client = MetricsClient(opener=opener)
    client.read_delta(URL)
    prev_after_first = client._prev
    assert client.read_delta(URL) is None
    assert client.read_delta(URL) is None
    assert client._prev is prev_after_first


def test_read_delta_never_raises_on_response_read_failure() -> None:
    class BrokenResponse:
        def read(self) -> bytes:
            raise OSError("socket died")

    def opener(url: str, *, timeout: float) -> BrokenResponse:
        return BrokenResponse()

    client = MetricsClient(opener=opener)
    assert client.read_delta(URL) is None


def test_fetch_model_name_happy_path_drops_metrics_path() -> None:
    opener = FakeOpener([b'{"data": [{"id": "/models/Qwen4-35B.gguf"}]}'])
    assert fetch_model_name(URL, opener=opener) == "Qwen4-35B.gguf"
    # The metrics path is dropped: the opener hits the server root's /v1/models.
    assert opener.calls == [("http://localhost:8080/v1/models", 2.0)]


def test_fetch_model_name_slash_free_id_returned_as_is() -> None:
    opener = FakeOpener(['{"data": [{"id": "qwen4-35b"}]}'])
    assert fetch_model_name(URL, opener=opener) == "qwen4-35b"


def test_fetch_model_name_accepts_str_body() -> None:
    class StrBodyResponse:
        def read(self) -> str:
            return '{"data": [{"id": "/models/Qwen4-35B.gguf"}]}'

    def opener(url: str, *, timeout: float) -> StrBodyResponse:
        return StrBodyResponse()

    assert fetch_model_name(URL, opener=opener) == "Qwen4-35B.gguf"


def test_fetch_model_name_malformed_json_returns_none() -> None:
    opener = FakeOpener(["not json at all"])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_empty_data_list_returns_none() -> None:
    opener = FakeOpener(['{"data": []}'])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_data_not_a_list_returns_none() -> None:
    opener = FakeOpener(['{"data": {"0": {"id": "x"}}}'])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_payload_not_a_dict_returns_none() -> None:
    opener = FakeOpener(['[{"id": "x"}]'])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_missing_nonstring_or_empty_id_returns_none() -> None:
    for body in ('{"data": [{}]}', '{"data": [{"id": 42}]}', '{"data": [{"id": ""}]}'):
        assert fetch_model_name(URL, opener=FakeOpener([body])) is None


def test_fetch_model_name_first_entry_not_a_dict_returns_none() -> None:
    opener = FakeOpener(['{"data": ["not-a-dict"]}'])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_opener_error_returns_none() -> None:
    opener = FakeOpener([URLError("connection refused")])
    assert fetch_model_name(URL, opener=opener) is None


def test_fetch_model_name_invalid_metrics_url_returns_none() -> None:
    # No scheme/netloc: the derivation is unusable and the opener is never called.
    opener = FakeOpener([])
    assert fetch_model_name("not a url", opener=opener) is None
    assert opener.calls == []
    # A urlparse ValueError (malformed IPv6 host) is swallowed too.
    assert fetch_model_name("http://[::1", opener=FakeOpener([])) is None
