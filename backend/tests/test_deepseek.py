"""The DeepSeek adapter, tested against a fake DeepSeek on localhost: no key, no internet."""

import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

import pytest

from gmap.adapters.deepseek import DeepSeekModel
from gmap.domain.exceptions.agent_exceptions import ModelRefused, ModelUnavailable, Superseded
from gmap.domain.model.run import Failure
from gmap.domain.model.tool import ToolSpec

KEY = "sk-test-key-123"
MESSAGES = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]


class Seen(NamedTuple):
    headers: dict[str, str]
    body: dict[str, Any]


def completion(
    content: str = "Hello!", finish: str = "stop", reasoning: str | None = "Greeting."
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": 1_000,
            "completion_tokens": 60,
            "total_tokens": 1_060,
            "prompt_cache_hit_tokens": 640,
            "prompt_cache_miss_tokens": 360,
            "completion_tokens_details": {"reasoning_tokens": 45},
        },
    }


def as_chunks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The same answer the way DeepSeek streams it: the thinking, then the text, in small pieces.
    The last piece has no text, only the finish reason and the token counts."""
    if "choices" not in payload:  # an error in the middle of a stream
        return [payload]
    choice = payload["choices"][0]
    message = choice["message"]
    deltas: list[dict[str, Any]] = [{"role": "assistant", "content": ""}]
    for field in ("reasoning_content", "content"):
        whole = message.get(field) or ""
        deltas += [{field: whole[i : i + 4]} for i in range(0, len(whole), 4)]
    for index, call in enumerate(message.get("tool_calls", [])):
        function = {"name": call["name"], "arguments": ""}
        start = {"index": index, "id": call["id"], "type": "function", "function": function}
        deltas.append({"tool_calls": [start]})
        written = call["arguments"]
        for i in range(0, len(written), 4):
            piece = {"index": index, "function": {"arguments": written[i : i + 4]}}
            deltas.append({"tool_calls": [piece]})
    base = {"id": "cmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    chunks: list[dict[str, Any]] = [
        {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}], "usage": None}
        for delta in deltas
    ]
    last = {"index": 0, "delta": {"content": ""}, "finish_reason": choice["finish_reason"]}
    chunks.append({**base, "choices": [last], "usage": payload["usage"]})
    return chunks


class Fake:
    """A DeepSeek stand-in. Queue (status, body) answers; `seen` records what arrived."""

    def __init__(self) -> None:
        self.answers: list[tuple[int, dict[str, Any]]] = []
        self.seen: list[Seen] = []
        self.delay = 0.0  # before anything is sent
        self.piece_delay = 0.0  # after each piece of an answer
        self.cut_after: int | None = None  # drop the connection after this many pieces
        self.stall_after: int | None = None  # fall silent after this many pieces
        self.hung_up = threading.Event()  # set once the client has closed the connection on us
        self.on_request: Callable[[], None] | None = None  # runs while a request is being served
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.seen.append(Seen({k.lower(): v for k, v in self.headers.items()}, body))
                if fake.on_request:
                    fake.on_request()
                time.sleep(fake.delay)
                status, payload = fake.answers.pop(0)
                if status == 200:
                    self.stream(payload)
                    return
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:  # the client gave up waiting
                    pass

            def stream(self, payload: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    for number, chunk in enumerate(as_chunks(payload)[: fake.cut_after]):
                        if number == fake.stall_after:
                            time.sleep(1.0)
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                        time.sleep(fake.piece_delay)
                    if fake.cut_after is None:
                        self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    fake.hung_up.set()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def deepseek(monkeypatch):
    fake = Fake()
    monkeypatch.setattr("gmap.adapters.deepseek.BASE_URL", fake.url)
    yield fake
    fake.server.shutdown()


def model(key: str = KEY) -> DeepSeekModel:
    return DeepSeekModel(lambda: key, "deepseek-flash")


def test_it_sends_the_key_the_model_the_messages_and_the_output_limit(deepseek):
    deepseek.answers = [(200, completion())]
    model().complete(MESSAGES, max_tokens=32_000)

    sent = deepseek.seen[0]
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert sent.body["model"] == "deepseek-flash"
    assert sent.body["messages"] == MESSAGES
    assert sent.body["max_tokens"] == 32_000
    assert sent.body["stream"] is True
    assert sent.body["stream_options"] == {"include_usage": True}  # or no token counts arrive
    assert "tools" not in sent.body  # none were offered
    assert "tool_choice" not in sent.body


def test_it_returns_the_answer_the_thinking_and_the_token_counts(deepseek):
    deepseek.answers = [(200, completion("Hello!", reasoning="Greeting."))]
    reply = model().complete(MESSAGES, max_tokens=100)

    assert reply["text"] == "Hello!"
    assert reply["reasoning"] == "Greeting."
    assert reply["finish_reason"] == "stop"
    assert reply["usage"] == {
        "prompt_tokens": 1_000,
        "cache_hit_tokens": 640,
        "completion_tokens": 60,
        "reasoning_tokens": 45,
    }


def test_a_reply_without_thinking_or_cache_figures_still_parses(deepseek):
    body = completion(reasoning=None)
    del body["usage"]["prompt_cache_hit_tokens"]
    del body["usage"]["completion_tokens_details"]
    deepseek.answers = [(200, body)]
    reply = model().complete(MESSAGES, max_tokens=100)

    assert reply["reasoning"] == ""
    assert reply["usage"]["cache_hit_tokens"] == 0
    assert reply["usage"]["reasoning_tokens"] == 0


def test_a_reply_cut_off_by_the_output_limit_says_so(deepseek):
    deepseek.answers = [(200, completion("Half an ans", finish="length"))]
    assert model().complete(MESSAGES, max_tokens=5)["finish_reason"] == "length"


def test_the_key_is_fetched_when_the_call_is_made_not_when_the_model_is_built(deepseek):
    deepseek.answers = [(200, completion())]
    fetched: list[int] = []

    def load_key() -> str:
        fetched.append(1)
        return KEY

    adapter = DeepSeekModel(load_key, "deepseek-flash")
    assert fetched == []
    adapter.complete(MESSAGES, max_tokens=10)
    assert fetched == [1]


def test_no_saved_key_is_a_refusal_before_any_request_is_made(deepseek):
    def load_key() -> str:
        raise LookupError("no deepseek key saved")

    with pytest.raises(ModelRefused) as refused:
        DeepSeekModel(load_key, "deepseek-flash").complete(MESSAGES, max_tokens=10)
    assert refused.value.code == Failure.NO_KEY
    assert deepseek.seen == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, Failure.BAD_KEY),
        (402, Failure.NO_BALANCE),
        (400, Failure.MODEL_REFUSED),
        (422, Failure.MODEL_REFUSED),
        (403, Failure.MODEL_REFUSED),
    ],
)
def test_errors_that_asking_again_cannot_fix_are_refusals(deepseek, status, code):
    deepseek.answers = [(status, {"error": {"message": "nope", "type": "x"}})]
    with pytest.raises(ModelRefused) as refused:
        model().complete(MESSAGES, max_tokens=10)
    assert refused.value.code == code


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_busy_or_broken_servers_are_worth_another_try(deepseek, status):
    deepseek.answers = [(status, {"error": {"message": "busy", "type": "x"}})]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)
    assert len(deepseek.seen) == 1  # the adapter itself does not retry: the step does


def fails_for_good() -> ModelRefused:
    """Ask once, expecting a failure that must not be tried again: the text was paid for."""
    with pytest.raises(ModelRefused) as refused:
        model().complete(MESSAGES, max_tokens=100)
    assert refused.value.code == Failure.MODEL_UNAVAILABLE
    assert refused.value.__context__ is None
    return refused.value


@pytest.mark.parametrize("finish", ["insufficient_system_resource", "aborted"])
def test_a_server_that_stopped_mid_answer_is_not_asked_again(deepseek, finish):
    deepseek.answers = [(200, completion("Half an ans", finish=finish))]
    fails_for_good()


@pytest.mark.parametrize("finish", ["insufficient_system_resource", "aborted"])
def test_a_server_that_stopped_before_writing_is_worth_another_try(deepseek, finish):
    deepseek.answers = [(200, completion("", finish=finish, reasoning=None))]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)


def test_nobody_listening_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.BASE_URL", "http://127.0.0.1:9")
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)


def test_a_server_that_does_not_answer_in_time_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.SILENCE_SECONDS", 0.3)
    deepseek.delay = 1.0
    deepseek.answers = [(200, completion())]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)


def test_what_the_vendor_said_is_not_carried_into_our_errors(deepseek):
    # Even if a vendor echoed the key in an error body, it must not travel in what we raise.
    deepseek.answers = [(401, {"error": {"message": f"bad key {KEY}", "type": "auth"}})]
    with pytest.raises(ModelRefused) as refused:
        model().complete(MESSAGES, max_tokens=10)
    assert KEY not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None


LONG = "word " * 200


def test_a_long_answer_is_put_together_exactly_from_its_pieces(deepseek):
    text = "从前有一座灯塔。\n\n" * 50
    deepseek.answers = [(200, completion(text, reasoning="想一想" * 20))]
    reply = model().complete(MESSAGES, max_tokens=100)
    assert reply["text"] == text
    assert reply["reasoning"] == "想一想" * 20


def test_once_the_answer_is_not_wanted_any_more_it_hangs_up_on_the_model(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.CHECK_SECONDS", 0)
    deepseek.piece_delay = 0.01
    deepseek.answers = [(200, completion(LONG))]
    wanted = [True, True, False]

    with pytest.raises(Superseded):
        model().complete(MESSAGES, max_tokens=100, still_wanted=lambda: wanted.pop(0))

    assert wanted == []  # it stopped at the first no
    assert deepseek.hung_up.wait(3)  # DeepSeek sees the connection close: it need not go on


def test_an_answer_that_is_still_wanted_arrives_in_full(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.CHECK_SECONDS", 0)
    asked: list[int] = []

    def still_wanted() -> bool:
        asked.append(1)
        return True

    deepseek.answers = [(200, completion(LONG))]
    reply = model().complete(MESSAGES, max_tokens=100, still_wanted=still_wanted)
    assert reply["text"] == LONG
    assert asked


def test_it_does_not_ask_at_every_piece(deepseek):
    asked: list[int] = []

    def still_wanted() -> bool:
        asked.append(1)
        return True

    deepseek.answers = [(200, completion(LONG))]  # 250 pieces, all within the first two seconds
    model().complete(MESSAGES, max_tokens=100, still_wanted=still_wanted)
    assert len(asked) <= 1


def test_an_answer_that_takes_too_long_is_given_up_and_not_tried_again(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.TOTAL_SECONDS", 0.1)
    deepseek.piece_delay = 0.02
    deepseek.answers = [(200, completion(LONG))]
    with pytest.raises(ModelRefused) as refused:
        model().complete(MESSAGES, max_tokens=100)
    assert refused.value.code == Failure.REPLY_TOO_LONG
    assert deepseek.hung_up.wait(3)


def test_a_model_that_wrote_nothing_in_all_that_time_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.TOTAL_SECONDS", 0.1)
    deepseek.delay = 0.2
    deepseek.answers = [(200, completion())]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=100)


def test_a_connection_lost_after_text_arrived_is_not_tried_again(deepseek):
    deepseek.cut_after = 3  # part of the thinking: it is billed like the rest of the answer
    deepseek.answers = [(200, completion(LONG))]
    fails_for_good()


def test_a_model_that_falls_silent_after_text_arrived_is_not_asked_again(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.SILENCE_SECONDS", 0.2)
    deepseek.stall_after = 3
    deepseek.answers = [(200, completion())]
    fails_for_good()


def test_a_connection_lost_before_any_text_is_worth_another_try(deepseek):
    deepseek.cut_after = 1  # only the opening piece, which carries no text
    deepseek.answers = [(200, completion(LONG))]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=100)


def test_a_model_that_falls_silent_before_writing_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.SILENCE_SECONDS", 0.2)
    deepseek.piece_delay = 0.6
    deepseek.answers = [(200, completion())]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=100)


def test_an_error_before_any_text_is_worth_another_try_and_is_not_carried_along(deepseek):
    deepseek.answers = [(200, {"error": {"message": f"broke on {KEY}", "type": "x"}})]
    with pytest.raises(ModelUnavailable) as unavailable:
        model().complete(MESSAGES, max_tokens=100)
    assert KEY not in str(unavailable.value)
    assert unavailable.value.__context__ is None


# --- tools -------------------------------------------------------------------------------

CLOCK = ToolSpec(name="get_time", description="The time.", parameters={"type": "object"})


def test_tools_are_offered_in_deepseeks_format(deepseek):
    deepseek.answers = [(200, completion()), (200, completion())]
    model().complete(MESSAGES, max_tokens=100, tools=[CLOCK])
    model().complete(MESSAGES, max_tokens=100, tools=[CLOCK], may_use_tools=False)

    offered = [{"type": "function", "function": dict(CLOCK)}]
    assert [seen.body["tools"] for seen in deepseek.seen] == [offered, offered]
    assert "tool_choice" not in deepseek.seen[0].body
    assert deepseek.seen[1].body["tool_choice"] == "none"


def test_calls_that_arrive_in_pieces_are_put_together_in_order(deepseek):
    calls = [
        {"id": "call_a", "name": "get_time", "arguments": '{"timezone": "Asia/Tokyo"}'},
        {"id": "call_b", "name": "get_time", "arguments": '{"timezone": "Australia/Sydney"}'},
    ]
    payload = completion("", finish="tool_calls")
    payload["choices"][0]["message"]["tool_calls"] = calls
    deepseek.answers = [(200, payload)]
    reply = model().complete(MESSAGES, max_tokens=100, tools=[CLOCK])

    assert reply.get("tool_calls") == calls
    assert (reply["text"], reply["finish_reason"]) == ("", "tool_calls")
    assert reply["reasoning"] == "Greeting."


def test_a_reply_without_calls_does_not_mention_them(deepseek):
    deepseek.answers = [(200, completion())]
    assert "tool_calls" not in model().complete(MESSAGES, max_tokens=100, tools=[CLOCK])


def test_calls_results_and_thinking_go_back_in_deepseeks_words(deepseek):
    call = {"id": "call_a", "name": "get_time", "arguments": '{"timezone":  "Asia/Tokyo"}'}
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "an old reply"},
        {"role": "assistant", "content": "", "reasoning": "look it up", "tool_calls": [call]},
        {"role": "tool", "call_id": "call_a", "content": "09:30", "is_error": False},
        {"role": "tool", "call_id": "call_b", "content": "No such zone.", "is_error": True},
    ]
    deepseek.answers = [(200, completion())]
    model().complete(messages, max_tokens=100, tools=[CLOCK])

    function = {"name": "get_time", "arguments": call["arguments"]}  # not a character changed
    assert deepseek.seen[0].body["messages"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "an old reply", "reasoning_content": ""},
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "look it up",
            "tool_calls": [{"id": "call_a", "type": "function", "function": function}],
        },
        {"role": "tool", "tool_call_id": "call_a", "content": "09:30"},
        {"role": "tool", "tool_call_id": "call_b", "content": "Error: No such zone."},
    ]


def test_a_connection_lost_after_part_of_a_tool_call_arrived_is_not_tried_again(deepseek):
    call = {"id": "call_a", "name": "get_time", "arguments": '{"timezone": "Asia/Tokyo"}'}
    payload = completion("", finish="tool_calls", reasoning=None)
    payload["choices"][0]["message"]["tool_calls"] = [call]
    deepseek.cut_after = 3  # the opening piece, the call's name and a bit of its arguments
    deepseek.answers = [(200, payload)]
    fails_for_good()
