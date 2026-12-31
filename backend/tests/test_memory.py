import json

import pytest

from gmap.domain.model.memory import (
    MAX_MEMORIES,
    MAX_MEMORY_CHARS,
    Memory,
    learn_request,
    looks_secret,
    memory_id_for,
    parse_learned,
    wants_to_remember,
)
from tests.test_context import msg

TODAY = "2026-12-18"


def known(memory_id: str, text: str = "a note") -> Memory:
    return Memory(memory_id=memory_id, kind="fact", text=text, created_at="t", updated_at="t")


def reply(**ops) -> str:
    return json.dumps({"add": [], "update": [], "forget": [], **ops})


# --- ids ---------------------------------------------------------------------------------


def test_the_same_note_always_gets_the_same_id_whatever_its_case_or_spacing():
    assert memory_id_for("Prefers  metric units") == memory_id_for(" prefers metric units ")
    assert memory_id_for("prefers metric units") != memory_id_for("prefers imperial units")
    assert memory_id_for("x").startswith("m-")


# --- secrets stay out --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "API key is sk-3f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
        "card number 4111 1111 1111 1111",
        "My password is hunter2",
        "密码是 abc12345",
        "token: ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    ],
)
def test_things_that_look_like_secrets_are_recognised(text):
    assert looks_secret(text)


@pytest.mark.parametrize(
    "text", ["Prefers metric units", "Lives in Perth", "Has 2 kids and a flight on 2026-12-24"]
)
def test_ordinary_facts_are_not_mistaken_for_secrets(text):
    assert not looks_secret(text)


# --- the user can ask for it outright ---------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Remember that I am vegetarian",
        "from now on answer in Chinese",
        "请记住我住在悉尼",
        "以后都用中文",
    ],
)
def test_a_direct_request_to_remember_is_noticed(text):
    assert wants_to_remember(text)


def test_an_ordinary_question_is_not_a_request_to_remember():
    assert not wants_to_remember("What is the weather in Perth?")


# --- what the model is asked ------------------------------------------------------------


def test_the_request_lists_known_notes_with_their_ids_and_the_new_messages():
    request = learn_request(
        [known("m-1", "Prefers metric units")],
        [msg(5, "user", content="I moved to Perth"), msg(6, "assistant", content="Nice!")],
        TODAY,
    )
    text = "\n".join(m["content"] for m in request)
    assert "m-1" in text and "Prefers metric units" in text
    assert "I moved to Perth" in text
    assert request[0]["role"] == "system" and request[-1]["role"] == "user"


def test_one_huge_message_cannot_swell_the_request():
    request = learn_request([], [msg(1, "user", content="z" * 100_000)], TODAY)
    assert sum(len(m["content"]) for m in request) < 20_000


# --- reading the answer -----------------------------------------------------------------


def test_new_notes_updates_and_forgets_are_read_from_the_answer():
    existing = [known("m-1"), known("m-2")]
    answer = reply(
        add=[{"kind": "habit", "text": "Checks flights on Fridays"}],
        update=[{"id": "m-1", "text": "Lives in Perth"}],
        forget=["m-2"],
    )
    learned = parse_learned(answer, existing)
    assert learned["add"] == [{"kind": "habit", "text": "Checks flights on Fridays"}]
    assert learned["update"] == [{"memory_id": "m-1", "text": "Lives in Perth"}]
    assert learned["forget"] == ["m-2"]


def test_an_answer_wrapped_in_a_code_fence_is_still_read():
    answer = "```json\n" + reply(add=[{"kind": "fact", "text": "Has a dog"}]) + "\n```"
    assert parse_learned(answer, [])["add"] == [{"kind": "fact", "text": "Has a dog"}]


@pytest.mark.parametrize("answer", ["", "nothing new", "[1, 2]", '{"add": "oops"}', "{not json"])
def test_an_answer_that_makes_no_sense_changes_nothing(answer):
    assert parse_learned(answer, [known("m-1")]) == {"add": [], "update": [], "forget": []}


