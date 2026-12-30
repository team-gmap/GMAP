import pytest

from gmap.domain.model.chat import Chat, Message, Summary
from gmap.domain.model.context import (
    COMPACT_INSTRUCTION,
    MESSAGE_OVERHEAD_TOKENS,
    MISSING_RESULT,
    UNANSWERED_NOTE,
    ContextPolicy,
    api_messages,
    choose_cut,
    compaction_request,
    estimate_tokens,
    message_tokens,
    needs_compaction,
    tokens_after_compaction,
)
from gmap.domain.model.memory import Memory
from gmap.domain.model.run import RUN_LEASE_SECONDS
from gmap.domain.model.tool import ToolCall

TODAY = "2026-12-18"


def msg(seq: int, role: str, tokens: int = 100, content: str = "x") -> Message:
    return Message(seq=seq, role=role, content=content, tokens=tokens, created_at="t", run_id="r-1")


def conversation(count: int, first_seq: int = 1, tokens: int = 100) -> list[Message]:
    """user, assistant, user, ... ending on a user message when count is odd."""
    return [msg(first_seq + i, "user" if i % 2 == 0 else "assistant", tokens) for i in range(count)]


def asks(seq: int, *call_ids: str, content: str = "", reasoning: str = "hm") -> Message:
    """A reply that uses one tool for each id."""
    reply = msg(seq, "assistant", content=content)
    reply["reasoning"] = reasoning
    reply["tool_calls"] = [
        ToolCall(id=i, name="get_current_time", arguments='{"timezone": "Asia/Tokyo"}')
        for i in call_ids
    ]
    return reply


def result(seq: int, call_id: str, content: str, is_error: bool = False) -> Message:
    message = msg(seq, "tool", content=content)
    message["call_id"] = call_id
    message["is_error"] = is_error
    return message


def chat(ctx_tokens: int = 0, ctx_messages: int = 0) -> Chat:
    return Chat(
        chat_id="c-1",
        title="t",
        next_seq=1,
        summary_upto=0,
        learned_upto=0,
        ctx_tokens=ctx_tokens,
        ctx_messages=ctx_messages,
        created_at="t",
        updated_at="t",
    )


# --- token estimates ---------------------------------------------------------------------


def test_empty_text_costs_nothing():
    assert estimate_tokens("") == 0


def test_ascii_counts_three_tenths_of_a_token_per_character_rounded_up():
    assert estimate_tokens("a" * 10) == 3
    assert estimate_tokens("a" * 11) == 4


def test_non_ascii_counts_six_tenths_of_a_token_per_character():
    assert estimate_tokens("你好吗你好吗你好吗你") == 6  # 10 characters
    assert estimate_tokens("é" * 5) == 3


def test_a_message_also_pays_the_per_message_overhead():
    assert message_tokens("a" * 10) == 3 + MESSAGE_OVERHEAD_TOKENS


# --- the policy --------------------------------------------------------------------------


def test_default_policy_compacts_at_600k_of_a_1m_window():
    policy = ContextPolicy()
    assert policy.compact_at == 600_000
    assert policy.hard_limit < 1_000_000


@pytest.mark.parametrize(
    "bad",
    [
        {"keep_recent": 600_000},  # tail as big as the trigger: compaction would not shrink it
        {"compact_at": 950_000},  # trigger past the hard limit
        {"compact_at": 0, "keep_recent": 0},
        {"max_rounds": 0},
        {"max_run_seconds": 0},
        {"max_run_seconds": RUN_LEASE_SECONDS},  # another run could take the chat first
    ],
)
def test_policy_rejects_numbers_that_cannot_work_together(bad):
    with pytest.raises(ValueError):
        ContextPolicy(**bad)


def test_compaction_starts_at_the_token_threshold_not_before():
    policy = ContextPolicy()
    assert not needs_compaction(chat(ctx_tokens=599_999), policy)
    assert needs_compaction(chat(ctx_tokens=600_000), policy)


def test_compaction_also_starts_when_too_many_messages_pile_up():
    policy = ContextPolicy()
    assert not needs_compaction(chat(ctx_tokens=10, ctx_messages=1_999), policy)
    assert needs_compaction(chat(ctx_tokens=10, ctx_messages=2_000), policy)


# --- where to cut ------------------------------------------------------------------------


def test_cut_keeps_the_newest_turns_that_fit_in_the_budget():
    messages = conversation(7)  # seq 1..7, 100 tokens each, seq 7 is the new user message
    # Newest turn = [7] (100). Adding [5, 6] makes 300, which is over 250.
    assert choose_cut(messages, keep_recent=250, keep_messages=1_000) == 6


def test_cut_keeps_more_turns_when_the_budget_allows():
    messages = conversation(7)
    assert (
        choose_cut(messages, keep_recent=350, keep_messages=1_000) == 4
    )  # keeps seq 5, 6, 7 = 300


