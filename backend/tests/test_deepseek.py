"""The DeepSeek adapter, tested against a fake DeepSeek on localhost: no key, no internet."""

import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

import pytest

from gmap.adapters.deepseek import DeepSeekModel
from gmap.domain.run import Failure
from gmap.ports.agent_ports import ModelRefused, ModelUnavailable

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


class Fake:
    """A DeepSeek stand-in. Queue (status, body) answers; `seen` records what arrived."""

    def __init__(self) -> None:
        self.answers: list[tuple[int, dict[str, Any]]] = []
        self.seen: list[Seen] = []
        self.delay = 0.0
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
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:  # the client gave up waiting
                    pass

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
    assert "tools" not in sent.body  # no tools in this phase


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


def test_a_server_that_ran_out_of_capacity_mid_answer_is_worth_another_try(deepseek):
    deepseek.answers = [(200, completion("", finish="insufficient_system_resource"))]
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)


def test_nobody_listening_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.BASE_URL", "http://127.0.0.1:9")
    with pytest.raises(ModelUnavailable):
        model().complete(MESSAGES, max_tokens=10)


def test_a_server_that_does_not_answer_in_time_is_worth_another_try(deepseek, monkeypatch):
    monkeypatch.setattr("gmap.adapters.deepseek.TIMEOUT_SECONDS", 0.3)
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