def test_ids_the_model_made_up_are_ignored():
    learned = parse_learned(
        reply(update=[{"id": "m-ghost", "text": "x"}], forget=["m-ghost"]), [known("m-1")]
    )
    assert learned["update"] == [] and learned["forget"] == []


@pytest.mark.parametrize("bad_id", [["m-1"], {"id": "m-1"}], ids=["list", "object"])
def test_a_forget_id_that_is_not_text_is_dropped_and_the_rest_is_kept(bad_id):
    learned = parse_learned(
        reply(add=[{"kind": "fact", "text": "Likes tea"}], forget=[bad_id, "m-2"]),
        [known("m-1"), known("m-2")],
    )
    assert learned["forget"] == ["m-2"]
    assert learned["add"] == [{"kind": "fact", "text": "Likes tea"}]


@pytest.mark.parametrize("bad_id", [["m-1"], {"id": "m-1"}], ids=["list", "object"])
def test_an_update_id_that_is_not_text_is_dropped_and_the_rest_is_kept(bad_id):
    learned = parse_learned(
        reply(
            add=[{"kind": "fact", "text": "Likes tea"}],
            update=[{"id": bad_id, "text": "x"}, {"id": "m-2", "text": "Lives in Perth"}],
        ),
        [known("m-1"), known("m-2")],
    )
    assert learned["update"] == [{"memory_id": "m-2", "text": "Lives in Perth"}]
    assert learned["add"] == [{"kind": "fact", "text": "Likes tea"}]


def test_notes_holding_half_an_emoji_are_dropped_and_the_rest_is_kept():
    half = "Likes \ud83d"  # half of a surrogate pair: it cannot be encoded, so not stored or sent
    learned = parse_learned(
        reply(
            add=[{"kind": "fact", "text": half}, {"kind": "fact", "text": "Likes tea"}],
            update=[{"id": "m-1", "text": half}, {"id": "m-2", "text": "Lives in Perth"}],
        ),
        [known("m-1"), known("m-2")],
    )
    assert learned["add"] == [{"kind": "fact", "text": "Likes tea"}]
    assert learned["update"] == [{"memory_id": "m-2", "text": "Lives in Perth"}]


def test_a_whole_emoji_is_kept():
    learned = parse_learned(reply(add=[{"kind": "fact", "text": "Likes \U0001f375"}]), [])
    assert learned["add"] == [{"kind": "fact", "text": "Likes \U0001f375"}]


def test_secrets_empty_and_overlong_notes_are_dropped():
    learned = parse_learned(
        reply(
            add=[
                {"kind": "fact", "text": "password is hunter2"},
                {"kind": "fact", "text": "   "},
                {"kind": "fact", "text": "w" * (MAX_MEMORY_CHARS + 1)},
                {"kind": "fact", "text": "w" * MAX_MEMORY_CHARS},
            ],
        ),
        [],
    )
    assert learned["add"] == [{"kind": "fact", "text": "w" * MAX_MEMORY_CHARS}]


def test_an_unknown_kind_becomes_a_plain_fact():
    learned = parse_learned(reply(add=[{"kind": "mood", "text": "Likes tea"}]), [])
    assert learned["add"] == [{"kind": "fact", "text": "Likes tea"}]


def test_a_note_the_user_already_has_is_not_added_twice():
    existing = [known("m-1", "Likes tea")]
    existing[0]["memory_id"] = memory_id_for("Likes tea")
    learned = parse_learned(reply(add=[{"kind": "fact", "text": "likes tea"}]), existing)
    assert learned["add"] == []


def test_new_notes_stop_when_the_store_is_full():
    existing = [known(f"m-{i}") for i in range(MAX_MEMORIES - 1)]
    adds = [{"kind": "fact", "text": f"fact {i}"} for i in range(5)]
    assert len(parse_learned(reply(add=adds), existing)["add"]) == 1


def test_room_made_by_forgetting_can_be_used_in_the_same_answer():
    existing = [known(f"m-{i}") for i in range(MAX_MEMORIES)]
    learned = parse_learned(reply(add=[{"kind": "fact", "text": "new"}], forget=["m-0"]), existing)
    assert len(learned["add"]) == 1