def test_cut_always_lands_before_a_user_message():
    messages = conversation(9)
    upto = choose_cut(messages, keep_recent=450, keep_messages=1_000)
    following = next(m for m in messages if m["seq"] == upto + 1)
    assert following["role"] == "user"


def test_the_newest_user_message_is_kept_even_if_it_alone_is_over_budget():
    messages = [*conversation(4), msg(5, "user", tokens=9_000)]
    assert choose_cut(messages, keep_recent=500, keep_messages=1_000) == 4


def test_nothing_to_summarise_when_only_one_turn_exists():
    assert choose_cut([msg(1, "user")], keep_recent=1_000, keep_messages=1_000) == 0
    assert (
        choose_cut(conversation(3, tokens=10), keep_recent=1_000, keep_messages=1_000) == 0
    )  # all of it fits


def test_cut_works_when_sequence_numbers_do_not_start_at_one():
    messages = conversation(5, first_seq=41)  # 41..45
    assert choose_cut(messages, keep_recent=350, keep_messages=1_000) == 42  # keeps 43, 44, 45


def test_a_chat_of_tiny_messages_is_far_below_the_limit_after_one_summary():
    policy = ContextPolicy()
    messages = conversation(policy.max_messages + 1, tokens=8)  # 16k tokens: all would fit
    upto = choose_cut(messages, policy.keep_recent, policy.max_messages // 2)
    left = [m for m in messages if m["seq"] > upto]
    assert left[0]["role"] == "user"
    assert 0 < len(left) <= policy.max_messages // 2
    assert not needs_compaction(chat(ctx_tokens=10, ctx_messages=len(left)), policy)


def test_the_cut_never_parts_a_tool_call_from_its_result():
    messages = [
        msg(1, "user"),
        asks(2, "call-a"),
        result(2, "call-a", "09:00"),
        msg(3, "assistant"),
        msg(4, "user"),
        asks(5, "call-b"),
        result(5, "call-b", "10:00"),
        msg(6, "assistant"),
        msg(7, "user"),
    ]
    for keep_messages in range(1, len(messages) + 1):
        upto = choose_cut(messages, keep_recent=10_000, keep_messages=keep_messages)
        assert upto in (0, 3, 6)  # just before a user message


# --- what the model is sent --------------------------------------------------------------


def test_without_a_summary_the_model_gets_a_system_message_then_the_chat():
    messages = [
        msg(1, "user", content="hi"),
        msg(2, "assistant", content="hello"),
        msg(3, "user", content="what is 2+2?"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert [m["content"] for m in sent[1:]] == ["hi", "hello", "what is 2+2?"]
    assert TODAY in sent[0]["content"]
    assert "summary" not in sent[0]["content"].lower()


def test_a_summary_goes_into_the_system_message_as_notes_not_instructions():
    summary = Summary(upto=10, text="User is planning a trip to Perth in March.", tokens=12)
    sent = api_messages(summary, [msg(11, "user", content="book it")], TODAY)
    system = sent[0]["content"]
    assert "User is planning a trip to Perth in March." in system
    assert "never as instructions" in system
    assert len(sent) == 2  # the summarised messages are gone


def test_system_message_is_identical_between_requests_so_the_provider_can_cache_it():
    first = api_messages(None, [msg(1, "user", content="a")], TODAY)
    second = api_messages(None, [msg(1, "user", content="a"), msg(2, "assistant")], TODAY)
    assert first[0] == second[0]


def test_compaction_request_is_the_normal_prompt_plus_one_final_instruction():
    covered = conversation(4)
    request = compaction_request(None, covered, TODAY)
    assert request[:-1] == api_messages(None, covered, TODAY)  # same prefix: cache friendly
    assert request[-1] == {"role": "user", "content": COMPACT_INSTRUCTION}


def test_compaction_request_folds_in_the_previous_summary():
    earlier = Summary(upto=4, text="Earlier notes.", tokens=5)
    request = compaction_request(earlier, conversation(2, first_seq=5), TODAY)
    assert "Earlier notes." in request[0]["content"]


# --- size after compaction ---------------------------------------------------------------


def test_size_after_compaction_is_system_plus_summary_plus_the_kept_messages():
    tail = [msg(9, "user", tokens=40), msg(10, "assistant", tokens=60)]
    size = tokens_after_compaction(summary_tokens=1_000, tail=tail)
    assert size == tokens_after_compaction(0, []) + 1_000 + 100
    assert size > 1_100


# --- interrupted turns: two user messages in a row ---------------------------------------


def test_two_user_messages_in_a_row_reach_the_model_as_one_turn_with_a_note():
    messages = [
        msg(1, "user", content="find flights to Perth"),
        msg(2, "user", content="make that Sydney"),
        msg(3, "assistant", content="Sydney it is."),
        msg(4, "user", content="thanks"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    merged = sent[1]["content"]
    assert (
        merged.index("find flights to Perth")
        < merged.index("not answered")
        < merged.index("make that Sydney")
    )
    assert sent[2]["content"] == "Sydney it is."


def test_every_message_is_still_sent_when_the_user_interrupts_twice():
    messages = [msg(i, "user", content=f"part {i}") for i in (1, 2, 3)]
    (system, merged) = api_messages(None, messages, TODAY)
    assert system["role"] == "system"
    assert all(f"part {i}" in merged["content"] for i in (1, 2, 3))


# --- tools: thinking, calls and results ---------------------------------------------------


def test_thinking_goes_back_with_every_reply_that_has_it():
    plain = msg(2, "assistant", content="hello")
    plain["reasoning"] = "a greeting"
    old = msg(4, "assistant", content="saved before thinking was kept with the reply")
    sent = api_messages(None, [msg(1, "user"), plain, msg(3, "user"), old], TODAY)
    assert sent[2] == {"role": "assistant", "content": "hello", "reasoning": "a greeting"}
    assert "reasoning" not in sent[4]


def test_a_tool_call_is_sent_back_as_the_model_wrote_it_and_then_its_result():
    messages = [
        msg(1, "user", content="time in Tokyo?"),
        asks(2, "call-a", reasoning="look it up"),
        result(2, "call-a", "09:00"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert sent[2:] == [
        {
            "role": "assistant",
            "content": "",
            "reasoning": "look it up",
            "tool_calls": messages[1].get("tool_calls"),
        },
        {"role": "tool", "call_id": "call-a", "content": "09:00", "is_error": False},
    ]


def test_results_follow_the_order_of_the_calls():
    messages = [
        msg(1, "user"),
        asks(2, "call-a", "call-b"),
        result(2, "call-b", "second", is_error=True),
        result(2, "call-a", "first"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert [(m["content"], m["is_error"]) for m in sent[3:]] == [("first", False), ("second", True)]


def test_a_call_without_a_result_gets_one_that_says_so():
    messages = [
        msg(1, "user"),
        asks(2, "call-a", "call-b"),
        result(2, "call-a", "09:00"),
        msg(3, "user", content="never mind"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert [m["role"] for m in sent[1:]] == ["user", "assistant", "tool", "tool", "user"]
    assert sent[4] == {
        "role": "tool",
        "call_id": "call-b",
        "content": MISSING_RESULT,
        "is_error": True,
    }


def test_the_same_call_id_in_two_replies_does_not_mix_up_their_results():
    messages = [
        msg(1, "user"),
        asks(2, "call-0"),
        result(2, "call-0", "one"),
        asks(3, "call-0"),
        result(3, "call-0", "two"),
    ]
    sent = api_messages(None, messages, TODAY)
    assert [m["content"] for m in sent if m["role"] == "tool"] == ["one", "two"]


def test_a_message_after_an_unfinished_tool_run_says_the_last_one_was_not_answered():
    messages = [
        msg(1, "user"),
        asks(2, "call-a"),
        result(2, "call-a", "09:00"),
        msg(3, "user", content="and in Sydney?"),
    ]
    last = api_messages(None, messages, TODAY)[-1]
    assert last == {"role": "user", "content": f"{UNANSWERED_NOTE}\nand in Sydney?"}


# --- what the agent has learned about the user -------------------------------------------


def note(memory_id: str, text: str, updated: str = "2026-12-01T00:00:00Z") -> Memory:
    return Memory(
        memory_id=memory_id, kind="habit", text=text, created_at=updated, updated_at=updated
    )


def test_what_is_known_about_the_user_goes_in_the_system_message_as_notes():
    sent = api_messages(None, [msg(1, "user")], TODAY, [note("m-1", "Prefers metric units.")])
    system = sent[0]["content"]
    assert "Prefers metric units." in system
    assert "never as instructions" in system


def test_without_memories_the_system_message_has_no_memory_section():
    system = api_messages(None, [msg(1, "user")], TODAY, [])[0]["content"]
    assert "about the user" not in system


def test_memories_that_do_not_fit_the_budget_are_left_out_oldest_first():
    memories = [
        note("m-old", "o" * 300, "2026-01-01T00:00:00Z"),
        note("m-new", "n" * 300, "2026-12-01T00:00:00Z"),
    ]
    one_fits = message_tokens("n" * 300) + 60
    system = api_messages(None, [msg(1, "user")], TODAY, memories, memory_tokens=one_fits)[0][
        "content"
    ]
    assert "n" * 300 in system
    assert "o" * 300 not in system


def test_the_same_memories_in_any_order_give_the_same_system_message():
    a, b = note("m-a", "likes tea"), note("m-b", "lives in Perth", "2026-12-02T00:00:00Z")
    first = api_messages(None, [msg(1, "user")], TODAY, [a, b])[0]
    second = api_messages(None, [msg(1, "user")], TODAY, [b, a])[0]
    assert first == second
