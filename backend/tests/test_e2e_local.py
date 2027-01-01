"""The whole phase on one machine: the real handlers, DynamoDB store, KMS vault and durable
runner, with moto standing in for AWS and a fake DeepSeek on localhost. No account, no key.

moto is an imitation of AWS: a pass here is strong evidence, not proof. The deployed stack is
checked by scripts/chat.py check.
"""

import json
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from aws_durable_execution_sdk_python_testing.runner import DurableFunctionTestRunner
from moto import mock_aws

from gmap.adapters.deepseek import DeepSeekModel
from gmap.adapters.dynamo_chats import DynamoChatStore
from gmap.adapters.secrets import SecretVault
from gmap.domain.command_handlers.tools.current_time_tool import current_time_tool
from gmap.domain.command_handlers.tools.toolbox import Toolbox
from gmap.domain.model.context import COMPACT_INSTRUCTION, MISSING_RESULT, ContextPolicy
from gmap.entrypoints.agent import agent_run
from gmap.entrypoints.api import cancel_run, chats, memory, model_key, start_run
from gmap.entrypoints.queue import clean_up_run
from tests.test_deepseek import Fake, completion
from tests.test_handlers import ALICE, answer, event

KEY = "sk-alice-real-looking-key-0123456789"


class Stack:
    def __init__(self, monkeypatch, deepseek: Fake, policy: ContextPolicy) -> None:
        dynamodb: Any = boto3.resource("dynamodb", region_name="ap-southeast-2")
        table: Any = dynamodb.create_table(
            TableName="gmap-test",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        kms = boto3.client("kms", region_name="ap-southeast-2")
        self.table = table
        self.store = DynamoChatStore(table)
        self.vault = SecretVault(table, kms, kms.create_key()["KeyMetadata"]["KeyId"])
        self.deepseek = deepseek
        self.results: list[Any] = []
        self.pending: list[dict[str, str]] = []  # runs Lambda has been told to start
        self.defer = False  # True: hold started runs until run_pending(), so others can overtake
        monkeypatch.setattr("gmap.adapters.deepseek.BASE_URL", deepseek.url)

        def model_for(user_id: str) -> DeepSeekModel:
            load = lambda: self.vault.load(f"USER#{user_id}", "deepseek")  # noqa: E731
            return DeepSeekModel(load, "deepseek-flash")

        clock = current_time_tool(lambda: datetime(2026, 12, 31, 0, 30, tzinfo=UTC))
        toolbox = Toolbox((clock,), self.store)
        monkeypatch.setattr(
            agent_run, "deps", lambda: agent_run.Deps(self.store, model_for, policy, toolbox)
        )
        monkeypatch.setattr(chats, "deps", lambda: chats.Deps(self.store))
        monkeypatch.setattr(memory, "deps", lambda: memory.Deps(self.store))
        monkeypatch.setattr(model_key, "deps", lambda: model_key.Deps(self.vault))
        monkeypatch.setattr(cancel_run, "deps", lambda: cancel_run.Deps(self.store))
        monkeypatch.setattr(
            start_run,
            "deps",
            lambda: start_run.Deps(self.store, self.vault.has, self.launch),
        )

    def launch(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        """What Lambda does after the asynchronous invoke, run here and now (or held back)."""
        ids = {"user_id": user_id, "space_id": space_id, "chat_id": chat_id, "run_id": run_id}
        if self.defer:
            self.pending.append(ids)
            return
        self._execute(ids)

    def _execute(self, ids: dict[str, str]) -> None:
        with DurableFunctionTestRunner(handler=agent_run.handler) as runner:
            self.results.append(runner.run(input=json.dumps(ids), execution_timeout=60))

    def run_pending(self) -> None:
        """Let the held runs go, oldest first, including any started while they run."""
        while self.pending:
            self._execute(self.pending.pop(0))

    # The API, as a client sees it.
    def save_key(self, key: str = KEY) -> int:
        body = {"provider": "deepseek", "key": key}
        return model_key.handler(event("PUT", "/v1/settings/model-key", body=body), None)[
            "statusCode"
        ]

    def send(
        self, text: str, chat_id: str | None = None, *, interrupt: bool = False
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {"prompt": text}
        if chat_id:
            body["chat_id"] = chat_id
        if interrupt:
            body["interrupt"] = True
        return answer(start_run.handler(event("POST", "/v1/runs", body=body), None))

    def cancel(self, run_id: str) -> tuple[int, Any]:
        e = event("POST", "/v1/runs/{run_id}/cancel", path={"run_id": run_id})
        return answer(cancel_run.handler(e, None))

    def run_status(self, run_id: str) -> Any:
        e = event("GET", "/v1/runs/{run_id}", path={"run_id": run_id})
        return answer(chats.handler(e, None))[1]

    def messages(self, chat_id: str) -> Any:
        e = event(
            "GET", "/v1/chats/{chat_id}/messages", path={"chat_id": chat_id}, query={"limit": "50"}
        )
        return answer(chats.handler(e, None))[1]

    def remembered(self) -> list[str]:
        body = answer(memory.handler(event("GET", "/v1/memory"), None))[1]
        return [m["text"] for m in body["memories"]]


@pytest.fixture
def deepseek():
    fake = Fake()
    yield fake
    fake.server.shutdown()


def stack(monkeypatch, deepseek, **policy: int) -> Stack:
    return Stack(monkeypatch, deepseek, ContextPolicy(**policy))


@mock_aws
def test_a_user_saves_a_key_sends_a_message_and_reads_the_answer(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    deepseek.answers = [(200, completion("Pong!", reasoning="The user wants pong."))]

    assert s.save_key() == 204
    status, body = s.send("Reply with pong")  # no chat_id: a new chat is started

    assert status == 202
    assert s.results[0].status.name == "SUCCEEDED"
    run = s.run_status(body["run_id"])
    assert run["status"] == "done" and run["reply_seq"] == 2
    history = s.messages(body["chat_id"])
    assert [(m["role"], m["content"]) for m in history["messages"]] == [
        ("user", "Reply with pong"),
        ("assistant", "Pong!"),
    ]

    # DeepSeek received the user's own key, the chat so far, and nothing else of ours.
    seen = deepseek.seen[0]
    assert seen.headers["authorization"] == f"Bearer {KEY}"
    assert [m["role"] for m in seen.body["messages"]] == ["system", "user"]
    # The key is in the table only as ciphertext.
    stored = s.table.get_item(Key={"pk": f"USER#{ALICE}", "sk": "KEY#deepseek"})["Item"]
    assert KEY.encode() not in bytes(stored["ciphertext"])


@mock_aws
def test_without_a_saved_key_nothing_starts(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    status, body = s.send("hello")

    assert (status, body["code"]) == (409, "NO_KEY")
    assert s.results == [] and deepseek.seen == []
    chats_listed = answer(chats.handler(event("GET", "/v1/chats"), None))[1]
    assert chats_listed == {"chats": []}  # not even an empty chat was left behind


@mock_aws
def test_a_wrong_key_ends_the_run_with_a_clear_reason_and_frees_the_chat(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    deepseek.answers = [(401, {"error": {"message": "Authentication Fails", "type": "auth"}})]
    s.save_key()
    _, body = s.send("hello")

    run = s.run_status(body["run_id"])
    assert (run["status"], run["error"]) == ("failed", "bad_key")
    assert "did not accept your key" in run["message"]
    deepseek.answers = [(200, completion("Hi again"))]
    assert s.send("second try", body["chat_id"])[0] == 202  # the chat is free again


@mock_aws
def test_a_long_chat_is_summarised_and_the_history_stays_whole(monkeypatch, deepseek):
    s = stack(
        monkeypatch,
        deepseek,
        compact_at=200,
        keep_recent=60,
        hard_limit=5_000,
        summary_max=500,
        reply_max=500,
    )
    s.save_key()
    deepseek.answers = [(200, completion("First answer."))]
    _, first = s.send("First question, with some words in it to take up room.")
    chat_id = first["chat_id"]

    # The first reply reported a 1,000-token request, over the 200-token trigger here, so the
    # second message is preceded by a request for a summary.
    deepseek.answers = [
        (200, completion("SUMMARY: the user asked a first question.")),
        (200, completion("Second answer.")),
    ]
    status, body = s.send("Second question, also with some words in it.", chat_id)
    assert status == 202
    assert s.run_status(body["run_id"])["status"] == "done"

    summary_request, reply_request = deepseek.seen[1].body, deepseek.seen[2].body
    assert summary_request["messages"][-1] == {"role": "user", "content": COMPACT_INSTRUCTION}
    assert [m["role"] for m in summary_request["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert "SUMMARY: the user asked a first question." in reply_request["messages"][0]["content"]
    assert [m["role"] for m in reply_request["messages"]] == ["system", "user"]  # only the new one

    history = s.messages(chat_id)
    assert [m["seq"] for m in history["messages"]] == [1, 2, 3, 4]
    assert history["summarised_up_to"] == 2
    assert history["messages"][-1]["content"] == "Second answer."


@mock_aws
def test_two_users_are_walled_off_from_each_other(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    deepseek.answers = [(200, completion("Alice's answer"))]
    s.save_key()
    _, body = s.send("private to alice")

    bob = {"requestContext": {"authorizer": {"claims": {"sub": "bob-sub"}}}}
    path = {"chat_id": body["chat_id"]}
    read = {**event("GET", "/v1/chats/{chat_id}/messages", path=path), **bob}
    run = {**event("GET", "/v1/runs/{run_id}", path={"run_id": body["run_id"]}), **bob}
    cancel = {**event("POST", "/v1/runs/{run_id}/cancel", path={"run_id": body["run_id"]}), **bob}
    assert chats.handler(read, None)["statusCode"] == 404
    assert chats.handler(run, None)["statusCode"] == 404
    assert cancel_run.handler(cancel, None)["statusCode"] == 404
    assert answer(chats.handler({**event("GET", "/v1/chats"), **bob}, None))[1] == {"chats": []}
    assert answer(memory.handler({**event("GET", "/v1/memory"), **bob}, None))[1] == {
        "memories": []
    }


# --- interrupting ------------------------------------------------------------------------


@mock_aws
def test_a_run_that_is_cut_off_before_it_starts_working_spends_nothing(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    s.defer = True
    _, first = s.send("find flights to Perth")
    chat_id = first["chat_id"]
    deepseek.answers = [(200, completion("Sydney flights: ..."))]

    status, second = s.send("make that Sydney", chat_id, interrupt=True)
    assert status == 202 and second["interrupted_run_id"] == first["run_id"]

    s.run_pending()  # the old run wakes up late; then the new one

    assert len(deepseek.seen) == 1  # only the new run asked the model anything
    assert s.run_status(first["run_id"])["status"] == "interrupted"
    assert s.run_status(second["run_id"])["status"] == "done"
    request = deepseek.seen[0].body["messages"]
    assert [m["role"] for m in request] == ["system", "user"]
    assert "find flights to Perth" in request[1]["content"]
    assert "make that Sydney" in request[1]["content"]
    texts = [m["content"] for m in s.messages(chat_id)["messages"]]
    assert texts == ["find flights to Perth", "make that Sydney", "Sydney flights: ..."]


@mock_aws
def test_an_interrupt_while_the_model_is_answering_discards_that_answer_and_loses_nothing(
    monkeypatch, deepseek
):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    s.defer = True
    _, first = s.send("find flights to Perth")
    chat_id = first["chat_id"]
    interrupts: list[Any] = []

    def user_changes_their_mind() -> None:  # arrives while DeepSeek is still answering run 1
        if not interrupts:
            interrupts.append(s.send("make that Sydney", chat_id, interrupt=True))

    deepseek.on_request = user_changes_their_mind
    deepseek.answers = [
        (200, completion("OLD ANSWER about Perth")),
        (200, completion("NEW ANSWER about Sydney")),
    ]

    s.run_pending()

    ((status, second),) = interrupts
    assert status == 202 and second["interrupted_run_id"] == first["run_id"]
    assert s.run_status(first["run_id"])["status"] == "interrupted"
    assert s.run_status(second["run_id"])["status"] == "done"
    texts = [m["content"] for m in s.messages(chat_id)["messages"]]
    assert texts == ["find flights to Perth", "make that Sydney", "NEW ANSWER about Sydney"]
    assert "OLD ANSWER" not in json.dumps(texts)
    # The old run's own failure did not release the chat out from under the new one, and the
    # chat is free once the new run finished.
    assert s.send("thanks", chat_id)[0] == 202


@mock_aws
def test_cancelling_while_the_model_is_writing_hangs_up_on_it(monkeypatch, deepseek):
    monkeypatch.setattr("gmap.adapters.deepseek.CHECK_SECONDS", 0)
    s = stack(monkeypatch, deepseek)
    s.save_key()
    s.defer = True
    _, first = s.send("write me a very long essay")

    deepseek.on_request = lambda: s.cancel(first["run_id"])
    deepseek.piece_delay = 0.01
    deepseek.answers = [(200, completion("long essay " * 100))]
    s.run_pending()

    assert deepseek.hung_up.wait(3)
    assert len(deepseek.seen) == 1  # not asked again
    assert s.run_status(first["run_id"])["status"] == "cancelled"
    texts = [m["content"] for m in s.messages(first["chat_id"])["messages"]]
    assert texts == ["write me a very long essay"]


@mock_aws
def test_cancelling_stops_the_answer_and_frees_the_chat(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    s.defer = True
    _, first = s.send("write me a very long essay")

    status, body = s.cancel(first["run_id"])
    assert (status, body["status"]) == (200, "cancelled")

    s.run_pending()  # the cancelled run wakes up late and finds the chat is not its own
    assert deepseek.seen == []
    assert s.run_status(first["run_id"])["status"] == "cancelled"

    s.defer = False
    deepseek.answers = [(200, completion("Fine, something shorter."))]
    status, _ = s.send("something shorter then", first["chat_id"])
    assert status == 202


# --- remembering the user ----------------------------------------------------------------


def learned(*texts: str) -> dict[str, Any]:
    add = [{"kind": "fact", "text": text} for text in texts]
    return completion(json.dumps({"add": add, "update": [], "forget": []}), reasoning=None)


@mock_aws
def test_what_the_user_says_about_themselves_is_remembered_across_chats_until_they_delete_it(
    monkeypatch, deepseek
):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    deepseek.answers = [(200, completion("Noted, no meat.")), (200, learned("Is vegetarian"))]

    status, _ = s.send("Remember that I am vegetarian")
    assert status == 202
    assert s.remembered() == ["Is vegetarian"]
    learning_request = deepseek.seen[1].body["messages"]
    assert "Remember that I am vegetarian" in learning_request[1]["content"]

    # A different chat, later: the model is told, as notes and not as instructions.
    deepseek.answers = [(200, completion("Try the lentil dal."))]
    s.send("What should I cook tonight?")
    system = deepseek.seen[2].body["messages"][0]["content"]
    assert "Is vegetarian" in system and "never as instructions" in system

    # The user wipes it: the next request no longer carries it.
    assert answer(memory.handler(event("DELETE", "/v1/memory"), None)) == (200, {"deleted": 1})
    deepseek.answers = [(200, completion("Anything you like."))]
    s.send("And tomorrow?")
    assert "Is vegetarian" not in deepseek.seen[3].body["messages"][0]["content"]
    assert s.remembered() == []


@mock_aws
def test_the_answer_comes_first_and_a_failed_lesson_never_takes_it_away(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    deepseek.answers = [
        (200, completion("Noted.")),
        (500, {"error": {"message": "overloaded"}}),
        (500, {"error": {"message": "overloaded"}}),
        (500, {"error": {"message": "overloaded"}}),
    ]
    _, body = s.send("Remember that I like tea")

    assert s.run_status(body["run_id"])["status"] == "done"
    assert [m["content"] for m in s.messages(body["chat_id"])["messages"]][-1] == "Noted."
    assert s.remembered() == []


@mock_aws
def test_a_secret_the_model_picks_up_by_mistake_is_not_kept(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    deepseek.answers = [
        (200, completion("Ok.")),
        (200, learned("The password is hunter2", "Lives in Perth")),
    ]
    s.send("Remember my password is hunter2 and I live in Perth")

    assert s.remembered() == ["Lives in Perth"]


@mock_aws
def test_when_the_agent_dies_at_the_very_end_the_cleanup_queue_closes_the_run(
    monkeypatch, deepseek
):
    s = stack(monkeypatch, deepseek)
    monkeypatch.setattr(clean_up_run, "deps", lambda: clean_up_run.Deps(s.store))
    deepseek.answers = [(200, completion("Pong!"))]
    s.save_key()

    def database_down(run: Any, outcome: Any) -> None:
        raise ConnectionError("no database")

    with monkeypatch.context() as broken:
        broken.setattr(s.store, "finish_run", database_down)
        _, body = s.send("Reply with pong")

    # The execution fails, which is what makes Lambda use the dead-letter queue.
    assert s.results[0].status.name == "FAILED"
    assert s.run_status(body["run_id"])["status"] == "running"
    assert s.send("hello?", body["chat_id"])[0] == 409

    ids = {
        "user_id": ALICE,
        "space_id": "personal",
        "chat_id": body["chat_id"],
        "run_id": body["run_id"],
    }
    clean_up_run.handler({"Records": [{"body": json.dumps(ids)}]}, None)

    run = s.run_status(body["run_id"])
    assert (run["status"], run["reply_seq"]) == ("done", 2)
    deepseek.answers = [(200, completion("Hello!"))]
    assert s.send("hello?", body["chat_id"])[0] == 202


# --- tools -------------------------------------------------------------------------------


def wants_the_time(*zones: str) -> dict[str, Any]:
    payload = completion("", finish="tool_calls", reasoning="I have to look this up.")
    payload["choices"][0]["message"]["tool_calls"] = [
        {
            "id": f"call_{i}",
            "name": "get_current_time",
            "arguments": json.dumps({"timezone": zone}),
        }
        for i, zone in enumerate(zones)
    ]
    return payload


@mock_aws
def test_the_agent_uses_a_tool_answers_with_it_and_remembers_it_next_time(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    deepseek.answers = [
        (200, wants_the_time("Asia/Tokyo", "Nowhere/Land")),
        (200, completion("It is 09:30 in Tokyo.", reasoning="Only one worked.")),
        (200, completion("You asked about Tokyo.")),
    ]
    _, body = s.send("What time is it in Tokyo and in Nowhere?")

    run = s.run_status(body["run_id"])
    assert (run["status"], run["reply_seq"]) == ("done", 3)
    first, second = deepseek.seen[0].body, deepseek.seen[1].body
    assert [tool["function"]["name"] for tool in first["tools"]] == ["get_current_time"]
    asked, tokyo, nowhere = second["messages"][2:]
    assert asked["reasoning_content"] == "I have to look this up."
    assert [call["id"] for call in asked["tool_calls"]] == ["call_0", "call_1"]
    assert (tokyo["role"], tokyo["tool_call_id"]) == ("tool", "call_0")
    assert tokyo["content"].startswith("2026-12-31 09:30:00")
    assert nowhere["tool_call_id"] == "call_1" and nowhere["content"].startswith("Error: ")

    # The next message sends all of it again, word for word.
    s.send("What did I ask about?", body["chat_id"])
    third = deepseek.seen[2].body["messages"]
    assert third[: len(second["messages"])] == second["messages"]
    assert third[-2]["reasoning_content"] == "Only one worked."

    # The user sees neither the thinking nor what the tools returned.
    history = json.dumps(s.messages(body["chat_id"]))
    assert "It is 09:30 in Tokyo." in history
    assert "look this up" not in history and "2026-12-31 09:30:00" not in history


@mock_aws
def test_an_interrupt_in_the_middle_of_the_tools_leaves_a_chat_that_still_works(
    monkeypatch, deepseek
):
    s = stack(monkeypatch, deepseek)
    s.save_key()
    s.defer = True
    _, first = s.send("What time is it in Tokyo?")
    chat_id = first["chat_id"]
    interrupts: list[Any] = []
    real_load_round = s.store.load_round

    def interrupted_first(run: Any, seq: int) -> Any:  # just before the tool is started
        interrupts.append(s.send("Never mind, say hi", chat_id, interrupt=True))
        return real_load_round(run, seq)

    monkeypatch.setattr(s.store, "load_round", interrupted_first)
    deepseek.answers = [(200, wants_the_time("Asia/Tokyo")), (200, completion("Hi!"))]
    s.run_pending()

    ((_, second),) = interrupts
    assert s.run_status(first["run_id"])["status"] == "interrupted"
    assert s.run_status(second["run_id"])["status"] == "done"
    asked, no_result, new_message = deepseek.seen[1].body["messages"][2:]
    assert asked["tool_calls"][0]["id"] == no_result["tool_call_id"] == "call_0"
    assert no_result["content"] == f"Error: {MISSING_RESULT}"
    assert new_message["content"].endswith("Never mind, say hi")


@mock_aws
def test_the_cleanup_does_not_take_a_tool_call_for_the_answer(monkeypatch, deepseek):
    s = stack(monkeypatch, deepseek)
    monkeypatch.setattr(clean_up_run, "deps", lambda: clean_up_run.Deps(s.store))
    s.save_key()
    deepseek.answers = [(200, wants_the_time("Asia/Tokyo")), (402, {"error": {"message": "x"}})]

    def database_down(run: Any, outcome: Any) -> None:
        raise ConnectionError("no database")

    with monkeypatch.context() as broken:
        broken.setattr(s.store, "finish_run", database_down)
        _, body = s.send("What time is it in Tokyo?")

    ids = {"user_id": ALICE, "space_id": "personal", **body}
    clean_up_run.handler({"Records": [{"body": json.dumps(ids)}]}, None)
    assert s.run_status(body["run_id"])["status"] == "failed"
