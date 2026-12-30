from datetime import UTC, datetime

import pytest

from gmap.domain.command_handlers.loop import run_agent
from gmap.domain.exceptions.agent_exceptions import ModelRefused, ModelUnavailable
from gmap.domain.model.chat import Message
from gmap.domain.model.context import COMPACT_INSTRUCTION, ContextPolicy
from gmap.domain.model.memory import Memory
from gmap.domain.model.run import Failure
from tests.fakes import FakeChatStore, InlineSteps, ScriptedModel, model_reply

NOW = datetime(2026, 12, 18, 9, 30, tzinfo=UTC)
SMALL_CHAT = [("user", "hi", 10), ("assistant", "hello", 10), ("user", "what is 2+2?", 10)]
# Seven messages of 100k tokens: 700k in all, over the 600k threshold.
BIG_CHAT = [("user" if i % 2 == 0 else "assistant", f"message {i + 1}", 100_000) for i in range(7)]


def go(store: FakeChatStore, model: ScriptedModel, steps: InlineSteps | None = None, **policy):
    steps = steps or InlineSteps()
    outcome = run_agent(store.run, store, model, steps, ContextPolicy(**policy), now=lambda: NOW)
    return outcome, steps


# --- an ordinary reply -------------------------------------------------------------------


def test_the_reply_is_saved_right_after_the_users_message():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4", prompt=1_200, completion=30, reasoning=20))
    outcome, _ = go(store, model)

    assert outcome["status"] == "done"
    assert outcome.get("reply_seq") == 4
    assert store.messages[4]["role"] == "assistant"
    assert store.messages[4]["content"] == "4"
    assert store.chat["next_seq"] == 5


def test_the_model_is_sent_the_chat_so_far_with_a_system_message_first():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4"))
    go(store, model)

    sent = model.requests[0]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert [m["content"] for m in sent[1:]] == ["hi", "hello", "what is 2+2?"]
    assert "2026-12-18" in sent[0]["content"]
    assert model.max_tokens == [ContextPolicy().reply_max]


def test_after_a_reply_the_chat_size_is_what_the_model_reported():
    store = FakeChatStore(SMALL_CHAT)
    # 1,200 tokens went in; of the 30 it wrote, 20 were thinking, so 10 are the visible answer.
    model = ScriptedModel(model_reply("4", prompt=1_200, completion=30, reasoning=20))
    go(store, model)

    assert store.messages[4]["tokens"] == 10 + 6  # answer plus the per-message overhead
    assert store.chat["ctx_tokens"] == 1_200 + 10 + 6


def test_a_reply_cut_short_by_the_output_limit_is_kept_and_marked():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("A long answer that stops mid-sen", finish="length"))
    outcome, _ = go(store, model)

    assert outcome["status"] == "done"
    assert store.messages[4].get("truncated") is True


def test_a_reply_with_no_text_because_thinking_used_the_whole_budget_fails_clearly():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("", finish="length"))
    outcome, _ = go(store, model)

    assert outcome["status"] == "failed"
    assert outcome.get("error") == Failure.REPLY_TOO_LONG
    assert 4 not in store.messages


# --- when the model cannot help ----------------------------------------------------------


@pytest.mark.parametrize("code", [Failure.NO_KEY, Failure.BAD_KEY, Failure.NO_BALANCE])
def test_a_refusal_ends_the_run_with_its_reason_and_saves_nothing(code):
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(ModelRefused(code))
    outcome, _ = go(store, model)

    assert outcome == {
        "status": "failed",
        "compacted": False,
        "error": code,
        "stopped_at": "model-0",
    }
    assert 4 not in store.messages
    assert len(model.requests) == 1  # asking again would not help


def test_a_temporary_failure_is_tried_again():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(ModelUnavailable(), model_reply("4"))
    outcome, _ = go(store, model)

    assert outcome["status"] == "done"
    assert len(model.requests) == 2
    assert store.messages[4]["content"] == "4"


def test_a_model_that_stays_down_fails_the_run_after_three_attempts():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(ModelUnavailable(), ModelUnavailable(), ModelUnavailable())
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.MODEL_UNAVAILABLE
    assert len(model.requests) == 3


def test_a_bug_inside_a_step_ends_the_run_as_an_internal_error():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(KeyError("oops"))
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.INTERNAL


# --- compaction --------------------------------------------------------------------------


def test_nothing_is_summarised_while_the_chat_is_below_the_threshold():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4"))
    outcome, steps = go(store, model)

    assert len(model.requests) == 1
    assert outcome["compacted"] is False
    assert steps.names == ["prepare", "model-0"]


