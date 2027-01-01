"""The loop when the model uses tools: rounds, results, limits, interrupts and resuming."""

from datetime import UTC, datetime, timedelta

import pytest

from gmap.domain.command_handlers.loop import run_agent
from gmap.domain.command_handlers.tools.current_time_tool import current_time_tool
from gmap.domain.command_handlers.tools.toolbox import Tool, Toolbox
from gmap.domain.exceptions.agent_exceptions import ModelRefused
from gmap.domain.model.context import MISSING_RESULT, WRAP_UP_INSTRUCTION, ContextPolicy
from gmap.domain.model.run import Failure
from gmap.domain.model.tool import ToolSpec
from tests.fakes import FakeChatStore, InlineSteps, ScriptedModel, model_reply, tool_reply

START = datetime(2026, 12, 31, 0, 30, tzinfo=UTC)
CHAT = [("user", "what time is it in Tokyo and Sydney?", 10)]
TOKYO = ("get_current_time", '{"timezone": "Asia/Tokyo"}')
SYDNEY = ("get_current_time", '{"timezone": "Australia/Sydney"}')


class Clock:
    def __init__(self) -> None:
        self.time = START

    def __call__(self) -> datetime:
        return self.time


def go(store, model, steps=None, clock=None, tools=None, **policy):
    clock = clock or Clock()
    steps = steps or InlineSteps()
    toolbox = Toolbox(tools or (current_time_tool(clock),), store)
    outcome = run_agent(
        store.run, store, model, steps, ContextPolicy(**policy), toolbox=toolbox, now=clock
    )
    return outcome, steps


def test_the_model_gets_its_results_and_then_answers():
    store = FakeChatStore(CHAT)
    model = ScriptedModel(tool_reply(TOKYO, SYDNEY), model_reply("09:30 and 11:30."))
    outcome, steps = go(store, model)

    assert steps.names == ["prepare", "model-0", "tool-0-0", "tool-0-1", "model-1"]
    assert outcome["status"] == "done"
    assert outcome.get("reply_seq") == 3
    assert outcome.get("tool_calls") == 2
    assert "hit_limit" not in outcome
    asked, tokyo, sydney = model.requests[1][2:]
    assert asked["reasoning"] == "thinking"
    assert [c["id"] for c in asked["tool_calls"]] == ["call-0", "call-1"]
    assert (tokyo["call_id"], sydney["call_id"]) == ("call-0", "call-1")
    assert "09:30" in tokyo["content"] and "11:30" in sydney["content"]
    assert model.tools == [["get_current_time"]] * 2
    assert model.may_use_tools == [True, True]


def test_without_a_toolbox_the_model_is_offered_no_tools_and_cannot_use_any():
    store = FakeChatStore(CHAT)
    model = ScriptedModel(tool_reply(TOKYO, text="Let me look."))
    outcome = run_agent(store.run, store, model, InlineSteps(), now=Clock())
    assert outcome["status"] == "done"
    assert model.tools == [[]]
    assert "tool_calls" not in store.messages[2]


def test_the_usage_of_every_round_is_added_up():
    model = ScriptedModel(
        tool_reply(TOKYO, prompt=1_000, completion=50, reasoning=20),
        model_reply("ok", prompt=1_100, completion=30, reasoning=10),
    )
    outcome, _ = go(FakeChatStore(CHAT), model)
    assert outcome.get("usage") == {
        "prompt_tokens": 2_100,
        "cache_hit_tokens": 0,
        "completion_tokens": 80,
        "reasoning_tokens": 30,
    }


def test_a_run_that_fails_later_still_says_what_it_used():
    model = ScriptedModel(tool_reply(TOKYO, prompt=1_000), ModelRefused(Failure.NO_BALANCE))
    outcome, _ = go(FakeChatStore(CHAT), model)
    assert outcome.get("error") == Failure.NO_BALANCE
    assert outcome.get("stopped_at") == "model-1"
    assert outcome.get("usage", {}).get("prompt_tokens") == 1_000


def test_thinking_counts_towards_the_size_of_the_chat_because_it_is_sent_back():
    store = FakeChatStore(CHAT)
    go(store, ScriptedModel(model_reply("ok", prompt=1_000, completion=50, reasoning=20)))
    assert store.chat["ctx_tokens"] == 1_000 + 50 + 6


def test_results_that_make_the_request_too_large_stop_the_run():
    store = FakeChatStore(CHAT)
    big = Tool(
        ToolSpec(name="big", description="", parameters={"type": "object"}),
        lambda arguments, context: "a" * 10_000,  # 3,000 tokens
    )
    model = ScriptedModel(tool_reply(("big", "{}"), prompt=1_000))
    outcome, _ = go(store, model, tools=(big,), compact_at=2_000, keep_recent=50, hard_limit=3_000)
    assert outcome.get("error") == Failure.CONTEXT_TOO_LARGE
    assert len(model.requests) == 1


# --- replies that are not what they should be ----------------------------------------------


def test_a_call_that_was_cut_off_by_the_output_limit_is_never_run():
    store = FakeChatStore(CHAT)
    cut = tool_reply(TOKYO, text="Let me look")
    cut["finish_reason"] = "length"
    outcome, steps = go(store, ScriptedModel(cut))
    assert steps.names == ["prepare", "model-0"]
    assert outcome["status"] == "done"
    assert store.messages[2].get("truncated") is True
    assert "tool_calls" not in store.messages[2]


