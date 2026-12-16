"""Tests for llm.py: /slots parsing, SlotsClient state machine, metadata fetchers."""

import json
from datetime import UTC, datetime
from typing import Any
from urllib.error import URLError

from conftest import FakeOpener

from qwenmon.llm import (
    SlotsClient,
    SlotState,
    _aggregate_phase,
    fetch_model_name,
    fetch_server_info,
    parse_slots,
)

SERVER = "http://localhost:8080"
NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    """Injectable monotonic clock: tests advance ``now`` between reads."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _slots_json(
    *,
    slot_id: int = 0,
    task_id: int | None = -1,
    processing: bool = False,
    decoded: int = 0,
    remaining: int = 0,
    context: int = 0,
    prompt_processed: int = 0,
    cached: int = 0,
) -> str:
    """A one-slot ``/slots`` response body with the given counters (for FakeOpener)."""
    return json.dumps(
        [
            {
                "id": slot_id,
                "id_task": task_id,
                "is_processing": processing,
                "n_ctx": 16384,
                "n_prompt_tokens": context,
                "n_prompt_tokens_processed": prompt_processed,
                "n_prompt_tokens_cache": cached,
                "next_token": [{"id": 0, "n_decoded": decoded, "n_remain": remaining}],
            }
        ]
    )


# --- parse_slots: defensive parsing -------------------------------------------


def test_parse_slots_idle_payload(slots_idle_payload: list[dict[str, Any]]) -> None:
    states = parse_slots(slots_idle_payload)
    assert len(states) == 1
    state = states[0]
    assert state.id == 0
    assert state.processing is False
    assert state.phase == "idle"
    assert state.task_id == -1
    assert state.context_tokens == 0
    assert state.prompt_processed == 0
    assert state.cached_tokens == 0
    assert state.decoded_tokens == 0
    assert state.remaining_tokens == 0
    assert state.ctx_size == 16384


def test_parse_slots_prefill_and_decode_phases(
    slots_prefill_payload: list[dict[str, Any]],
    slots_decode_payload: list[dict[str, Any]],
) -> None:
    prefill = parse_slots(slots_prefill_payload)[0]
    assert prefill.processing is True
    assert prefill.phase == "prefill"  # processing, nothing decoded yet
    assert prefill.decoded_tokens == 0
    decode = parse_slots(slots_decode_payload)[0]
    assert decode.processing is True
    assert decode.phase == "decode"  # processing with decoded tokens
    assert (decode.decoded_tokens, decode.remaining_tokens) == (64, 448)
    assert (decode.context_tokens, decode.prompt_processed, decode.cached_tokens) == (
        576,
        512,
        128,
    )


def test_parse_slots_non_list_payload_returns_empty() -> None:
    assert parse_slots({"slots": []}) == []
    assert parse_slots(None) == []
    assert parse_slots("[]") == []
    assert parse_slots(7) == []


def test_parse_slots_skips_non_dict_items() -> None:
    states = parse_slots([{"id": 3}, "junk", 42, None, ["list"]])
    assert len(states) == 1
    assert states[0].id == 3


def test_parse_slots_missing_fields_become_none() -> None:
    state = parse_slots([{}])[0]
    assert state == SlotState(
        id=0,
        processing=False,
        phase="idle",
        task_id=None,
        context_tokens=None,
        prompt_processed=None,
        cached_tokens=None,
        decoded_tokens=None,
        remaining_tokens=None,
        ctx_size=None,
    )


def test_parse_slots_non_numeric_and_bool_values_become_none() -> None:
    raw = {
        "id": True,  # booleans are excluded from numeric coercion → index fallback
        "id_task": "seven",
        "is_processing": "yes",  # not JSON true → not processing
        "n_prompt_tokens": {"tokens": 5},
        "n_prompt_tokens_processed": [1, 2],
        "n_prompt_tokens_cache": "12",
        "n_ctx": None,
        "next_token": [{"n_decoded": False, "n_remain": "x"}],
    }
    state = parse_slots([raw])[0]
    assert state.id == 0
    assert state.processing is False
    assert state.phase == "idle"
    assert state.task_id is None
    assert state.context_tokens is None
    assert state.prompt_processed is None
    assert state.cached_tokens is None
    assert state.decoded_tokens is None
    assert state.remaining_tokens is None
    assert state.ctx_size is None


def test_parse_slots_id_falls_back_to_index() -> None:
    states = parse_slots([{"id": 5}, {}, {}])
    assert [state.id for state in states] == [5, 1, 2]


def test_parse_slots_malformed_next_token_becomes_none() -> None:
    states = parse_slots(
        [
            {"is_processing": True, "next_token": []},
            {"is_processing": True, "next_token": "not-a-list"},
            {"is_processing": True},
        ]
    )
    assert len(states) == 3
    for state in states:
        assert state.decoded_tokens is None
        assert state.remaining_tokens is None
        assert state.phase == "prefill"  # processing without decoded tokens


# --- aggregate phase ----------------------------------------------------------


def test_aggregate_phase_precedence(
    slots_idle_payload: list[dict[str, Any]],
    slots_prefill_payload: list[dict[str, Any]],
    slots_decode_payload: list[dict[str, Any]],
) -> None:
    idle = parse_slots(slots_idle_payload)[0]
    prefill = parse_slots(slots_prefill_payload)[0]
    decode = parse_slots(slots_decode_payload)[0]
    assert _aggregate_phase(()) is None  # no slot objects parsed
    assert _aggregate_phase((idle,)) == "idle"
    assert _aggregate_phase((idle, prefill)) == "prefill"
    assert _aggregate_phase((idle, prefill, decode)) == "decode"
    assert _aggregate_phase((decode, idle)) == "decode"


def test_empty_payload_reads_with_none_phase(slots_empty_payload: list[dict[str, Any]]) -> None:
    opener = FakeOpener([json.dumps(slots_empty_payload)])
    state = SlotsClient(opener=opener, clock=FakeClock(1000.0)).read(SERVER, NOW)
    assert state is not None
    assert state.slots == ()
    assert state.busy_slots == 0
    assert state.phase is None
    assert state.tokens_per_second is None


# --- SlotsClient: deltas, edges, summaries ------------------------------------


def test_first_poll_confirms_busy_and_phase_without_rates() -> None:
    opener = FakeOpener(
        [_slots_json(task_id=7, processing=True, decoded=64, context=576, prompt_processed=512)]
    )
    state = SlotsClient(opener=opener, clock=FakeClock(1000.0)).read(SERVER, NOW)
    assert state is not None
    assert state.busy_slots == 1
    assert state.phase == "decode"
    assert state.tokens_per_second is None  # no interval yet
    assert state.predicted_tokens_delta is None
    assert state.prompt_tokens_per_second is None
    assert state.prompt_tokens_delta is None
    assert state.cached_tokens_delta is None


def test_deltas_only_between_same_task_polls() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(
                task_id=7,
                processing=True,
                decoded=100,
                remaining=412,
                context=612,
                prompt_processed=512,
                cached=128,
            ),
            _slots_json(
                task_id=7,
                processing=True,
                decoded=150,
                remaining=362,
                context=662,
                prompt_processed=512,
                cached=131,
            ),
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1002.0
    state = client.read(SERVER, NOW)
    assert state is not None
    assert state.predicted_tokens_delta == 50
    assert state.prompt_tokens_delta == 0  # prompt processing frozen during decode
    assert state.cached_tokens_delta == 3
    assert state.tokens_per_second == 25.0  # 50 tokens over 2 s
    assert state.prompt_tokens_per_second == 0.0


def test_negative_delta_yields_none() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(task_id=7, processing=True, decoded=150, context=662, prompt_processed=512),
            # Same task, but the decode counters moved backwards (server-side reset).
            _slots_json(task_id=7, processing=True, decoded=100, context=612, prompt_processed=512),
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1002.0
    state = client.read(SERVER, NOW)
    assert state is not None
    assert state.predicted_tokens_delta is None  # never a garbage negative delta
    assert state.tokens_per_second is None


def test_busy_to_idle_edge_emits_request_summary(
    slots_completion_edge_pair: tuple[list[dict[str, Any]], list[dict[str, Any]]],
) -> None:
    busy, idle = slots_completion_edge_pair
    clock = FakeClock(1000.0)
    opener = FakeOpener([json.dumps(busy), json.dumps(idle)])
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1005.0
    state = client.read(SERVER, NOW)
    assert state is not None
    assert state.busy_slots == 0
    assert state.phase == "idle"
    assert len(state.completed_requests) == 1
    summary = state.completed_requests[0]
    assert summary.timestamp == NOW
    assert summary.slot == 0
    assert summary.task_id == 7
    assert summary.decoded_tokens == 64  # from the last BUSY poll (idle resets counters)
    assert summary.cached_tokens == 128
    assert summary.prompt_tokens == 512  # 576 - 64: approximate prompt size
    assert summary.duration_seconds == 5.0  # lower bound: first→last busy observation
    assert summary.tokens_per_second == 12.8  # 64 / 5.0
    # The idle poll's reset counters yield no deltas (negative deltas are dropped).
    assert state.predicted_tokens_delta is None
    assert state.tokens_per_second is None


def test_prompt_approximation_clamps_at_zero() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(task_id=5, processing=True, decoded=100, context=50),
            _slots_json(task_id=5),  # idle, same task
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1001.0
    state = client.read(SERVER, NOW)
    assert state is not None
    summary = state.completed_requests[0]
    assert summary.prompt_tokens == 0  # 50 - 100 clamped, never negative


def test_task_replacement_edge_finalizes_previous_task(
    slots_task_reset_pair: tuple[list[dict[str, Any]], list[dict[str, Any]]],
) -> None:
    busy_a, busy_b = slots_task_reset_pair
    clock = FakeClock(1000.0)
    opener = FakeOpener([json.dumps(busy_a), json.dumps(busy_b)])
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1002.0
    state = client.read(SERVER, NOW)
    assert state is not None
    assert state.busy_slots == 1
    # Different tasks between polls: no valid deltas against the replaced task.
    assert state.predicted_tokens_delta is None
    assert state.prompt_tokens_delta is None
    assert state.cached_tokens_delta is None
    assert len(state.completed_requests) == 1
    summary = state.completed_requests[0]
    assert summary.task_id == 7  # the REPLACED task is finalized
    assert summary.slot == 0
    assert summary.decoded_tokens == 64
    assert summary.cached_tokens == 128
    assert summary.prompt_tokens == 512  # 576 - 64
    assert summary.duration_seconds == 2.0
    assert summary.tokens_per_second == 32.0  # 64 / 2.0
    assert summary.observed_from_start is False  # replaced a busy task, never saw idle


def test_summary_prefill_window_and_observed_from_start_true() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(),  # t=1000: idle — the poll right before the task starts
            _slots_json(task_id=9, processing=True, context=100, prompt_processed=100),  # t=1001
            _slots_json(task_id=9, processing=True, context=300, prompt_processed=300),  # t=1002
            _slots_json(
                task_id=9, processing=True, decoded=50, context=350, prompt_processed=300
            ),  # t=1003
            _slots_json(task_id=9),  # t=1004: idle, same task
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1001.0
    client.read(SERVER, NOW)
    clock.now = 1002.0
    client.read(SERVER, NOW)
    clock.now = 1003.0
    client.read(SERVER, NOW)
    clock.now = 1004.0
    state = client.read(SERVER, NOW)
    assert state is not None
    assert len(state.completed_requests) == 1
    summary = state.completed_requests[0]
    assert summary.observed_from_start is True  # slot seen idle immediately before
    assert summary.duration_seconds == 3.0  # t=1001 → t=1004 (lower bound)
    assert summary.decoded_tokens == 50
    assert summary.tokens_per_second == 50 / 3.0
    assert summary.prefill_seconds == 1.0  # first busy poll → last growth poll
    assert summary.prefill_tokens_per_second == 350.0  # context at last busy poll / window
    assert summary.prompt_tokens == 300  # 350 - 50


def test_observed_from_start_false_when_daemon_starts_mid_request() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(task_id=5, processing=True, decoded=100, context=612, prompt_processed=512),
            _slots_json(task_id=5),  # idle, same task
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)  # first poll ever: the task is already busy
    clock.now = 1002.0
    state = client.read(SERVER, NOW)
    assert state is not None
    summary = state.completed_requests[0]
    assert summary.observed_from_start is False


def test_vanished_slot_forgotten_without_summary() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(task_id=3, processing=True, decoded=10),  # slot 0 busy
            "[]",  # the slot vanishes from the payload
            _slots_json(task_id=3, processing=True, decoded=60),  # slot returns
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    clock.now = 1001.0
    middle = client.read(SERVER, NOW)
    assert middle is not None
    assert middle.completed_requests == ()  # no completion evidence → no summary
    assert middle.busy_slots == 0
    clock.now = 1003.0
    back = client.read(SERVER, NOW)
    assert back is not None
    assert back.busy_slots == 1
    assert back.predicted_tokens_delta is None  # memory was wiped: no delta across the gap
    assert back.completed_requests == ()


# --- SlotsClient: failures, clock, timeout ------------------------------------


def test_fetch_failure_preserves_state_and_spans_the_gap() -> None:
    clock = FakeClock(1000.0)
    opener = FakeOpener(
        [
            _slots_json(
                task_id=7,
                processing=True,
                decoded=100,
                context=612,
                prompt_processed=512,
                cached=128,
            ),
            URLError("connection refused"),
            _slots_json(
                task_id=7,
                processing=True,
                decoded=250,
                context=762,
                prompt_processed=512,
                cached=130,
            ),
        ]
    )
    client = SlotsClient(opener=opener, clock=clock)
    client.read(SERVER, NOW)
    assert client._last_wall == 1000.0
    memory_after_first = client._slots
    clock.now = 1001.0
    assert client.read(SERVER, NOW) is None
    assert client._last_wall == 1000.0  # a failed read never stamps the clock
    assert client._slots is memory_after_first  # prior slot memory untouched
    clock.now = 1003.0
    state = client.read(SERVER, NOW)
    assert state is not None
    # The rate spans the failure gap: 150 tokens over 3 s of wall (not 2 s).
    assert state.predicted_tokens_delta == 150
    assert state.cached_tokens_delta == 2
    assert state.tokens_per_second == 50.0


def test_timeout_forwarded_to_opener(slots_empty_payload: list[dict[str, Any]]) -> None:
    opener = FakeOpener([json.dumps(slots_empty_payload)])
    client = SlotsClient(opener=opener, timeout=0.75, clock=FakeClock(1000.0))
    state = client.read("http://localhost:8080/some/path", NOW)
    assert state is not None
    # The URL path component is dropped: the opener hits the server root's /slots.
    assert opener.calls == [("http://localhost:8080/slots", 0.75)]


def test_read_never_raises() -> None:
    assert SlotsClient(opener=FakeOpener([URLError("down")])).read(SERVER, NOW) is None
    assert SlotsClient(opener=FakeOpener(["not json"])).read(SERVER, NOW) is None
    assert SlotsClient(opener=FakeOpener(['{"error": "busy"}'])).read(SERVER, NOW) is None
    assert SlotsClient(opener=FakeOpener(["null"])).read(SERVER, NOW) is None


def test_read_never_raises_on_response_read_failure() -> None:
    class BrokenResponse:
        def read(self) -> bytes:
            raise OSError("socket died")

    def opener(url: str, *, timeout: float) -> BrokenResponse:
        return BrokenResponse()

    assert SlotsClient(opener=opener).read(SERVER, NOW) is None


# --- fetch_model_name ----------------------------------------------------------


def test_fetch_model_name_happy_path_drops_url_path() -> None:
    opener = FakeOpener([b'{"data": [{"id": "/models/Qwen4-35B.gguf"}]}'])
    assert fetch_model_name("http://localhost:8080/metrics", opener=opener) == "Qwen4-35B.gguf"
    # The path is dropped: the opener hits the server root's /v1/models.
    assert opener.calls == [("http://localhost:8080/v1/models", 2.0)]


def test_fetch_model_name_slash_free_id_returned_as_is() -> None:
    opener = FakeOpener(['{"data": [{"id": "qwen4-35b"}]}'])
    assert fetch_model_name(SERVER, opener=opener) == "qwen4-35b"


def test_fetch_model_name_from_models_payload_fixture(models_payload: dict[str, Any]) -> None:
    opener = FakeOpener([json.dumps(models_payload)])
    assert fetch_model_name(SERVER, opener=opener) == "Qwen4-35B-UD-Q4_K_XL.gguf"


def test_fetch_model_name_accepts_str_body() -> None:
    class StrBodyResponse:
        def read(self) -> str:
            return '{"data": [{"id": "/models/Qwen4-35B.gguf"}]}'

    def opener(url: str, *, timeout: float) -> StrBodyResponse:
        return StrBodyResponse()

    assert fetch_model_name(SERVER, opener=opener) == "Qwen4-35B.gguf"


def test_fetch_model_name_malformed_json_returns_none() -> None:
    assert fetch_model_name(SERVER, opener=FakeOpener(["not json at all"])) is None


def test_fetch_model_name_empty_data_list_returns_none() -> None:
    assert fetch_model_name(SERVER, opener=FakeOpener(['{"data": []}'])) is None


def test_fetch_model_name_data_not_a_list_returns_none() -> None:
    assert fetch_model_name(SERVER, opener=FakeOpener(['{"data": {"0": {"id": "x"}}}'])) is None


def test_fetch_model_name_payload_not_a_dict_returns_none() -> None:
    assert fetch_model_name(SERVER, opener=FakeOpener(['[{"id": "x"}]'])) is None


def test_fetch_model_name_missing_nonstring_or_empty_id_returns_none() -> None:
    for body in ('{"data": [{}]}', '{"data": [{"id": 42}]}', '{"data": [{"id": ""}]}'):
        assert fetch_model_name(SERVER, opener=FakeOpener([body])) is None


def test_fetch_model_name_first_entry_not_a_dict_returns_none() -> None:
    opener = FakeOpener(['{"data": ["not-a-dict"]}'])
    assert fetch_model_name(SERVER, opener=opener) is None


def test_fetch_model_name_opener_error_returns_none() -> None:
    assert fetch_model_name(SERVER, opener=FakeOpener([URLError("connection refused")])) is None


def test_fetch_model_name_unusable_url_returns_none() -> None:
    # No scheme/netloc: the derivation is unusable and the opener is never called.
    opener = FakeOpener([])
    assert fetch_model_name("not a url", opener=opener) is None
    assert opener.calls == []
    # A malformed IPv6 host is swallowed too.
    assert fetch_model_name("http://[::1", opener=FakeOpener([])) is None


# --- fetch_server_info ---------------------------------------------------------


def test_fetch_server_info_passthrough(props_payload: dict[str, Any]) -> None:
    opener = FakeOpener([json.dumps(props_payload)])
    assert fetch_server_info(SERVER, opener=opener) == props_payload
    assert opener.calls == [("http://localhost:8080/props", 2.0)]


def test_fetch_server_info_non_dict_returns_none() -> None:
    assert fetch_server_info(SERVER, opener=FakeOpener(["[]"])) is None


def test_fetch_server_info_errors_return_none() -> None:
    assert fetch_server_info(SERVER, opener=FakeOpener([URLError("connection refused")])) is None
    assert fetch_server_info(SERVER, opener=FakeOpener(["not json"])) is None


def test_fetch_server_info_unusable_url_returns_none() -> None:
    opener = FakeOpener([])
    assert fetch_server_info("not a url", opener=opener) is None
    assert opener.calls == []