def test_at_the_threshold_old_messages_become_a_summary_before_the_reply():
    store = FakeChatStore(BIG_CHAT)
    summary = model_reply(
        "The user is planning a trip.", prompt=650_000, completion=500, reasoning=100
    )
    model = ScriptedModel(summary, model_reply("Sure.", prompt=100_500, completion=10, reasoning=0))
    outcome, steps = go(store, model)

    assert outcome["status"] == "done"
    assert outcome["compacted"] is True
    assert steps.names == ["prepare", "compact", "model-0"]

    # The first request asks for the summary of messages 1-6 (seq 7 is the newest user turn).
    asked = model.requests[0]
    assert asked[-1] == {"role": "user", "content": COMPACT_INSTRUCTION}
    assert [m["content"] for m in asked[1:-1]] == [f"message {i}" for i in range(1, 7)]
    assert model.max_tokens[0] == ContextPolicy().summary_max

    saved, ctx_tokens, ctx_messages = store.saved_summaries[0]
    assert saved["upto"] == 6
    assert saved["text"] == "The user is planning a trip."
    assert saved["tokens"] == 400  # 500 written, 100 of them thinking
    assert 100_400 < ctx_tokens < 101_000  # summary plus the one message kept
    assert ctx_messages == 1

    # The reply request then carries the summary and only what came after it.
    reply_request = model.requests[1]
    assert "The user is planning a trip." in reply_request[0]["content"]
    assert [m["content"] for m in reply_request[1:]] == ["message 7"]


def test_the_original_messages_stay_in_the_history_after_compaction():
    store = FakeChatStore(BIG_CHAT)
    model = ScriptedModel(model_reply("Summary."), model_reply("Sure."))
    go(store, model)

    assert [store.messages[i]["content"] for i in range(1, 8)] == [
        f"message {i}" for i in range(1, 8)
    ]


def test_a_run_that_loses_the_chat_while_a_summary_is_written_stops_there():
    store = FakeChatStore(BIG_CHAT)
    model = ScriptedModel(model_reply("Summary."), model_reply("Sure."))
    model.on_call = lambda: store.chat.update(active_run_id="r-someone-else")
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.SUPERSEDED
    assert store.saved_summaries == []
    assert len(model.requests) == 1  # no reply is asked for after that


def test_a_refused_key_during_compaction_ends_the_run_without_a_second_doomed_call():
    store = FakeChatStore(BIG_CHAT)
    model = ScriptedModel(ModelRefused(Failure.BAD_KEY))
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.BAD_KEY
    assert len(model.requests) == 1


def test_a_summary_that_hit_the_output_limit_is_thrown_away_and_the_chat_carries_on():
    store = FakeChatStore(BIG_CHAT)
    model = ScriptedModel(model_reply("Half a summ", finish="length"), model_reply("Sure."))
    outcome, _ = go(store, model)

    assert outcome["status"] == "done"
    assert outcome["compacted"] is False
    assert store.saved_summaries == []
    assert len(model.requests[1]) == 1 + 7  # the reply still has all seven messages


def test_if_compaction_fails_and_the_chat_is_over_the_hard_limit_the_run_stops():
    store = FakeChatStore([*BIG_CHAT[:6], ("user", "message 7", 400_000)])  # 1,000,000 tokens
    model = ScriptedModel(ModelUnavailable(), ModelUnavailable(), ModelUnavailable())
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.CONTEXT_TOO_LARGE
    assert all(r[-1]["content"] == COMPACT_INSTRUCTION for r in model.requests)  # never a reply
    assert 8 not in store.messages


def test_the_trigger_and_sizes_come_from_the_policy():
    store = FakeChatStore([("user", "a", 40), ("assistant", "b", 40), ("user", "c", 40)])
    model = ScriptedModel(model_reply("Short summary."), model_reply("ok"))
    outcome, _ = go(store, model, compact_at=100, keep_recent=50, hard_limit=500)

    assert outcome["compacted"] is True
    assert store.saved_summaries[0][0]["upto"] == 2


# --- sharing a chat, and repeating work --------------------------------------------------


def test_a_run_that_no_longer_holds_the_chat_writes_nothing():
    store = FakeChatStore(SMALL_CHAT)
    store.chat["active_run_id"] = "r-someone-else"
    model = ScriptedModel()
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.SUPERSEDED
    assert model.requests == []  # it did not even spend a model call
    assert 4 not in store.messages


def test_a_run_that_loses_the_chat_while_the_model_is_thinking_drops_its_answer():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4"))
    model.on_call = lambda: store.chat.update(active_run_id="r-someone-else")
    outcome, _ = go(store, model)

    assert outcome.get("error") == Failure.SUPERSEDED
    assert 4 not in store.messages
    assert model.script != []  # it was stopped while writing, not asked to finish first
    assert len(model.requests) == 1  # and not asked again


def test_a_failed_look_at_the_chat_does_not_throw_a_good_answer_away():
    store = FakeChatStore(SMALL_CHAT)
    model = ScriptedModel(model_reply("4"))
    real_load_chat = store.load_chat

    def database_hiccup(run):
        store.load_chat = real_load_chat  # only the look in the middle of the answer fails
        raise ConnectionError("no answer from the database")

    model.on_call = lambda: setattr(store, "load_chat", database_hiccup)
    outcome, _ = go(store, model)

    assert outcome["status"] == "done"
    assert store.messages[4]["content"] == "4"


