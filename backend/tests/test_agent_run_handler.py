"""The durable handler, run by the SDK's own in-process runner: real steps, real checkpoints,
real retry rules. The chat store and the model are fakes."""

import json
from datetime import UTC, datetime

import pytest
from aws_durable_execution_sdk_python_testing.runner import DurableFunctionTestRunner

from gmap.domain.command_handlers.tools import Toolbox, current_time_tool
from gmap.domain.exceptions.agent_exceptions import ModelRefused, ModelUnavailable
from gmap.domain.model.context import ContextPolicy
from gmap.domain.model.run import Failure
from gmap.entrypoints.agent import agent_run
from gmap.entrypoints.agent.agent_run import Deps, handler
from tests.fakes import CHAT_ID, USER_ID, FakeChatStore, ScriptedModel, model_reply, tool_reply

SMALL_CHAT = [("user", "hi", 10), ("assistant", "hello", 10), ("user", "what is 2+2?", 10)]
BIG_CHAT = [("user" if i % 2 == 0 else "assistant", f"message {i + 1}", 100_000) for i in range(7)]


def start(monkeypatch, store: FakeChatStore, model: ScriptedModel, toolbox: Toolbox | None = None):
    monkeypatch.setattr(
        agent_run,
        "deps",
        lambda: Deps(
            chats=store, model_for=lambda user_id: model, policy=ContextPolicy(), toolbox=toolbox
        ),
    )
    event = {
        "user_id": USER_ID,
        "space_id": "personal",
        "chat_id": CHAT_ID,
        "run_id": store.run["run_id"],
    }
    with DurableFunctionTestRunner(handler=handler) as runner:
        return runner.run(input=json.dumps(event), execution_timeout=30)


def step_names(result) -> list[str]:
    return [op.name for op in result.operations]


