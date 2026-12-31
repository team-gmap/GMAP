"""The request handlers, with the chat store, the key vault and the run launcher faked."""

import json
import logging
from typing import Any

import pytest

from gmap.domain.exceptions.chat_exceptions import ChatBusy, ChatNotFound
from gmap.domain.model.chat import Chat, Message, MessagePage, RunStatus
from gmap.domain.model.ids import new_id
from gmap.domain.model.memory import Memory, memory_id_for
from gmap.domain.model.tool import ToolCall
from gmap.entrypoints.api import cancel_run as cancel_run_handler
from gmap.entrypoints.api import chats as chats_handler
from gmap.entrypoints.api import memory as memory_handler
from gmap.entrypoints.api import model_key as model_key_handler
from gmap.entrypoints.api import start_run as start_run_handler

ALICE = "alice-sub"
SECRET = "sk-very-secret-key-123456"


def event(
    method: str,
    resource: str,
    *,
    sub: str | None = ALICE,
    path: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    body: Any = None,
) -> dict[str, Any]:
    claims = {"sub": sub} if sub else {}
    return {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path,
        "queryStringParameters": query,
        "body": body if isinstance(body, str) or body is None else json.dumps(body),
        "requestContext": {"authorizer": {"claims": claims}},
    }


def answer(response: dict[str, Any]) -> tuple[int, Any]:
    return response["statusCode"], json.loads(response["body"]) if response.get("body") else None


def a_chat(chat_id: str, title: str = "Perth trip") -> Chat:
    return Chat(
        chat_id=chat_id,
        title=title,
        next_seq=3,
        summary_upto=0,
        learned_upto=0,
        ctx_tokens=99,
        ctx_messages=2,
        created_at="2026-12-18T09:00:00.000Z",
        updated_at="2026-12-18T09:05:00.000Z",
        active_run_id="r-secret-internal",
        lease_until=1,
    )


