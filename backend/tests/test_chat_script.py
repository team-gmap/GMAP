"""scripts/chat.py talking to a fake API on localhost: the waiting and printing, no AWS."""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

spec = importlib.util.spec_from_file_location(
    "chat_script", Path(__file__).resolve().parent.parent / "scripts" / "chat.py"
)
assert spec and spec.loader
chat_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chat_script)


class FakeApi:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[tuple[int, Any]]] = {}
        self.seen: list[tuple[str, str, dict[str, str], Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                queue = outer.routes[(self.command, self.path)]
                status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def api(self, token: str | None = "tok") -> Any:
        return chat_script.Api(f"http://127.0.0.1:{self.server.server_port}", token)


@pytest.fixture
def fake():
    api = FakeApi()
    yield api
    api.server.shutdown()


def test_converse_waits_for_the_run_then_returns_the_answer(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 3})],
        ("GET", "/v1/runs/r-1"): [
            (200, {"status": "running"}),
            (200, {"status": "running"}),
            (200, {"status": "done", "reply_seq": 4}),
        ],
        ("GET", "/v1/chats/c-1/messages?after=3&limit=1"): [
            (200, {"messages": [{"seq": 4, "role": "assistant", "content": "pong"}]})
        ],
    }
    slept: list[float] = []
    said: list[str] = []
    answer, chat_id = chat_script.converse(
        fake.api(), "c-1", "ping", said.append, sleep=slept.append
    )

    assert (answer, chat_id) == ("pong", "c-1")
    assert slept == [2, 2]  # waited twice, polling every two seconds
    assert said == []
    sent = fake.seen[0]
    assert sent[3] == {"prompt": "ping", "chat_id": "c-1"}
    assert sent[2]["Authorization"] == "tok"


def test_a_first_message_starts_a_chat_and_says_which(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-new", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [(200, {"status": "done", "reply_seq": 2})],
        ("GET", "/v1/chats/c-new/messages?after=1&limit=1"): [
            (200, {"messages": [{"seq": 2, "role": "assistant", "content": "hi"}]})
        ],
    }
    answer, chat_id = chat_script.converse(fake.api(), None, "hello", lambda m: None)

    assert (answer, chat_id) == ("hi", "c-new")
    assert fake.seen[0][3] == {"prompt": "hello"}  # no chat_id sent


def test_converse_can_interrupt_a_run_that_is_still_going(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [
            (202, {"run_id": "r-2", "chat_id": "c-1", "seq": 3, "interrupted_run_id": "r-1"})
        ],
        ("GET", "/v1/runs/r-2"): [(200, {"status": "done", "reply_seq": 4})],
        ("GET", "/v1/chats/c-1/messages?after=3&limit=1"): [
            (200, {"messages": [{"seq": 4, "role": "assistant", "content": "Sydney"}]})
        ],
    }
    said: list[str] = []
    answer, _ = chat_script.converse(
        fake.api(), "c-1", "make it Sydney", said.append, interrupt=True
    )

    assert answer == "Sydney"
    assert fake.seen[0][3] == {"prompt": "make it Sydney", "chat_id": "c-1", "interrupt": True}
    assert any("r-1" in line and "interrupted" in line for line in said)


def test_converse_reports_why_a_run_failed(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [
            (
                200,
                {
                    "status": "failed",
                    "error": "no_balance",
                    "message": "Your DeepSeek account has no balance left.",
                },
            )
        ],
    }
    said: list[str] = []
    result = chat_script.converse(fake.api(), "c-1", "hi", said.append, sleep=lambda s: None)
    assert result == (None, "c-1")
    assert "no_balance" in said[0] and "no balance left" in said[0]


def test_converse_says_when_a_newer_message_took_over_the_run(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [
            (200, {"status": "interrupted", "interrupted_by": "r-2", "message": "A newer message"})
        ],
    }
    said: list[str] = []
    result = chat_script.converse(fake.api(), "c-1", "hi", said.append, sleep=lambda s: None)
    assert result == (None, "c-1")
    assert "interrupted" in said[0] and "r-2" in said[0]


def test_converse_reports_a_refusal_to_start(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [
            (409, {"code": "NO_KEY", "detail": "Add your key.", "title": "Conflict", "status": 409})
        ]
    }
    said: list[str] = []
    assert chat_script.converse(fake.api(), "c-1", "hi", said.append) == (None, "c-1")
    assert said == ["! 409 NO_KEY: Add your key."]


def test_converse_gives_up_after_the_wait_limit(fake, monkeypatch):
    monkeypatch.setattr(chat_script, "WAIT_SECONDS", 6)
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [(200, {"status": "running"})],
    }
    said: list[str] = []
    chat_script.converse(fake.api(), "c-1", "hi", said.append, sleep=lambda s: None)
    assert "still running" in said[0]


def test_what_is_remembered_is_listed_and_can_be_forgotten(fake):
    fake.routes = {
        ("GET", "/v1/memory"): [
            (200, {"memories": [{"memory_id": "m-1", "kind": "fact", "text": "Is vegetarian"}]})
        ],
        ("DELETE", "/v1/memory/m-1"): [(204, None)],
    }
    lines: list[str] = []
    chat_script.show_memory(fake.api(), lines.append)
    assert lines == ["m-1  [fact]  Is vegetarian"]
    assert chat_script.forget(fake.api(), "m-1", lines.append) == 0