def test_a_message_is_answered_and_the_run_is_closed(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    result = start(monkeypatch, store, ScriptedModel(model_reply("4")))

    assert result.status.name == "SUCCEEDED"
    assert json.loads(result.result or "null")["status"] == "done"
    assert step_names(result) == ["load-run", "prepare", "model-0", "finish", "learn-plan"]
    assert store.messages[4]["content"] == "4"
    assert store.outcome is not None and store.outcome.get("reply_seq") == 4
    assert "active_run_id" not in store.chat  # the chat is free for the next message


def test_a_tool_call_and_its_result_are_steps_of_their_own(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    clock = current_time_tool(lambda: datetime(2026, 12, 31, 0, 30, tzinfo=UTC))
    asks = tool_reply(("get_current_time", '{"timezone": "Asia/Tokyo"}'))
    # The second request fails once: the step retries it, and the tool is not run again.
    model = ScriptedModel(asks, ModelUnavailable(), model_reply("It is 09:30."))
    result = start(monkeypatch, store, model, Toolbox((clock,), store))

    assert json.loads(result.result or "null")["status"] == "done"
    names = ["load-run", "prepare", "model-0", "tool-0-0", "model-1", "finish", "learn-plan"]
    assert step_names(result) == names
    assert store.messages[5]["content"] == "It is 09:30."
    checkpoints = json.dumps([getattr(op, "result", None) for op in result.operations])
    assert "Asia/Tokyo" not in checkpoints and "09:30" not in checkpoints


def test_a_chat_over_the_threshold_gets_a_summary_step_first(monkeypatch):
    store = FakeChatStore(BIG_CHAT)
    model = ScriptedModel(model_reply("Summary."), model_reply("Sure."))
    result = start(monkeypatch, store, model)

    assert step_names(result) == [
        "load-run",
        "prepare",
        "compact",
        "model-0",
        "finish",
        "learn-plan",
    ]
    assert store.saved_summaries[0][0]["upto"] == 6


def test_checkpoints_hold_only_small_results_never_the_chat(monkeypatch):
    store = FakeChatStore(BIG_CHAT)
    result = start(monkeypatch, store, ScriptedModel(model_reply("S" * 5_000), model_reply("A")))

    for operation in result.operations:
        saved = getattr(operation, "result", None) or ""
        assert len(saved) < 2_000, f"step {operation.name} saved {len(saved)} characters"
    assert "message 3" not in json.dumps([getattr(op, "result", None) for op in result.operations])


def test_a_temporary_model_failure_is_retried_by_the_step(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(ModelUnavailable(), model_reply("4"))
    result = start(monkeypatch, store, model)

    assert json.loads(result.result or "null")["status"] == "done"
    assert len(model.requests) == 2
    model_step = result.get_operation_by_name("model-0")
    assert model_step.attempt == 2  # type: ignore[attr-defined]


def test_a_model_that_stays_down_ends_the_run_as_failed_and_frees_the_chat(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(*[ModelUnavailable() for _ in range(3)])
    result = start(monkeypatch, store, model)

    assert result.status.name == "SUCCEEDED"  # the execution worked; the run did not
    assert json.loads(result.result or "null") == {"status": "failed", "error": "model_unavailable"}
    assert store.outcome is not None and store.outcome.get("error") == Failure.MODEL_UNAVAILABLE
    assert len(model.requests) == 3
    assert "active_run_id" not in store.chat


def test_a_refusal_is_not_retried(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(ModelRefused(Failure.BAD_KEY))
    result = start(monkeypatch, store, model)

    assert json.loads(result.result or "null")["error"] == "bad_key"
    assert len(model.requests) == 1


def test_a_bug_in_a_step_is_not_retried_and_ends_the_run_as_internal(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(KeyError("bug"))
    result = start(monkeypatch, store, model)

    assert json.loads(result.result or "null")["error"] == "internal"
    assert len(model.requests) == 1


def test_a_run_the_user_does_not_own_fails_before_touching_anything(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    monkeypatch.setattr(
        agent_run, "deps", lambda: Deps(store, lambda user_id: ScriptedModel(), ContextPolicy())
    )
    event = {"user_id": "someone-else", "space_id": "personal", "chat_id": CHAT_ID, "run_id": "r-1"}
    with DurableFunctionTestRunner(handler=handler) as runner:
        result = runner.run(input=json.dumps(event), execution_timeout=30)

    assert result.status.name == "FAILED"
    assert store.messages.keys() == {1, 2, 3}


@pytest.mark.parametrize("missing", ["user_id", "space_id", "run_id"])
def test_an_event_with_missing_ids_is_rejected(monkeypatch, missing):
    store = FakeChatStore(SMALL_CHAT)
    monkeypatch.setattr(
        agent_run, "deps", lambda: Deps(store, lambda user_id: ScriptedModel(), ContextPolicy())
    )
    event = {"user_id": USER_ID, "space_id": "personal", "run_id": "r-1"}
    del event[missing]
    with DurableFunctionTestRunner(handler=handler) as runner:
        result = runner.run(input=json.dumps(event), execution_timeout=30)

    assert result.status.name == "FAILED"


# --- learning about the user, after the answer -------------------------------------------

REMEMBER_CHAT = [("user", "Remember that I am vegetarian", 10)]


def learned_answer(text: str = "Is vegetarian") -> dict:
    return model_reply(
        json.dumps({"add": [{"kind": "fact", "text": text}], "update": [], "forget": []})
    )


def test_what_the_user_asked_to_be_remembered_is_learned_after_the_chat_is_handed_back(monkeypatch):
    store = FakeChatStore(REMEMBER_CHAT)
    model = ScriptedModel(model_reply("Noted."), learned_answer())
    chat_was_free_while_learning: list[bool] = []

    def watch() -> None:
        if len(model.requests) == 2:  # the learning request
            chat_was_free_while_learning.append("active_run_id" not in store.chat)

    model.on_call = watch
    result = start(monkeypatch, store, model)

    assert step_names(result) == ["load-run", "prepare", "model-0", "finish", "learn-plan", "learn"]
    assert chat_was_free_while_learning == [True]  # the user can already send the next message
    assert store.applied[0][0]["add"] == [{"kind": "fact", "text": "Is vegetarian"}]
    assert json.loads(result.result or "null") == {"status": "done"}


def test_a_chat_with_nothing_worth_remembering_costs_no_extra_model_call(monkeypatch):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4"))
    result = start(monkeypatch, store, model)

    assert step_names(result) == ["load-run", "prepare", "model-0", "finish", "learn-plan"]
    assert len(model.requests) == 1


def test_learning_that_goes_wrong_never_changes_the_answer_the_user_got(monkeypatch):
    store = FakeChatStore(REMEMBER_CHAT)
    model = ScriptedModel(model_reply("Noted."), KeyError("bug in the learning step"))
    result = start(monkeypatch, store, model)

    assert result.status.name == "SUCCEEDED"
    assert json.loads(result.result or "null") == {"status": "done"}
    assert store.messages[2]["content"] == "Noted."
    assert store.outcome is not None and store.outcome["status"] == "done"


def test_a_run_that_gave_no_answer_learns_nothing(monkeypatch):
    store = FakeChatStore(REMEMBER_CHAT)
    model = ScriptedModel(ModelRefused(Failure.BAD_KEY))
    result = start(monkeypatch, store, model)

    assert "learn-plan" not in step_names(result)


def test_a_run_that_an_interrupt_cut_off_learns_nothing(monkeypatch):
    store = FakeChatStore(REMEMBER_CHAT)
    store.chat["active_run_id"] = "r-newer"
    model = ScriptedModel()
    result = start(monkeypatch, store, model)

    assert json.loads(result.result or "null")["error"] == "superseded"
    assert "learn-plan" not in step_names(result)
    assert store.chat["active_run_id"] == "r-newer"  # and the newer run's hold was left alone