class FakeApi:
    """A ChatApi with one chat that belongs to ALICE; for anyone else nothing exists."""

    def __init__(self) -> None:
        self.chat_id = new_id("c")
        self.calls: list[tuple[Any, ...]] = []
        self.busy = False
        self.statuses: dict[str, RunStatus] = {}
        self.interrupts: str | None = "r-old"  # the run an interrupt cuts off, if any
        self.memories = [
            Memory(
                memory_id=memory_id_for("Prefers metric units"),
                kind="preference",
                text="Prefers metric units",
                created_at="2026-12-01T00:00:00.000Z",
                updated_at="2026-12-02T00:00:00.000Z",
            )
        ]

    def _owns(self, user_id: str, chat_id: str) -> bool:
        return user_id == ALICE and chat_id == self.chat_id

    def create_chat(self, user_id: str, space_id: str) -> Chat:
        self.calls.append(("create_chat", user_id, space_id))
        return a_chat(self.chat_id, "New chat")

    def list_chats(self, user_id: str, space_id: str, before: str | None, limit: int) -> list[Chat]:
        self.calls.append(("list_chats", user_id, space_id, before, limit))
        return [a_chat(self.chat_id)] if user_id == ALICE else []

    def read_messages(
        self, user_id: str, space_id: str, chat_id: str, after: int, limit: int
    ) -> MessagePage:
        self.calls.append(("read_messages", user_id, space_id, chat_id, after, limit))
        if not self._owns(user_id, chat_id):
            raise ChatNotFound(chat_id)
        message = Message(
            seq=1, role="user", content="hi", tokens=7, created_at="t", run_id="r-internal"
        )
        return MessagePage(messages=[message], has_more=False, summary_upto=0)

    def start_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> int:
        self.calls.append(("start_turn", user_id, space_id, chat_id, run_id, content))
        if not self._owns(user_id, chat_id):
            raise ChatNotFound(chat_id)
        if self.busy:
            raise ChatBusy(chat_id)
        return 5

    def take_over_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> tuple[int, str | None]:
        self.calls.append(("take_over_turn", user_id, space_id, chat_id, run_id, content))
        if not self._owns(user_id, chat_id):
            raise ChatNotFound(chat_id)
        return 5, self.interrupts

    def abort_turn(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        self.calls.append(("abort_turn", user_id, chat_id, run_id))

    def cancel_run(self, user_id: str, space_id: str, run_id: str) -> bool:
        self.calls.append(("cancel_run", user_id, space_id, run_id))
        if user_id != ALICE or run_id not in self.statuses:
            raise LookupError(run_id)
        running = self.statuses[run_id]["status"] == "running"
        if running:
            self.statuses[run_id]["status"] = "cancelled"
        return running

    def list_memories(self, user_id: str, space_id: str) -> list[Memory]:
        self.calls.append(("list_memories", user_id, space_id))
        return list(self.memories) if user_id == ALICE else []

    def forget_memory(self, user_id: str, space_id: str, memory_id: str) -> None:
        self.calls.append(("forget_memory", user_id, space_id, memory_id))
        found = [m for m in self.memories if m["memory_id"] == memory_id]
        if user_id != ALICE or not found:
            raise LookupError(memory_id)
        self.memories.remove(found[0])

    def forget_all(self, user_id: str, space_id: str) -> int:
        self.calls.append(("forget_all", user_id, space_id))
        count = len(self.memories) if user_id == ALICE else 0
        if user_id == ALICE:
            self.memories.clear()
        return count

    def get_run(self, user_id: str, space_id: str, run_id: str) -> RunStatus:
        self.calls.append(("get_run", user_id, space_id, run_id))
        if user_id != ALICE or run_id not in self.statuses:
            raise LookupError(run_id)
        return self.statuses[run_id]


class FakeVault:
    def __init__(self, *, has_key: bool = True) -> None:
        self.keys: dict[tuple[str, str], str] = (
            {("USER#" + ALICE, "deepseek"): "k"} if has_key else {}
        )

    def has(self, owner: str, provider: str) -> bool:
        return (owner, provider) in self.keys

    def save(self, owner: str, provider: str, secret: str) -> None:
        self.keys[(owner, provider)] = secret


class World:
    def __init__(self, monkeypatch, *, has_key: bool = True) -> None:
        self.api = FakeApi()
        self.vault = FakeVault(has_key=has_key)
        self.launched: list[tuple[str, str, str, str]] = []
        self.launch_error: Exception | None = None
        monkeypatch.setattr(
            start_run_handler,
            "deps",
            lambda: start_run_handler.Deps(self.api, self.vault.has, self.launch),
        )
        monkeypatch.setattr(cancel_run_handler, "deps", lambda: cancel_run_handler.Deps(self.api))
        monkeypatch.setattr(chats_handler, "deps", lambda: chats_handler.Deps(self.api))
        monkeypatch.setattr(memory_handler, "deps", lambda: memory_handler.Deps(self.api))
        monkeypatch.setattr(model_key_handler, "deps", lambda: model_key_handler.Deps(self.vault))

    def launch(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        if self.launch_error:
            raise self.launch_error
        self.launched.append((user_id, space_id, chat_id, run_id))

    def send(self, prompt: Any = "hello", *, chat: bool = True, **more: Any) -> tuple[int, Any]:
        body: dict[str, Any] = {"prompt": prompt, **more}
        if chat:
            body["chat_id"] = self.api.chat_id
        return answer(start_run_handler.handler(event("POST", "/v1/runs", body=body), None))


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


# --- every error has one shape -----------------------------------------------------------


def is_problem(body: Any, status: int, code: str) -> bool:
    """RFC 9457 Problem Details plus a `code` for programs, as API Gateway's own errors are."""
    return (
        body["type"] == "about:blank"
        and body["status"] == status
        and body["code"] == code
        and bool(body["title"])
        and bool(body["detail"])
    )


# --- starting a run ----------------------------------------------------------------------


def test_a_prompt_starts_a_run_and_returns_at_once(world):
    status, body = world.send("What is the weather in Perth?")

    assert status == 202
    assert (body["seq"], body["status"], body["chat_id"]) == (5, "running", world.api.chat_id)
    assert world.launched == [(ALICE, "personal", world.api.chat_id, body["run_id"])]
    started = next(c for c in world.api.calls if c[0] == "start_turn")
    assert started[1:4] == (ALICE, "personal", world.api.chat_id)
    assert started[5] == "What is the weather in Perth?"
    assert "interrupted_run_id" not in body


def test_without_a_chat_id_a_new_chat_is_started_for_the_signed_in_user(world):
    status, body = world.send("hello", chat=False)

    assert status == 202
    assert [c[0] for c in world.api.calls] == ["create_chat", "start_turn"]
    assert world.api.calls[0] == ("create_chat", ALICE, "personal")
    assert body["chat_id"] == world.api.chat_id


def test_the_run_is_started_with_ids_only_never_the_message_text(world):
    world.send("my secret plans")
    assert "my secret plans" not in json.dumps(world.launched)


def test_the_user_is_the_verified_claim_not_anything_in_the_body(world):
    world.vault.save("USER#mallory-sub", "deepseek", "k")
    body = {"prompt": "hi", "chat_id": world.api.chat_id, "user_id": ALICE, "space_id": "acme"}
    status, problem = answer(
        start_run_handler.handler(event("POST", "/v1/runs", sub="mallory-sub", body=body), None)
    )

    assert status == 404 and is_problem(problem, 404, "NOT_FOUND")
    assert all(call[1] == "mallory-sub" for call in world.api.calls)
    assert world.launched == []


def test_without_a_verified_identity_nothing_happens(world):
    e = event("POST", "/v1/runs", sub=None, body={"prompt": "hi"})
    status, body = answer(start_run_handler.handler(e, None))

    assert status == 401 and is_problem(body, 401, "UNAUTHORIZED")
    assert world.api.calls == []


@pytest.mark.parametrize("prompt", ["", "   \n ", None, 42, ["a"], "x" * 20_001])
def test_a_prompt_must_be_text_of_a_sensible_length(world, prompt):
    status, body = world.send(prompt)
    assert status == 400 and is_problem(body, 400, "INVALID_PROMPT")
    assert world.launched == []


def test_a_prompt_of_exactly_the_longest_length_is_accepted(world):
    assert world.send("x" * 20_000)[0] == 202


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", "null", ""])
def test_a_body_that_is_not_a_json_object_is_rejected(world, raw):
    status, body = answer(start_run_handler.handler(event("POST", "/v1/runs", body=raw), None))
    assert status == 400 and is_problem(body, 400, "BAD_REQUEST_BODY")


@pytest.mark.parametrize("chat_id", ["c-short", "../c-abc", "r-" + "a" * 22, "", 5])
def test_a_malformed_chat_id_is_simply_not_found(world, chat_id):
    status, body = answer(
        start_run_handler.handler(
            event("POST", "/v1/runs", body={"prompt": "hi", "chat_id": chat_id}), None
        )
    )
    assert status == 404 and is_problem(body, 404, "NOT_FOUND")
    assert world.api.calls == []


def test_someone_elses_chat_looks_exactly_like_a_chat_that_does_not_exist(world):
    world.vault.save("USER#bob", "deepseek", "k")
    nothing = event("POST", "/v1/runs", body={"prompt": "hi", "chat_id": new_id("c")})
    theirs = event(
        "POST", "/v1/runs", sub="bob", body={"prompt": "hi", "chat_id": world.api.chat_id}
    )

    assert answer(start_run_handler.handler(nothing, None)) == answer(
        start_run_handler.handler(theirs, None)
    )


def test_a_missing_model_key_is_refused_before_anything_is_created(monkeypatch):
    world = World(monkeypatch, has_key=False)
    status, body = world.send("hi", chat=False)

    assert status == 409 and is_problem(body, 409, "NO_KEY")
    assert "DeepSeek key" in body["detail"]
    assert world.api.calls == []
    assert world.launched == []


def test_a_second_prompt_while_a_reply_is_pending_is_a_conflict_that_says_how_to_interrupt(world):
    world.api.busy = True
    status, body = world.send("hi")

    assert status == 409 and is_problem(body, 409, "CHAT_BUSY")
    assert "interrupt" in body["detail"]
    assert world.launched == []


def test_if_the_run_cannot_be_launched_the_chat_is_freed_and_the_cause_is_not_leaked(world):
    world.launch_error = RuntimeError("AccessDenied: arn:aws:lambda:...:function:secret-name")
    status, body = world.send("hi")

    assert status == 500 and is_problem(body, 500, "AGENT_START_FAILED")
    assert "secret-name" not in json.dumps(body)
    assert any(call[0] == "abort_turn" for call in world.api.calls)


# --- interrupting a run ------------------------------------------------------------------


def test_an_interrupt_takes_over_a_chat_that_is_still_being_answered(world):
    world.api.busy = True  # an ordinary prompt would be refused
    status, body = world.send("actually, make it Sydney", interrupt=True)

    assert status == 202
    assert body["interrupted_run_id"] == "r-old"
    assert [c[0] for c in world.api.calls] == ["take_over_turn"]
    assert world.launched[0][3] == body["run_id"]


def test_an_interrupt_of_a_chat_with_nothing_running_is_an_ordinary_start(world):
    world.api.interrupts = None
    status, body = world.send("hello again", interrupt=True)

    assert status == 202 and "interrupted_run_id" not in body


@pytest.mark.parametrize("flag", ["yes", 1, None, []])
def test_the_interrupt_flag_must_be_true_or_false(world, flag):
    status, body = world.send("hi", interrupt=flag)
    assert status == 400 and is_problem(body, 400, "BAD_REQUEST_BODY")
    assert world.launched == []


def test_nobody_can_interrupt_a_chat_that_is_not_theirs(world):
    world.vault.save("USER#bob", "deepseek", "k")
    e = event(
        "POST",
        "/v1/runs",
        sub="bob",
        body={"prompt": "mine now", "chat_id": world.api.chat_id, "interrupt": True},
    )
    status, _ = answer(start_run_handler.handler(e, None))

    assert status == 404
    assert world.launched == []


# --- cancelling a run --------------------------------------------------------------------


def a_run(world, status: str = "running") -> str:
    run_id = new_id("r")
    world.api.statuses[run_id] = RunStatus(
        run_id=run_id, chat_id=world.api.chat_id, user_seq=5, status=status
    )
    return run_id


def cancel(run_id: str, **kwargs: Any) -> tuple[int, Any]:
    e = event("POST", "/v1/runs/{run_id}/cancel", path={"run_id": run_id}, **kwargs)
    return answer(cancel_run_handler.handler(e, None))


def test_cancelling_a_running_run_stops_it(world):
    run_id = a_run(world)
    status, body = cancel(run_id)

    assert (status, body["status"], body["run_id"]) == (200, "cancelled", run_id)


def test_cancelling_a_run_that_has_already_ended_changes_nothing_and_says_so(world):
    run_id = a_run(world, "done")
    status, body = cancel(run_id)

    assert (status, body["status"]) == (200, "done")


def test_nobody_can_cancel_someone_elses_run(world):
    run_id = a_run(world)
    status, body = cancel(run_id, sub="bob")
    assert status == 404 and is_problem(body, 404, "NOT_FOUND")
    assert world.api.statuses[run_id]["status"] == "running"


@pytest.mark.parametrize("run_id", ["r-short", "c-" + "a" * 22, "../x"])
def test_a_malformed_run_id_is_simply_not_found(world, run_id):
    assert cancel(run_id)[0] == 404
    assert world.api.calls == []


def test_cancelling_needs_a_verified_identity(world):
    assert cancel(a_run(world), sub=None)[0] == 401


# --- reading chats and runs --------------------------------------------------------------


def test_chats_are_listed_without_internal_fields(world):
    status, body = answer(chats_handler.handler(event("GET", "/v1/chats"), None))

    assert status == 200
    assert body["chats"] == [
        {
            "chat_id": world.api.chat_id,
            "title": "Perth trip",
            "created_at": "2026-12-18T09:00:00.000Z",
            "updated_at": "2026-12-18T09:05:00.000Z",
        }
    ]
    assert "r-secret-internal" not in json.dumps(body)


def test_listing_passes_a_page_size_inside_the_allowed_range(world):
    chats_handler.handler(event("GET", "/v1/chats", query={"limit": "1000"}), None)
    chats_handler.handler(event("GET", "/v1/chats"), None)
    limits = [call[4] for call in world.api.calls if call[0] == "list_chats"]
    assert limits == [100, 30]


@pytest.mark.parametrize("query", [{"limit": "abc"}, {"limit": "0"}, {"before": "nonsense"}])
def test_bad_list_parameters_are_rejected(world, query):
    status, body = answer(chats_handler.handler(event("GET", "/v1/chats", query=query), None))
    assert status == 400 and is_problem(body, 400, "INVALID_PARAMETER")


def test_a_message_shows_which_tools_were_used_but_not_the_thinking_or_the_arguments(
    world, monkeypatch
):
    asked = Message(
        seq=2,
        role="assistant",
        content="",
        tokens=7,
        created_at="t",
        run_id="r-internal",
        reasoning="secret thoughts",
        tool_calls=[ToolCall(id="call-0", name="get_current_time", arguments='{"private": 1}')],
    )
    page = MessagePage(messages=[asked], has_more=False, summary_upto=0)
    monkeypatch.setattr(world.api, "read_messages", lambda *args: page)
    path = {"chat_id": world.api.chat_id}
    status, body = answer(
        chats_handler.handler(event("GET", "/v1/chats/{chat_id}/messages", path=path), None)
    )
    assert status == 200
    assert body["messages"] == [
        {
            "seq": 2,
            "role": "assistant",
            "content": "",
            "created_at": "t",
            "tools_used": ["get_current_time"],
        }
    ]


def test_messages_show_what_the_user_needs_and_nothing_internal(world):
    e = event(
        "GET",
        "/v1/chats/{chat_id}/messages",
        path={"chat_id": world.api.chat_id},
        query={"after": "0"},
    )
    status, body = answer(chats_handler.handler(e, None))

    assert status == 200
    assert body == {
        "messages": [{"seq": 1, "role": "user", "content": "hi", "created_at": "t"}],
        "has_more": False,
        "summarised_up_to": 0,
    }


def test_reading_someone_elses_chat_is_a_404(world):
    e = event("GET", "/v1/chats/{chat_id}/messages", sub="bob", path={"chat_id": world.api.chat_id})
    status, body = answer(chats_handler.handler(e, None))
    assert status == 404 and is_problem(body, 404, "NOT_FOUND")


def test_a_run_reports_its_status_and_a_plain_reason_when_it_failed(world):
    run_id = new_id("r")
    world.api.statuses[run_id] = RunStatus(
        run_id=run_id, chat_id=world.api.chat_id, user_seq=5, status="failed", error="no_balance"
    )
    e = event("GET", "/v1/runs/{run_id}", path={"run_id": run_id})
    status, body = answer(chats_handler.handler(e, None))

    assert status == 200
    assert body["status"] == "failed"
    assert body["error"] == "no_balance"
    assert "no balance" in body["message"]


def test_a_run_that_failed_on_our_side_asks_the_user_to_send_again(world):
    run_id = new_id("r")
    world.api.statuses[run_id] = RunStatus(
        run_id=run_id, chat_id=world.api.chat_id, user_seq=5, status="failed", error="internal"
    )
    status, body = answer(
        chats_handler.handler(event("GET", "/v1/runs/{run_id}", path={"run_id": run_id}), None)
    )

    assert status == 200
    assert body["message"] == "Something went wrong on our side. Send your message again."


def test_an_interrupted_run_says_which_run_took_over(world):
    run_id = new_id("r")
    world.api.statuses[run_id] = RunStatus(
        run_id=run_id,
        chat_id=world.api.chat_id,
        user_seq=5,
        status="interrupted",
        interrupted_by="r-new",
    )
    status, body = answer(
        chats_handler.handler(event("GET", "/v1/runs/{run_id}", path={"run_id": run_id}), None)
    )

    assert (status, body["status"], body["interrupted_by"]) == (200, "interrupted", "r-new")


def test_another_users_run_is_a_404(world):
    run_id = a_run(world)
    e = event("GET", "/v1/runs/{run_id}", sub="bob", path={"run_id": run_id})
    assert answer(chats_handler.handler(e, None))[0] == 404


# --- what the agent remembers about the user ---------------------------------------------


def test_the_user_can_see_what_is_remembered_about_them(world):
    status, body = answer(memory_handler.handler(event("GET", "/v1/memory"), None))

    assert status == 200
    assert body == {
        "memories": [
            {
                "memory_id": memory_id_for("Prefers metric units"),
                "kind": "preference",
                "text": "Prefers metric units",
                "updated_at": "2026-12-02T00:00:00.000Z",
            }
        ]
    }
    assert world.api.calls == [("list_memories", ALICE, "personal")]


def test_one_note_can_be_deleted(world):
    note = memory_id_for("Prefers metric units")
    e = event("DELETE", "/v1/memory/{memory_id}", path={"memory_id": note})
    assert memory_handler.handler(e, None)["statusCode"] == 204
    assert world.api.memories == []


def test_deleting_a_note_that_is_not_there_or_not_theirs_is_a_404(world):
    note = memory_id_for("Prefers metric units")
    mine_gone = event("DELETE", "/v1/memory/{memory_id}", path={"memory_id": memory_id_for("x")})
    not_mine = event("DELETE", "/v1/memory/{memory_id}", sub="bob", path={"memory_id": note})

    assert memory_handler.handler(mine_gone, None)["statusCode"] == 404
    assert memory_handler.handler(not_mine, None)["statusCode"] == 404
    assert len(world.api.memories) == 1


@pytest.mark.parametrize("memory_id", ["m-short", "../m-" + "a" * 20, "r-" + "a" * 20])
def test_a_malformed_note_id_is_simply_not_found(world, memory_id):
    e = event("DELETE", "/v1/memory/{memory_id}", path={"memory_id": memory_id})
    assert memory_handler.handler(e, None)["statusCode"] == 404
    assert world.api.calls == []


def test_everything_remembered_can_be_wiped_in_one_call(world):
    status, body = answer(memory_handler.handler(event("DELETE", "/v1/memory"), None))
    assert (status, body) == (200, {"deleted": 1})
    assert world.api.memories == []


def test_memory_needs_a_verified_identity(world):
    for e in (event("GET", "/v1/memory", sub=None), event("DELETE", "/v1/memory", sub=None)):
        assert memory_handler.handler(e, None)["statusCode"] == 401
    assert world.api.calls == []


# --- saving the model key ----------------------------------------------------------------


def save_key(**body: Any) -> dict[str, Any]:
    return model_key_handler.handler(event("PUT", "/v1/settings/model-key", body=body), None)


def test_the_key_is_saved_for_the_signed_in_user_and_not_echoed(world):
    response = save_key(provider="deepseek", key=SECRET)

    assert response["statusCode"] == 204
    assert world.vault.keys[("USER#" + ALICE, "deepseek")] == SECRET
    assert SECRET not in json.dumps(response)


@pytest.mark.parametrize(
    "body",
    [
        {"provider": "openai", "key": SECRET},
        {"provider": "deepseek", "key": "short"},
        {"provider": "deepseek", "key": "has spaces in it 123456"},
        {"provider": "deepseek", "key": 12345678},
        {"provider": "deepseek"},
        {"key": SECRET},
    ],
)
def test_a_key_request_that_makes_no_sense_is_rejected_and_saves_nothing(world, body):
    before = dict(world.vault.keys)
    status, problem = answer(save_key(**body))
    assert status == 400 and is_problem(problem, 400, "INVALID_KEY")
    assert world.vault.keys == before


def test_the_key_never_reaches_the_logs(world, caplog):
    caplog.set_level(logging.DEBUG)
    save_key(provider="deepseek", key=SECRET)
    save_key(provider="deepseek", key=SECRET + " bad")
    assert SECRET not in caplog.text
