"""Closing runs the agent could not close: what the table shows decides how the run ends."""

import json
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from gmap.adapters.dynamo_chats import DynamoChatStore, chat_sk, owner_key
from gmap.domain.command_handlers.clean_up import clean_up_run
from gmap.domain.model.chat import NewReply
from gmap.domain.model.run import Failure, Outcome
from gmap.entrypoints.queue import clean_up_run as entrypoint
from tests.fakes import USER_ID, FakeChatStore

ALICE, SPACE = "alice-sub", "personal"
ANSWER = NewReply(content="4", reasoning="", tokens=10, ctx_tokens=30, truncated=False)


@pytest.fixture
def store():
    with mock_aws():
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
        yield DynamoChatStore(table, lambda: datetime(2026, 12, 30, 9, 0, tzinfo=UTC))


def begin(store, run_id="r-1", chat_id=None):
    chat_id = chat_id or store.create_chat(ALICE, SPACE)["chat_id"]
    store.start_turn(ALICE, SPACE, chat_id, run_id, "what is 2+2?")
    return chat_id, store.load_run(ALICE, SPACE, run_id)


def dead_letter(user_id=ALICE, run_id="r-1", chat_id="c-1") -> dict[str, Any]:
    """What SQS delivers: the event the agent was started with, as text, in the body."""
    ids = {"user_id": user_id, "space_id": SPACE, "chat_id": chat_id, "run_id": run_id}
    return {"Records": [{"messageId": "m-1", "body": json.dumps(ids)}]}


def deliver(monkeypatch, store, event) -> None:
    monkeypatch.setattr(entrypoint, "deps", lambda: entrypoint.Deps(store))
    entrypoint.handler(event, None)


# --- against the real store ----------------------------------------------------------------


def test_a_run_with_no_answer_is_failed_and_the_chat_is_free_again(monkeypatch, store):
    chat_id, _ = begin(store)
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    status = store.get_run(ALICE, SPACE, "r-1")
    assert (status["status"], status["error"]) == ("failed", Failure.INTERNAL)
    begin(store, "r-2", chat_id)  # would raise ChatBusy if the chat were still held


def test_an_answer_that_was_saved_counts_even_though_the_agent_died_after_it(monkeypatch, store):
    chat_id, run = begin(store)
    store.commit_reply(run, 2, ANSWER)
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    status = store.get_run(ALICE, SPACE, "r-1")
    assert (status["status"], status["reply_seq"]) == ("done", 2)
    assert "error" not in status
    begin(store, "r-2", chat_id)


def test_a_chat_that_was_let_go_but_a_run_still_marked_running_is_put_right(monkeypatch, store):
    """finish_run makes two writes. This is the agent dying between them."""
    chat_id, run = begin(store)
    store.commit_reply(run, 2, ANSWER)
    store._table.update_item(
        Key={"pk": owner_key(ALICE, SPACE), "sk": chat_sk(chat_id)},
        UpdateExpression="REMOVE active_run_id, lease_until",
    )
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"

    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "done"


def test_the_same_message_delivered_twice_changes_nothing_the_second_time(monkeypatch, store):
    chat_id, _ = begin(store)
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))
    _, newer = begin(store, "r-2", chat_id)
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "failed"
    assert store.load_chat(newer)["active_run_id"] == "r-2"


@pytest.mark.parametrize("how", ["interrupted", "cancelled"])
def test_a_run_the_user_stopped_keeps_that_status(monkeypatch, store, how):
    chat_id, _ = begin(store)
    if how == "interrupted":
        store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    else:
        store.cancel_run(ALICE, SPACE, "r-1")
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == how


def test_the_chat_stays_with_the_run_that_took_it_over(monkeypatch, store):
    chat_id, _ = begin(store)
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    newer = store.load_run(ALICE, SPACE, "r-2")
    assert store.load_chat(newer)["active_run_id"] == "r-2"
    assert store.commit_reply(newer, 3, ANSWER)["seq"] == 3  # and it can still answer


def test_a_run_that_had_already_finished_is_left_as_it_was(monkeypatch, store):
    chat_id, run = begin(store)
    store.finish_run(run, Outcome(status="failed", compacted=False, error=Failure.BAD_KEY))
    deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    assert store.get_run(ALICE, SPACE, "r-1")["error"] == Failure.BAD_KEY


def test_ids_that_do_not_belong_together_change_nothing_and_are_reported(monkeypatch, store):
    chat_id, _ = begin(store)
    with pytest.raises(LookupError):  # SQS tries again, then sets the message aside
        deliver(monkeypatch, store, dead_letter(user_id="bob-sub", chat_id=chat_id))

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"


# --- the decision alone ---------------------------------------------------------------------


def test_somebody_elses_message_in_the_answers_place_is_not_this_runs_answer():
    chats = FakeChatStore([("user", "hi", 10)])
    chats.run["user_seq"] = 0  # seq 1 was written by r-0, not by this run

    outcome = clean_up_run(USER_ID, SPACE, "r-1", chats)

    assert outcome == {"status": "failed", "compacted": False, "error": Failure.INTERNAL}
    assert "active_run_id" not in chats.chat


def test_the_log_names_the_run_and_nothing_about_the_user(monkeypatch, store, caplog):
    chat_id, _ = begin(store)
    with caplog.at_level("INFO"):
        deliver(monkeypatch, store, dead_letter(chat_id=chat_id))

    assert json.loads(caplog.messages[-1]) == {
        "event": "run_cleaned_up",
        "run_id": "r-1",
        "found": "failed",
    }
    assert ALICE not in caplog.text
