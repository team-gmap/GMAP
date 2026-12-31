"""Does DynamoChatStore behave as its ports promise, against something that speaks DynamoDB?

Runs against moto, which the team already uses, so it is part of the normal suite. moto is an
imitation of DynamoDB: a pass here is strong evidence, not proof. The real table is checked by
scripts/chat.py check against a deployed stack.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from moto import mock_aws

from gmap.adapters.dynamo_chats import DynamoChatStore, message_sk, owner_key
from gmap.domain.exceptions.agent_exceptions import StoreUnavailable, Superseded
from gmap.domain.exceptions.chat_exceptions import ChatBusy, ChatNotFound
from gmap.domain.model.chat import NewReply, Summary
from gmap.domain.model.memory import Learned, memory_id_for
from gmap.domain.model.run import RUN_LEASE_SECONDS, Failure, Outcome
from gmap.domain.model.tool import ToolCall, ToolResult

ALICE, BOB, SPACE = "alice-sub", "bob-sub", "personal"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def world():
    with mock_aws():
        boto: Any = boto3.resource("dynamodb", region_name="ap-southeast-2")
        table: Any = boto.create_table(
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
        clock = Clock()
        yield DynamoChatStore(table, clock), clock, table


def reply(text: str = "answer", ctx: int = 500, reasoning: str = "thought") -> NewReply:
    return NewReply(content=text, reasoning=reasoning, tokens=10, ctx_tokens=ctx, truncated=False)


def begin(store, user=ALICE, chat_id=None, run_id="r-1", content="hello there"):
    chat_id = chat_id or store.create_chat(user, SPACE)["chat_id"]
    seq = store.start_turn(user, SPACE, chat_id, run_id, content)
    return chat_id, seq, store.load_run(user, SPACE, run_id)


# --- chats and history -------------------------------------------------------------------


def test_chats_list_newest_first_and_page_with_before(world):
    store, clock, _ = world
    ids = []
    for _ in range(5):
        ids.append(store.create_chat(ALICE, SPACE)["chat_id"])
        clock.advance(1)
    import time

    time.sleep(0.01)
    first = store.list_chats(ALICE, SPACE, before=None, limit=3)
    assert [c["chat_id"] for c in first] == sorted(ids, reverse=True)[:3]
    rest = store.list_chats(ALICE, SPACE, before=first[-1]["chat_id"], limit=3)
    assert [c["chat_id"] for c in rest] == sorted(ids, reverse=True)[3:]


def test_one_user_cannot_see_or_read_anothers_chat(world):
    store, _, _ = world
    chat_id, _, _ = begin(store, ALICE)

    assert store.list_chats(BOB, SPACE, None, 10) == []
    with pytest.raises(ChatNotFound):
        store.read_messages(BOB, SPACE, chat_id, 0, 10)
    with pytest.raises(ChatNotFound):
        store.start_turn(BOB, SPACE, chat_id, "r-bob", "hi")
    with pytest.raises(LookupError):
        store.get_run(BOB, SPACE, "r-1")


def test_another_workspace_of_the_same_user_is_separate(world):
    store, _, _ = world
    chat_id, _, _ = begin(store, ALICE)
    with pytest.raises(ChatNotFound):
        store.read_messages(ALICE, "acme", chat_id, 0, 10)


def test_the_first_message_names_the_chat_and_counts_toward_its_size(world):
    store, _, _ = world
    chat_id, seq, _ = begin(store, content="Plan a trip to Perth\nin March please")

    assert seq == 1
    chat = store.list_chats(ALICE, SPACE, None, 10)[0]
    assert chat["title"] == "Plan a trip to Perth in March please"
    assert chat["next_seq"] == 2
    assert chat["ctx_messages"] == 1
    assert chat["ctx_tokens"] > 0
    assert chat["active_run_id"] == "r-1"


def test_messages_come_back_in_order_with_paging(world):
    store, _, _ = world
    chat_id, _, run = begin(store, content="m1")
    for i in range(2, 8):
        store.commit_reply(run, i, reply(f"a{i}"))
        run = {**run, "user_seq": i}  # type: ignore[assignment]

    page = store.read_messages(ALICE, SPACE, chat_id, after=0, limit=3)
    assert [m["seq"] for m in page["messages"]] == [1, 2, 3]
    assert page["has_more"] is True
    page = store.read_messages(ALICE, SPACE, chat_id, after=5, limit=3)
    assert [m["seq"] for m in page["messages"]] == [6, 7]
    assert page["has_more"] is False


# --- one writer at a time ----------------------------------------------------------------


def test_a_second_message_is_refused_while_a_reply_is_being_written(world):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    with pytest.raises(ChatBusy):
        store.start_turn(ALICE, SPACE, chat_id, "r-2", "again")


def test_the_chat_is_free_again_once_the_run_finishes(world):
    store, _, _ = world
    chat_id, _, run = begin(store)
    store.finish_run(run, Outcome(status="done", compacted=False, reply_seq=2))
    assert store.start_turn(ALICE, SPACE, chat_id, "r-2", "again") == 2


def test_a_run_that_went_quiet_loses_the_chat_after_its_lease(world):
    store, clock, _ = world
    chat_id, _, _ = begin(store)
    clock.advance(RUN_LEASE_SECONDS - 1)
    with pytest.raises(ChatBusy):
        store.start_turn(ALICE, SPACE, chat_id, "r-2", "again")
    clock.advance(2)
    assert store.start_turn(ALICE, SPACE, chat_id, "r-2", "again") == 2


def test_a_start_working_from_a_stale_read_loses_on_the_transaction_not_just_the_pre_check(
    world, monkeypatch
):
    store, _, _ = world
    chat_id = store.create_chat(ALICE, SPACE)["chat_id"]
    key = (owner_key(ALICE, SPACE), f"CHAT#{chat_id}")
    stale = store._get(*key)  # both starts read the chat before either writes
    store.start_turn(ALICE, SPACE, chat_id, "r-1", "first")

    real_get = store._get
    monkeypatch.setattr(
        store, "_get", lambda pk, sk: stale if (pk, sk) == key else real_get(pk, sk)
    )
    with pytest.raises(ChatBusy):
        store.start_turn(ALICE, SPACE, chat_id, "r-2", "second")
    monkeypatch.undo()

    messages = store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]
    assert [m["content"] for m in messages] == ["first"]
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"
    with pytest.raises(LookupError):
        store.get_run(ALICE, SPACE, "r-2")  # the losing start left nothing behind


def test_a_run_that_lost_the_chat_cannot_write_to_it(world):
    store, clock, _ = world
    chat_id, _, old_run = begin(store)
    clock.advance(RUN_LEASE_SECONDS + 1)
    store.start_turn(ALICE, SPACE, chat_id, "r-2", "newer message")

    with pytest.raises(Superseded):
        store.commit_reply(old_run, 2, reply("late answer"))
    with pytest.raises(Superseded):
        store.save_summary(
            old_run, Summary(upto=1, text="s", tokens=1), ctx_tokens=1, ctx_messages=0
        )
    texts = [m["content"] for m in store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]]
    assert "late answer" not in texts


def test_the_fence_alone_stops_a_run_that_is_not_the_holder(world):
    """Not through a clash of sequence numbers: the seq is free, the chat is just not ours."""
    store, _, table = world
    chat_id, seq, run = begin(store)
    table.update_item(
        Key={"pk": owner_key(ALICE, SPACE), "sk": f"CHAT#{chat_id}"},
        UpdateExpression="SET active_run_id = :other",
        ExpressionAttributeValues={":other": "r-other"},
    )
    with pytest.raises(Superseded):
        store.commit_reply(run, seq + 1, reply("not mine to write"))
    page = store.read_messages(ALICE, SPACE, chat_id, 0, 10)
    assert [m["seq"] for m in page["messages"]] == [1]


def test_a_run_that_let_go_of_the_chat_cannot_write_to_it_either(world):
    store, _, _ = world
    _, seq, run = begin(store)
    store.finish_run(run, Outcome(status="failed", compacted=False, error=Failure.INTERNAL))
    with pytest.raises(Superseded):
        store.commit_reply(run, seq + 1, reply("too late"))


# --- the reply ---------------------------------------------------------------------------


def test_a_reply_is_saved_and_updates_the_chat_size(world):
    store, _, table = world
    chat_id, seq, run = begin(store)
    saved = store.commit_reply(run, seq + 1, reply("42", ctx=777))

    assert saved["role"] == "assistant"
    chat = store.load_chat(run)
    assert (chat["next_seq"], chat["ctx_tokens"], chat["ctx_messages"]) == (3, 777, 2)
    key = {"pk": owner_key(ALICE, SPACE), "sk": message_sk(chat_id, 2)}
    stored = table.get_item(Key=key)["Item"]
    assert (stored["content"], stored["reasoning"]) == ("42", "thought")  # one reply, one item
    items = table.scan()["Items"]
    assert sorted(i["sk"].split("#")[0] for i in items) == ["CHAT", "MSG", "MSG", "RUN"]


def test_saving_the_same_reply_twice_leaves_one_message(world):
    store, _, _ = world
    chat_id, seq, run = begin(store)
    first = store.commit_reply(run, seq + 1, reply("first try"))
    again = store.commit_reply(run, seq + 1, reply("second try"))

    assert again == first
    page = store.read_messages(ALICE, SPACE, chat_id, 0, 10)
    assert [m["content"] for m in page["messages"]][1:] == ["first try"]
    assert store.load_chat(run)["ctx_messages"] == 2  # counted once


def test_a_reply_cut_short_is_marked(world):
    store, _, _ = world
    _, seq, run = begin(store)
    cut = NewReply(content="half", reasoning="", tokens=3, ctx_tokens=9, truncated=True)
    assert store.commit_reply(run, seq + 1, cut).get("truncated") is True


# --- tool calls and their results --------------------------------------------------------


def asks(*names: str, text: str = "") -> NewReply:
    """A reply that asks for one tool per name; their ids are call-0, call-1 ..."""
    calls = [ToolCall(id=f"call-{i}", name=n, arguments="{}") for i, n in enumerate(names)]
    return NewReply(
        content=text,
        reasoning="look it up",
        tool_calls=calls,
        tokens=10,
        ctx_tokens=500,
        truncated=False,
    )


def result(index: int, content: str = "09:30", is_error: bool = False) -> ToolResult:
    return ToolResult(call_id=f"call-{index}", content=content, is_error=is_error, tokens=7)


def test_a_tool_round_comes_back_whole_and_in_order(world):
    store, _, _ = world
    chat_id, _, run = begin(store)
    store.commit_reply(run, 2, asks("clock", "clock"))
    store.save_tool_result(run, 2, 1, result(1, "no such zone", is_error=True))
    store.save_tool_result(run, 2, 0, result(0))  # saved out of order
    store.commit_reply(run, 3, reply("It is 09:30."))

    messages = store.load_messages(run, store.load_chat(run))
    assert [(m["seq"], m["role"], m["content"]) for m in messages] == [
        (1, "user", "hello there"),
        (2, "assistant", ""),
        (2, "tool", "09:30"),
        (2, "tool", "no such zone"),
        (3, "assistant", "It is 09:30."),
    ]
    asked, first, second = messages[1:4]
    assert asked.get("reasoning") == "look it up"
    assert asked.get("tool_calls") == asks("clock", "clock").get("tool_calls")
    assert (first.get("call_id"), first.get("is_error")) == ("call-0", False)
    assert (second.get("call_id"), second.get("is_error")) == ("call-1", True)
    assert store.load_round(run, 2) == messages[1:4]
    assert store.load_round(run, 3) == messages[4:]
    assert store.load_chat(run)["next_seq"] == 4  # results take no number of their own


def test_the_first_result_saved_for_a_call_stays(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.commit_reply(run, 2, asks("clock"))
    store.save_tool_result(run, 2, 0, result(0, "first"))
    store.save_tool_result(run, 2, 0, result(0, "second"))
    assert [m["content"] for m in store.load_round(run, 2)[1:]] == ["first"]


def test_a_result_that_arrives_after_an_interrupt_lands_before_the_new_message(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.commit_reply(old, 2, asks("clock"))
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    store.save_tool_result(old, 2, 0, result(0))

    new = store.load_run(ALICE, SPACE, "r-2")
    messages = store.load_messages(new, store.load_chat(new))
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user"]


def test_a_round_is_found_only_by_the_run_that_wrote_it(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.commit_reply(old, 2, asks("clock"))
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    new = store.load_run(ALICE, SPACE, "r-2")
    for run, seq in [(new, 2), (old, 1), (old, 3), (old, 4)]:
        with pytest.raises(LookupError):
            store.load_round(run, seq)


def test_the_history_leaves_tool_results_out_and_still_fills_its_pages(world):
    store, _, _ = world
    chat_id, _, run = begin(store)
    store.commit_reply(run, 2, asks(*["clock"] * 30))
    for index in range(30):
        store.save_tool_result(run, 2, index, result(index))
    store.commit_reply(run, 3, reply("done"))

    first = store.read_messages(ALICE, SPACE, chat_id, 0, 2)
    assert ([m["seq"] for m in first["messages"]], first["has_more"]) == ([1, 2], True)
    second = store.read_messages(ALICE, SPACE, chat_id, 2, 2)
    assert ([m["seq"] for m in second["messages"]], second["has_more"]) == ([3], False)
    everything = store.read_messages(ALICE, SPACE, chat_id, 0, 50)["messages"]
    assert [m["role"] for m in everything] == ["user", "assistant", "assistant"]


def test_a_reply_that_asks_for_tools_is_not_the_answer(world):
    store, _, _ = world
    _, _, run = begin(store)
    assert store.find_reply(run) is None
    store.commit_reply(run, 2, asks("clock", text="Let me look."))
    store.commit_reply(run, 3, asks("clock"))
    assert store.find_reply(run) is None
    store.commit_reply(run, 4, reply("It is 09:30."))
    assert store.find_reply(run) == 4


def test_another_runs_answer_is_not_taken_for_this_ones(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.commit_reply(old, 2, asks("clock"))
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    new = store.load_run(ALICE, SPACE, "r-2")
    store.commit_reply(new, 4, reply("Fine."))
    assert store.find_reply(old) is None
    assert store.find_reply(new) == 4


def test_interrupting_a_run_in_the_middle_of_its_tools_marks_it_interrupted(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.commit_reply(old, 2, asks("clock"))
    _, interrupted = store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "never mind")
    assert interrupted == "r-1"
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "interrupted"


def test_a_run_that_answered_after_using_tools_is_not_cut_off(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.commit_reply(old, 2, asks("clock"))
    store.commit_reply(old, 3, reply("It is 09:30."))
    _, interrupted = store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "thanks")
    assert interrupted is None


# --- summaries ---------------------------------------------------------------------------


def grow(store, run, count):
    """Add `count` reply/user pairs after the first message, one run at a time."""
    seq = run["user_seq"]
    for _ in range(count):
        store.commit_reply(run, seq + 1, reply(f"a{seq + 1}"))
        store.finish_run(run, Outcome(status="done", compacted=False, reply_seq=seq + 1))
        seq += 2
        run = {**run, "run_id": f"r-{seq}", "user_seq": seq}
        store.start_turn(ALICE, SPACE, run["chat_id"], run["run_id"], f"u{seq}")
    return run


def test_after_a_summary_the_model_sees_only_what_follows_it(world):
    store, _, _ = world
    _, _, run = begin(store, content="u1")
    run = grow(store, run, 3)  # messages 1..7, the last (7) is the user's new one

    chat = store.load_chat(run)
    assert len(store.load_messages(run, chat)) == 7
    store.save_summary(run, Summary(upto=6, text="the gist", tokens=20), 900, 1)

    chat = store.load_chat(run)
    assert chat["summary_upto"] == 6 and chat["ctx_tokens"] == 900 and chat["ctx_messages"] == 1
    assert store.load_summary(run, chat) == {"upto": 6, "text": "the gist", "tokens": 20}
    assert [m["seq"] for m in store.load_messages(run, chat)] == [7]


def test_the_whole_history_is_still_readable_after_a_summary(world):
    store, _, _ = world
    chat_id, _, run = begin(store, content="u1")
    run = grow(store, run, 3)
    store.save_summary(run, Summary(upto=6, text="the gist", tokens=20), 900, 1)

    page = store.read_messages(ALICE, SPACE, chat_id, 0, 50)
    assert [m["seq"] for m in page["messages"]] == [1, 2, 3, 4, 5, 6, 7]
    assert page["summary_upto"] == 6


def test_saving_the_same_summary_twice_changes_nothing(world):
    store, _, _ = world
    _, _, run = begin(store, content="u1")
    run = grow(store, run, 3)
    summary = Summary(upto=6, text="the gist", tokens=20)
    store.save_summary(run, summary, 900, 1)
    store.save_summary(run, Summary(upto=6, text="different", tokens=5), 1, 1)

    chat = store.load_chat(run)
    assert chat["ctx_tokens"] == 900
    assert store.load_summary(run, chat) == summary


def test_a_second_summary_replaces_the_first_and_both_are_kept(world):
    store, _, table = world
    chat_id, _, run = begin(store, content="u1")
    run = grow(store, run, 5)  # messages 1..11
    store.save_summary(run, Summary(upto=4, text="first", tokens=5), 900, 7)
    store.save_summary(run, Summary(upto=10, text="second", tokens=8), 800, 1)

    chat = store.load_chat(run)
    assert store.load_summary(run, chat) == {"upto": 10, "text": "second", "tokens": 8}
    kept = table.get_item(
        Key={"pk": owner_key(ALICE, SPACE), "sk": f"SUM#{chat_id}#0000000004"}
    ).get("Item")
    assert kept is not None


def test_a_context_bigger_than_one_page_is_read_in_full(world):
    store, _, table = world
    chat_id, _, run = begin(store, content="u1")
    big = "x" * 100_000  # ten of these are over DynamoDB's 1 MB page
    with table.batch_writer() as batch:
        for seq in range(2, 14):
            batch.put_item(
                Item={
                    "pk": owner_key(ALICE, SPACE),
                    "sk": message_sk(chat_id, seq),
                    "seq": seq,
                    "role": "assistant" if seq % 2 == 0 else "user",
                    "content": big,
                    "tokens": 30_000,
                    "created_at": "t",
                    "run_id": "r-x",
                }
            )
    chat = store.load_chat(run)
    assert [m["seq"] for m in store.load_messages(run, chat)] == list(range(1, 14))


# --- the run record ----------------------------------------------------------------------


def test_a_run_reports_running_then_its_outcome(world):
    store, _, _ = world
    _, _, run = begin(store)
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"

    usage = {
        "prompt_tokens": 10,
        "cache_hit_tokens": 0,
        "completion_tokens": 5,
        "reasoning_tokens": 1,
    }
    store.finish_run(run, Outcome(status="done", compacted=True, reply_seq=2, usage=usage))  # type: ignore[typeddict-item]
    status = store.get_run(ALICE, SPACE, "r-1")
    assert status == {
        "run_id": "r-1",
        "chat_id": run["chat_id"],
        "user_seq": 1,
        "status": "done",
        "reply_seq": 2,
    }


def test_a_failed_run_reports_why(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.finish_run(run, Outcome(status="failed", compacted=False, error=Failure.BAD_KEY))
    status = store.get_run(ALICE, SPACE, "r-1")
    assert (status["status"], status.get("error")) == ("failed", "bad_key")


def test_a_run_that_never_finished_is_reported_timed_out_once_its_lease_is_over(world):
    store, clock, _ = world
    begin(store)
    clock.advance(RUN_LEASE_SECONDS + 1)
    status = store.get_run(ALICE, SPACE, "r-1")
    assert (status["status"], status.get("error")) == ("failed", "timed_out")


def test_finishing_twice_is_harmless_and_never_frees_a_chat_another_run_holds(world):
    store, clock, _ = world
    chat_id, _, old = begin(store)
    store.finish_run(old, Outcome(status="done", compacted=False, reply_seq=2))
    store.start_turn(ALICE, SPACE, chat_id, "r-2", "next")
    store.finish_run(old, Outcome(status="done", compacted=False, reply_seq=2))  # a repeat

    assert store.load_chat(old)["active_run_id"] == "r-2"


def test_a_start_that_could_not_launch_is_undone(world):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    store.abort_turn(ALICE, SPACE, chat_id, "r-1")

    assert store.get_run(ALICE, SPACE, "r-1").get("error") == "internal"
    assert store.start_turn(ALICE, SPACE, chat_id, "r-2", "retry") == 2


# --- interrupting a run ------------------------------------------------------------------


def test_an_interrupt_takes_the_chat_from_a_running_run_in_one_step(world):
    store, _, _ = world
    chat_id, _, _ = begin(store)

    seq, interrupted = store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "change of plan")

    assert (seq, interrupted) == (2, "r-1")
    assert store.load_chat(store.load_run(ALICE, SPACE, "r-2"))["active_run_id"] == "r-2"
    texts = [m["content"] for m in store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]]
    assert texts == ["hello there", "change of plan"]  # nothing is lost
    old = store.get_run(ALICE, SPACE, "r-1")
    assert (old["status"], old.get("interrupted_by")) == ("interrupted", "r-2")
    assert store.get_run(ALICE, SPACE, "r-2")["status"] == "running"


def test_an_interrupted_run_can_no_longer_write_anything(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "change of plan")

    with pytest.raises(Superseded):
        store.commit_reply(old, 2, reply("late answer"))
    with pytest.raises(Superseded):
        store.commit_reply(old, 3, reply("late answer, right seq"))
    with pytest.raises(Superseded):
        store.save_summary(old, Summary(upto=1, text="s", tokens=1), ctx_tokens=1, ctx_messages=0)
    texts = [m["content"] for m in store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]]
    assert "late answer" not in texts and "late answer, right seq" not in texts


def test_the_interrupted_run_finishing_late_changes_neither_its_status_nor_the_chat(world):
    store, _, _ = world
    chat_id, _, old = begin(store)
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "change of plan")

    store.finish_run(old, Outcome(status="failed", compacted=False, error=Failure.SUPERSEDED))

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "interrupted"
    assert store.load_chat(old)["active_run_id"] == "r-2"


def test_taking_over_a_free_chat_is_an_ordinary_start(world):
    store, _, _ = world
    chat_id, _, run = begin(store)
    store.finish_run(run, Outcome(status="done", compacted=False, reply_seq=2))

    assert store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "next") == (2, None)
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "done"


def test_an_ordinary_message_still_waits_its_turn(world):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    with pytest.raises(ChatBusy):
        store.start_turn(ALICE, SPACE, chat_id, "r-2", "again")


def test_nobody_can_interrupt_a_chat_that_is_not_theirs(world):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    with pytest.raises(ChatNotFound):
        store.take_over_turn(BOB, SPACE, chat_id, "r-2", "mine now")
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"


def stale_chat_once(store, monkeypatch, chat_id):
    """Make the next read of the chat return what it held a moment ago, as a slow reader would."""
    key = (owner_key(ALICE, SPACE), f"CHAT#{chat_id}")
    stale, real_get, calls = store._get(*key), store._get, []

    def get(pk, sk):
        if (pk, sk) == key and not calls:
            calls.append(1)
            return stale
        return real_get(pk, sk)

    monkeypatch.setattr(store, "_get", get)


def test_if_the_old_run_saves_its_answer_just_before_the_interrupt_the_answer_is_kept(
    world, monkeypatch
):
    store, _, _ = world
    chat_id, _, old = begin(store)
    stale_chat_once(store, monkeypatch, chat_id)  # the interrupt looks at the chat before...
    store.commit_reply(old, 2, reply("the full answer"))  # ...the old run's answer lands

    seq, interrupted = store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "one more thing")

    assert (seq, interrupted) == (3, None)  # nothing was cut off, so nothing was interrupted
    texts = [m["content"] for m in store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]]
    assert texts == ["hello there", "the full answer", "one more thing"]
    assert store.load_chat(old)["active_run_id"] == "r-2"
    store.finish_run(old, Outcome(status="done", compacted=False, reply_seq=2))
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "done"
    assert store.load_chat(old)["active_run_id"] == "r-2"  # the old run's finish did not free it


def test_two_interrupts_in_a_row_both_win_in_order(world, monkeypatch):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    stale_chat_once(store, monkeypatch, chat_id)  # the second reader saw the chat before the first
    store.take_over_turn(ALICE, SPACE, chat_id, "r-2", "second thought")

    seq, interrupted = store.take_over_turn(ALICE, SPACE, chat_id, "r-3", "third thought")

    assert (seq, interrupted) == (3, "r-2")
    texts = [m["content"] for m in store.read_messages(ALICE, SPACE, chat_id, 0, 10)["messages"]]
    assert texts == ["hello there", "second thought", "third thought"]
    statuses = [store.get_run(ALICE, SPACE, r)["status"] for r in ("r-1", "r-2", "r-3")]
    assert statuses == ["interrupted", "interrupted", "running"]


# --- cancelling a run --------------------------------------------------------------------


def test_cancelling_frees_the_chat_and_the_run_cannot_write_again(world):
    store, _, _ = world
    chat_id, _, run = begin(store)

    assert store.cancel_run(ALICE, SPACE, "r-1") is True

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "cancelled"
    with pytest.raises(Superseded):
        store.commit_reply(run, 2, reply("too late"))
    assert store.start_turn(ALICE, SPACE, chat_id, "r-2", "go on") == 2  # the chat is free


def test_cancelling_twice_or_after_the_answer_changes_nothing(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.cancel_run(ALICE, SPACE, "r-1")
    assert store.cancel_run(ALICE, SPACE, "r-1") is False

    chat_id, _, other = begin(store, run_id="r-9")
    store.finish_run(other, Outcome(status="done", compacted=False, reply_seq=2))
    assert store.cancel_run(ALICE, SPACE, "r-9") is False
    assert store.get_run(ALICE, SPACE, "r-9")["status"] == "done"


def test_nobody_can_cancel_someone_elses_run(world):
    store, _, _ = world
    begin(store)
    with pytest.raises(LookupError):
        store.cancel_run(BOB, SPACE, "r-1")
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "running"


def test_a_cancelled_run_finishing_late_keeps_its_status_and_frees_nothing_of_anyones(world):
    store, _, _ = world
    chat_id, _, run = begin(store)
    store.cancel_run(ALICE, SPACE, "r-1")
    store.start_turn(ALICE, SPACE, chat_id, "r-2", "go on")

    store.finish_run(run, Outcome(status="failed", compacted=False, error=Failure.SUPERSEDED))

    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "cancelled"
    assert store.load_chat(run)["active_run_id"] == "r-2"


# --- notes about the user ----------------------------------------------------------------


def learned(add=(), update=(), forget=()) -> Learned:
    return Learned(add=list(add), update=list(update), forget=list(forget))


def test_what_is_learned_is_saved_and_comes_back_for_the_next_run(world):
    store, _, _ = world
    _, _, run = begin(store)

    store.apply_learned(
        run, learned(add=[{"kind": "habit", "text": "Checks flights on Fridays"}]), 2
    )

    (note,) = store.load_memories(run)
    assert (note["kind"], note["text"]) == ("habit", "Checks flights on Fridays")
    assert note["memory_id"] == memory_id_for("Checks flights on Fridays")
    assert store.load_chat(run)["learned_upto"] == 2


def test_learning_the_same_thing_twice_leaves_one_note_and_keeps_the_first_date(world):
    store, clock, _ = world
    _, _, run = begin(store)
    add = learned(add=[{"kind": "fact", "text": "Lives in Perth"}])
    store.apply_learned(run, add, 2)
    first = store.load_memories(run)[0]["created_at"]
    clock.advance(60)
    store.apply_learned(run, add, 2)

    notes = store.load_memories(run)
    assert len(notes) == 1 and notes[0]["created_at"] == first


def test_a_note_can_be_reworded_and_forgotten(world):
    store, clock, _ = world
    _, _, run = begin(store)
    store.apply_learned(
        run,
        learned(
            add=[{"kind": "fact", "text": "Lives in Perth"}, {"kind": "fact", "text": "Has a dog"}]
        ),
        2,
    )
    perth, dog = (memory_id_for("Lives in Perth"), memory_id_for("Has a dog"))
    clock.advance(60)

    store.apply_learned(
        run,
        learned(update=[{"memory_id": perth, "text": "Lives in Sydney"}], forget=[dog]),
        4,
    )

    (note,) = store.load_memories(run)
    assert (note["memory_id"], note["text"]) == (perth, "Lives in Sydney")
    assert note["updated_at"] > note["created_at"]


def test_changing_a_note_that_was_deleted_meanwhile_does_not_bring_it_back(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.apply_learned(run, learned(update=[{"memory_id": "m-gone", "text": "ghost"}]), 2)
    assert store.load_memories(run) == []


def test_the_mark_only_moves_forward(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.apply_learned(run, learned(), 8)
    store.apply_learned(run, learned(), 4)
    assert store.load_chat(run)["learned_upto"] == 8


def test_notes_belong_to_one_user_and_one_workspace(world):
    store, _, _ = world
    _, _, alice_run = begin(store, ALICE)
    _, _, bob_run = begin(store, BOB, run_id="r-b")
    store.apply_learned(alice_run, learned(add=[{"kind": "fact", "text": "Is vegetarian"}]), 2)

    assert store.load_memories(bob_run) == []
    assert [m["text"] for m in store.list_memories(ALICE, SPACE)] == ["Is vegetarian"]
    assert store.list_memories(ALICE, "other-space") == []


def test_a_user_can_see_and_delete_what_is_remembered(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.apply_learned(
        run,
        learned(
            add=[{"kind": "fact", "text": "Is vegetarian"}, {"kind": "fact", "text": "Has a dog"}]
        ),
        2,
    )
    veg = memory_id_for("Is vegetarian")

    store.forget_memory(ALICE, SPACE, veg)

    assert [m["text"] for m in store.list_memories(ALICE, SPACE)] == ["Has a dog"]
    with pytest.raises(LookupError):
        store.forget_memory(ALICE, SPACE, veg)  # already gone: 404, not an error


def test_nobody_can_delete_someone_elses_note(world):
    store, _, _ = world
    _, _, run = begin(store)
    store.apply_learned(run, learned(add=[{"kind": "fact", "text": "Is vegetarian"}]), 2)
    with pytest.raises(LookupError):
        store.forget_memory(BOB, SPACE, memory_id_for("Is vegetarian"))
    assert len(store.list_memories(ALICE, SPACE)) == 1


def test_forgetting_everything_removes_only_the_owners_notes(world):
    store, _, _ = world
    _, _, alice_run = begin(store, ALICE)
    _, _, bob_run = begin(store, BOB, run_id="r-b")
    store.apply_learned(
        alice_run, learned(add=[{"kind": "fact", "text": "a"}, {"kind": "fact", "text": "b"}]), 2
    )
    store.apply_learned(bob_run, learned(add=[{"kind": "fact", "text": "c"}]), 2)

    assert store.forget_all(ALICE, SPACE) == 2

    assert store.list_memories(ALICE, SPACE) == []
    assert len(store.list_memories(BOB, SPACE)) == 1


# --- writes that collide -----------------------------------------------------------------


def cancelled_by(*codes: str) -> ClientError:
    """A refused transaction as DynamoDB reports it: one reason per item."""
    return ClientError(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": code} for code in codes],
        },
        "TransactWriteItems",
    )


def fail_transactions(monkeypatch, store, error: ClientError, times: int) -> list:
    """The next `times` transactions raise `error`. Returns a list that grows with every try."""
    real = store._client.transact_write_items
    tries: list = []

    def flaky(**kwargs: Any) -> Any:
        tries.append(1)
        if len(tries) <= times:
            raise error
        return real(**kwargs)

    monkeypatch.setattr(store._client, "transact_write_items", flaky)
    return tries


def test_an_answer_whose_save_collided_is_saved_on_the_next_try(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by("None", "TransactionConflict"), 1)
    assert store.commit_reply(run, 2, reply("kept"))["content"] == "kept"


@pytest.mark.parametrize("code", ["ThrottlingError", "ProvisionedThroughputExceeded"])
def test_a_throttled_transaction_is_tried_again(world, monkeypatch, code):
    store, _, _ = world
    _, _, run = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by(code, "None"), 1)
    assert store.commit_reply(run, 2, reply("kept"))["content"] == "kept"


def test_a_transaction_refused_for_another_reason_is_not_read_as_a_lost_chat(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    tries = fail_transactions(monkeypatch, store, cancelled_by("ValidationError", "None"), 9)
    with pytest.raises(ClientError):
        store.commit_reply(run, 2, reply())
    assert len(tries) == 1


def test_a_cancel_that_collides_still_frees_the_chat(world, monkeypatch):
    store, _, _ = world
    chat_id, _, _ = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by("None", "TransactionConflict"), 1)
    assert store.cancel_run(ALICE, SPACE, "r-1")
    assert store.start_turn(ALICE, SPACE, chat_id, "r-2", "next") == 2


def test_a_failed_condition_is_not_tried_again(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    tries = fail_transactions(
        monkeypatch, store, cancelled_by("ConditionalCheckFailed", "TransactionConflict"), 9
    )
    with pytest.raises(Superseded):
        store.commit_reply(run, 2, reply())
    assert len(tries) == 1


def refused(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, "UpdateItem")


def raising(error: Exception) -> Any:
    def call(**kwargs: Any) -> Any:
        raise error

    return call


@pytest.mark.parametrize(
    "error",
    [
        refused("InternalServerError"),
        refused("ThrottlingException"),
        refused("TransactionConflictException"),
        ReadTimeoutError(endpoint_url="https://dynamodb.invalid"),
    ],
)
def test_finishing_says_when_the_store_is_only_down_for_the_moment(world, monkeypatch, error):
    store, _, table = world
    _, _, run = begin(store)
    monkeypatch.setattr(table, "update_item", raising(error))
    with pytest.raises(StoreUnavailable):
        store.finish_run(run, Outcome(status="done", compacted=False, reply_seq=2))


def test_loading_a_run_says_when_the_store_is_only_down_for_the_moment(world, monkeypatch):
    store, _, table = world
    begin(store)
    monkeypatch.setattr(table, "get_item", raising(refused("InternalServerError")))
    with pytest.raises(StoreUnavailable):
        store.load_run(ALICE, SPACE, "r-1")


def test_an_error_that_will_not_pass_is_left_as_it_is(world, monkeypatch):
    store, _, table = world
    _, _, run = begin(store)
    monkeypatch.setattr(table, "update_item", raising(refused("ValidationException")))
    with pytest.raises(ClientError):
        store.finish_run(run, Outcome(status="done", compacted=False, reply_seq=2))


# Every method of the store, so that a new one cannot miss the translation.
CALLS = {
    "load_run": lambda s, run: s.load_run(ALICE, SPACE, "r-1"),
    "load_chat": lambda s, run: s.load_chat(run),
    "load_messages": lambda s, run: s.load_messages(run, ANY_CHAT),
    "load_memories": lambda s, run: s.load_memories(run),
    "find_reply": lambda s, run: s.find_reply(run),
    "load_round": lambda s, run: s.load_round(run, 2),
    "list_chats": lambda s, run: s.list_chats(ALICE, SPACE, None, 5),
    "get_run": lambda s, run: s.get_run(ALICE, SPACE, "r-1"),
    "create_chat": lambda s, run: s.create_chat(ALICE, SPACE),
}
ANY_CHAT: Any = {"chat_id": "c-1", "summary_upto": 0}


@pytest.mark.parametrize("name", CALLS)
def test_every_store_call_says_when_the_store_is_down_for_the_moment(world, monkeypatch, name):
    store, _, table = world
    _, _, run = begin(store)
    for method in ("get_item", "query", "put_item"):
        monkeypatch.setattr(table, method, raising(refused("InternalServerError")))
    with pytest.raises(StoreUnavailable):
        CALLS[name](store, run)


def test_a_save_that_keeps_colliding_is_reported_as_worth_retrying(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by("None", "TransactionConflict"), 99)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    with pytest.raises(StoreUnavailable):
        store.commit_reply(run, 2, reply())


@pytest.mark.parametrize("start", ["start_turn", "take_over_turn"])
def test_a_start_that_keeps_colliding_is_answered_as_busy(world, monkeypatch, start):
    store, _, _ = world
    chat_id = store.create_chat(ALICE, SPACE)["chat_id"]
    fail_transactions(monkeypatch, store, cancelled_by("TransactionConflict", "None"), 99)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    with pytest.raises(ChatBusy):
        getattr(store, start)(ALICE, SPACE, chat_id, "r-1", "hi")


def test_a_cancel_whose_fallback_write_meets_a_transaction_tries_again(world, monkeypatch):
    store, clock, table = world
    chat_id, _, _ = begin(store)
    clock.advance(RUN_LEASE_SECONDS + 1)
    store.start_turn(ALICE, SPACE, chat_id, "r-2", "next")  # the chat is no longer r-1's
    real, tries = table.update_item, []

    def flaky(**kwargs: Any) -> Any:
        tries.append(1)
        if len(tries) == 1:
            raise refused("TransactionConflictException")
        return real(**kwargs)

    monkeypatch.setattr(table, "update_item", flaky)
    assert store.cancel_run(ALICE, SPACE, "r-1")
    assert store.get_run(ALICE, SPACE, "r-1")["status"] == "cancelled"


def test_saving_an_answer_waits_out_a_store_that_is_down_for_several_seconds(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by("ThrottlingError", "None"), 12)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    assert store.commit_reply(run, 2, reply("kept"))["content"] == "kept"


def test_saving_an_answer_gives_up_after_about_half_a_minute(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    fail_transactions(monkeypatch, store, cancelled_by("ThrottlingError", "None"), 999)
    waited: list[float] = []
    monkeypatch.setattr("time.sleep", waited.append)
    with pytest.raises(StoreUnavailable):
        store.commit_reply(run, 2, reply())
    assert 20 <= sum(waited) <= 30


def test_saving_a_summary_waits_as_long_as_saving_an_answer(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store, content="u1")
    run = grow(store, run, 3)
    fail_transactions(monkeypatch, store, cancelled_by("ThrottlingError", "None"), 12)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    store.save_summary(run, Summary(upto=6, text="the gist", tokens=20), 900, 1)
    assert store.load_chat(run)["summary_upto"] == 6


def test_saving_memory_notes_rides_out_a_store_that_is_down_for_a_while(world, monkeypatch):
    store, _, table = world
    _, _, run = begin(store)
    real, tries = table.put_item, []

    def down_five_times(**kwargs: Any) -> Any:
        tries.append(1)
        if len(tries) <= 5:
            raise refused("ThrottlingException")
        return real(**kwargs)

    monkeypatch.setattr(table, "put_item", down_five_times)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    store.apply_learned(run, learned(add=[{"kind": "fact", "text": "Lives in Perth"}]), 2)
    assert [note["text"] for note in store.load_memories(run)] == ["Lives in Perth"]


def test_a_failed_read_of_the_saved_answer_is_tried_again(world, monkeypatch):
    store, _, table = world
    _, _, run = begin(store)
    first = store.commit_reply(run, 2, reply("kept"))
    real, tries = table.get_item, []

    def fails_once(**kwargs: Any) -> Any:
        tries.append(1)
        if len(tries) == 1:
            raise refused("InternalServerError")
        return real(**kwargs)

    monkeypatch.setattr(table, "get_item", fails_once)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    assert store.commit_reply(run, 2, reply("second try")) == first


def test_an_answer_saved_although_the_reply_was_lost_counts_as_saved(world, monkeypatch):
    store, _, _ = world
    _, _, run = begin(store)
    real, tries = store._client.transact_write_items, []

    def saves_then_times_out(**kwargs: Any) -> Any:
        tries.append(1)
        result = real(**kwargs)
        if len(tries) == 1:
            raise ReadTimeoutError(endpoint_url="https://dynamodb.invalid")
        return result

    monkeypatch.setattr(store._client, "transact_write_items", saves_then_times_out)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    assert store.commit_reply(run, 2, reply("kept"))["content"] == "kept"