def test_a_tool_that_crashes_does_not_end_the_run():
    def crash(arguments, context):
        raise RuntimeError("bug")

    store = FakeChatStore(CHAT)
    broken = Tool(ToolSpec(name="broken", description="", parameters={"type": "object"}), crash)
    model = ScriptedModel(tool_reply(("broken", "{}")), model_reply("Sorry, that did not work."))
    outcome, _ = go(store, model, tools=(broken,))
    assert outcome["status"] == "done"
    last = model.requests[1][-1]
    assert (last["content"], last["is_error"]) == (MISSING_RESULT, True)


# --- limits ------------------------------------------------------------------------------


def test_after_the_last_round_the_model_has_to_answer_without_tools():
    store = FakeChatStore(CHAT)
    model = ScriptedModel(tool_reply(TOKYO), tool_reply(TOKYO), model_reply("As far as I got."))
    outcome, _ = go(store, model, max_rounds=2)

    assert outcome["status"] == "done"
    assert outcome.get("hit_limit") is True
    assert model.may_use_tools == [True, True, False]
    assert model.requests[2][-1] == {"role": "user", "content": WRAP_UP_INSTRUCTION}
    assert all(WRAP_UP_INSTRUCTION not in m["content"] for m in store.messages.values())


def test_a_run_that_has_taken_too_long_wraps_up():
    clock = Clock()
    model = ScriptedModel(tool_reply(TOKYO), model_reply("As far as I got."))
    model.on_call = lambda: setattr(clock, "time", clock.time + timedelta(minutes=16))
    outcome, _ = go(FakeChatStore(CHAT), model, clock=clock)
    assert outcome.get("hit_limit") is True
    assert model.may_use_tools == [True, False]


def test_a_model_that_asks_for_a_tool_when_told_not_to_gets_none():
    store = FakeChatStore(CHAT)
    model = ScriptedModel(tool_reply(TOKYO), tool_reply(TOKYO))
    outcome, steps = go(store, model, max_rounds=1)
    assert steps.names[-1] == "model-1"
    assert outcome.get("error") == Failure.MODEL_REFUSED


# --- interrupts --------------------------------------------------------------------------


def test_an_interrupt_while_a_tool_runs_keeps_its_result_and_starts_nothing_more():
    store = FakeChatStore(CHAT)

    def interrupted(arguments, context):
        store.chat["active_run_id"] = "r-newer"
        return "done"

    slow = Tool(ToolSpec(name="slow", description="", parameters={"type": "object"}), interrupted)
    model = ScriptedModel(tool_reply(("slow", "{}"), ("slow", "{}")))
    outcome, _ = go(store, model, tools=(slow,))

    assert outcome.get("error") == Failure.SUPERSEDED
    assert outcome.get("stopped_at") == "tool-0-1"
    assert list(store.results) == [(2, 0)]
    assert len(model.requests) == 1


# --- resuming ----------------------------------------------------------------------------


def test_a_resumed_run_repeats_neither_the_model_nor_the_tools():
    store = FakeChatStore(CHAT)
    first, steps = go(store, ScriptedModel(tool_reply(TOKYO), model_reply("09:30.")))
    replay = ScriptedModel()
    second, _ = go(store, replay, InlineSteps(saved=steps.saved))
    assert second == first
    assert replay.requests == []


@pytest.mark.parametrize("lost", ["model-0", "tool-0-0", "model-1"])
def test_a_step_that_saved_its_work_but_crashed_before_its_checkpoint_does_not_repeat_it(lost):
    store = FakeChatStore(CHAT)
    _, steps = go(store, ScriptedModel(tool_reply(TOKYO), model_reply("09:30.")))
    saved = dict(steps.saved)
    del saved[lost]
    replay = ScriptedModel()
    outcome, _ = go(store, replay, InlineSteps(saved=saved))
    assert outcome["status"] == "done"
    assert outcome.get("reply_seq") == 3
    assert replay.requests == []
    assert (sorted(store.messages), list(store.results)) == ([1, 2, 3], [(2, 0)])


# --- summaries ---------------------------------------------------------------------------


def big_chat() -> FakeChatStore:
    return FakeChatStore([("user", "a", 40), ("assistant", "b", 40), ("user", "c", 40)])


def test_the_summary_request_comes_with_the_same_tools_so_the_cache_still_fits():
    model = ScriptedModel(model_reply("Summary."), model_reply("ok"))
    outcome, _ = go(big_chat(), model, compact_at=100, keep_recent=50, hard_limit=5_000)
    assert outcome["compacted"] is True
    assert model.tools == [["get_current_time"]] * 2
    assert model.may_use_tools == [True, True]


def test_a_summary_that_asks_for_a_tool_instead_is_thrown_away():
    store = big_chat()
    model = ScriptedModel(tool_reply(TOKYO, text="Let me check."), model_reply("ok"))
    outcome, _ = go(store, model, compact_at=100, keep_recent=50, hard_limit=5_000)
    assert outcome["status"] == "done"
    assert outcome["compacted"] is False
    assert store.saved_summaries == []