def test_the_answer_is_found_however_many_tool_replies_come_before_it(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [(200, {"status": "done", "reply_seq": 12})],
        ("GET", "/v1/chats/c-1/messages?after=11&limit=1"): [
            (200, {"messages": [{"seq": 12, "role": "assistant", "content": "09:30"}]})
        ],
    }
    answer, _ = chat_script.converse(fake.api(), "c-1", "what time is it?", lambda m: None)
    assert answer == "09:30"


def test_history_shows_which_tools_were_used(fake):
    asked = {"seq": 2, "role": "assistant", "content": "", "tools_used": ["get_current_time"]}
    page = {"messages": [asked], "has_more": False, "summarised_up_to": 0}
    fake.routes = {("GET", "/v1/chats/c-1/messages?after=0&limit=200"): [(200, page)]}
    lines: list[str] = []
    chat_script.history(fake.api(), "c-1", lines.append)
    assert lines == ["[2] assistant  (used get_current_time): "]


def test_history_marks_what_was_summarised_for_the_model(fake):
    fake.routes = {
        ("GET", "/v1/chats/c-1/messages?after=0&limit=200"): [
            (
                200,
                {
                    "messages": [
                        {"seq": 1, "role": "user", "content": "old"},
                        {"seq": 2, "role": "assistant", "content": "older"},
                        {"seq": 3, "role": "user", "content": "new"},
                    ],
                    "has_more": False,
                    "summarised_up_to": 2,
                },
            )
        ]
    }
    lines: list[str] = []
    chat_script.history(fake.api(), "c-1", lines.append)
    assert lines == [
        "[1] user  (summarised for the model): old",
        "[2] assistant  (summarised for the model): older",
        "[3] user: new",
    ]


FILE = {"file_id": "f-1", "name": "预算.xlsx", "size": 5120, "created_at": "2027-01-01T03:00:00Z"}


def test_talking_lists_the_files_the_run_made(fake):
    fake.routes = {
        ("POST", "/v1/runs"): [(202, {"run_id": "r-1", "chat_id": "c-1", "seq": 1})],
        ("GET", "/v1/runs/r-1"): [(200, {"status": "done", "reply_seq": 4})],
        ("GET", "/v1/chats/c-1/messages?after=3&limit=1"): [
            (200, {"messages": [{"seq": 4, "role": "assistant", "content": "Done."}]})
        ],
        ("GET", "/v1/files?run_id=r-1"): [(200, {"files": [FILE]})],
    }
    lines: list[str] = []
    answer, _ = chat_script.converse(
        fake.api(), "c-1", "make a budget", lines.append, show_files=True
    )
    assert answer == "Done."
    assert lines == ["(file f-1: 预算.xlsx, 5,120 bytes. To save it: download f-1)"]


def test_files_are_listed_with_their_ids(fake):
    fake.routes = {("GET", "/v1/files"): [(200, {"files": [FILE]})]}
    lines: list[str] = []
    assert chat_script.show_files(fake.api(), lines.append) == 0
    assert lines == ["f-1  2027-01-01T03:00:00Z  预算.xlsx  (5,120 bytes)"]


def link_for(fake) -> None:
    fake.routes = {
        ("GET", "/v1/files/f-1/download"): [(200, {"url": "https://s3.invalid/x", "expires_in": 5})]
    }


@pytest.mark.parametrize(
    ("header", "saved_as"),
    [
        ("attachment; filename=\"file.xlsx\"; filename*=UTF-8''%E9%A2%84.xlsx", "预.xlsx"),
        ("attachment; filename*=UTF-8''..%2F..%2Fevil.xlsx", "evil.xlsx"),
        ("attachment; filename*=UTF-8''..", "f-1.xlsx"),
        (None, "f-1.xlsx"),
    ],
)
def test_a_download_is_saved_under_its_own_name_inside_the_folder(fake, tmp_path, header, saved_as):
    link_for(fake)
    folder = tmp_path / "here"
    folder.mkdir()
    lines: list[str] = []
    code = chat_script.download(
        fake.api(), "f-1", folder, lines.append, fetch=lambda url: (b"xlsx", header)
    )
    assert code == 0
    assert (folder / saved_as).read_bytes() == b"xlsx"
    assert list(tmp_path.rglob("*.xlsx")) == [folder / saved_as]


def test_a_download_does_not_write_over_a_file_that_is_there(fake, tmp_path):
    link_for(fake)
    (tmp_path / "f-1.xlsx").write_bytes(b"mine")
    lines: list[str] = []
    code = chat_script.download(
        fake.api(), "f-1", tmp_path, lines.append, fetch=lambda url: (b"new", None)
    )
    assert code == 1
    assert (tmp_path / "f-1.xlsx").read_bytes() == b"mine"
    assert "already" in lines[0]


def test_a_download_of_a_file_that_is_not_there_says_so(fake, tmp_path):
    fake.routes = {("GET", "/v1/files/f-9/download"): [(404, {"code": "NOT_FOUND"})]}
    lines: list[str] = []
    assert chat_script.download(fake.api(), "f-9", tmp_path, lines.append) == 1
    assert "NOT_FOUND" in lines[0]