def test_a_resumed_run_takes_saved_results_and_does_not_ask_the_model_again():
    store = FakeChatStore(SMALL_CHAT)
    first_model = ScriptedModel(model_reply("4"))
    first, steps = go(store, first_model)

    replay_model = ScriptedModel()  # asked at all => the test fails
    second, _ = go(store, replay_model, InlineSteps(saved=steps.saved))

    assert second == first
    assert replay_model.requests == []


def test_a_step_that_ran_twice_saves_one_answer_and_does_not_ask_the_model_again():
    store = FakeChatStore(SMALL_CHAT)
    go(store, ScriptedModel(model_reply("4")))

    # The first run saved its answer but crashed before the step result was recorded.
    again = ScriptedModel()
    outcome, _ = go(store, again, InlineSteps())

    assert outcome["status"] == "done"
    assert outcome.get("reply_seq") == 4
    assert again.requests == []
    assert sorted(store.messages) == [1, 2, 3, 4]


@pytest.mark.parametrize(
    ("setup", "expected_step"),
    [
        ("owner_lost", "prepare"),
        ("compaction_key_refused", "compact"),
        ("reply_refused", "model-0"),
    ],
)
def test_a_failed_run_says_which_step_it_stopped_at(setup, expected_step):
    store = FakeChatStore(BIG_CHAT if setup == "compaction_key_refused" else SMALL_CHAT)
    if setup == "owner_lost":
        store.chat["active_run_id"] = "r-someone-else"
    refusal = ModelRefused(Failure.BAD_KEY)
    outcome, _ = go(store, ScriptedModel(refusal))

    assert outcome["status"] == "failed"
    assert outcome.get("stopped_at") == expected_step


def test_a_run_that_worked_does_not_claim_to_have_stopped_anywhere():
    outcome, _ = go(FakeChatStore(SMALL_CHAT), ScriptedModel(model_reply("4")))
    assert "stopped_at" not in outcome


# --- what the agent knows about the user -------------------------------------------------


def memory(text: str):
    return Memory(memory_id="m-1", kind="habit", text=text, created_at="t", updated_at="t")


def test_the_notes_about_the_user_are_part_of_every_reply_request():
    store = FakeChatStore(SMALL_CHAT)
    store.memories = [memory("Prefers metric units.")]
    model = ScriptedModel(model_reply("ok"))
    go(store, model)

    assert "Prefers metric units." in model.requests[0][0]["content"]


def test_the_summary_request_carries_the_same_notes_so_its_prefix_is_shared():
    store = FakeChatStore(BIG_CHAT + [("user", "latest", 100)])
    store.memories = [memory("Prefers metric units.")]
    model = ScriptedModel(model_reply("the summary"), model_reply("answer"))
    go(store, model)

    assert "Prefers metric units." in model.requests[0][0]["content"]  # the summary request
    assert "Prefers metric units." in model.requests[1][0]["content"]  # the reply


# --- a run that lost the chat must not spend money ---------------------------------------


def test_a_run_that_lost_the_chat_after_preparing_never_calls_the_model():
    store = FakeChatStore(SMALL_CHAT)
    saved = {"prepare": {"owner": True, "compact": False, "today": "2026-12-18"}}
    store.chat["active_run_id"] = "r-newer"  # an interrupt took the chat meanwhile
    model = ScriptedModel()
    outcome, _ = go(store, model, InlineSteps(saved))

    assert model.requests == []
    assert outcome["status"] == "failed"
    assert outcome.get("error") == Failure.SUPERSEDED
    assert outcome.get("stopped_at") == "model-0"
    assert 4 not in store.messages


def test_the_message_that_interrupted_a_run_is_not_taken_for_its_answer():
    store = FakeChatStore(SMALL_CHAT)
    saved = {"prepare": {"owner": True, "compact": False, "today": "2026-12-18"}}
    # The interrupt's message sits where this run would have put its answer.
    store.messages[4] = Message(
        seq=4, role="user", content="never mind", tokens=10, created_at="t", run_id="r-newer"
    )
    store.chat["next_seq"] = 5
    store.chat["active_run_id"] = "r-newer"
    model = ScriptedModel()
    outcome, _ = go(store, model, InlineSteps(saved))

    assert model.requests == []
    assert outcome["status"] == "failed"
    assert outcome.get("error") == Failure.SUPERSEDED
    assert "reply_seq" not in outcome


def test_a_run_that_lost_the_chat_before_summarising_does_not_summarise():
    store = FakeChatStore(BIG_CHAT + [("user", "latest", 100)])
    saved = {"prepare": {"owner": True, "compact": True, "today": "2026-12-18"}}
    store.chat["active_run_id"] = "r-newer"
    model = ScriptedModel()
    outcome, _ = go(store, model, InlineSteps(saved))

    assert model.requests == []
    assert outcome.get("error") == Failure.SUPERSEDED
    assert outcome.get("stopped_at") == "compact"
