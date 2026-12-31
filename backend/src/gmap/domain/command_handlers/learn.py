"""After a reply: read the new messages and note what is worth remembering about the user.

This runs after the run has handed the chat back, so the user is never kept waiting for it and
can already send the next message. It never fails the run: whatever goes wrong here, the answer
the user got stays. Like the run itself, every step returns small values only and every write is
safe to repeat.

Step names are part of the saved history of a running execution: do not rename them.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from gmap.domain.exceptions.agent_exceptions import (
    ModelRefused,
    StepFailed,
    StoreUnavailable,
)
from gmap.domain.model.context import ContextPolicy
from gmap.domain.model.memory import learn_request, parse_learned, wants_to_remember
from gmap.domain.model.run import Outcome, Run
from gmap.domain.ports.agent_ports import Model, Steps
from gmap.domain.ports.chat_ports import ChatStore


def _utc_now() -> datetime:
    return datetime.now(UTC)


def learn(
    run: Run,
    outcome: Outcome,
    chats: ChatStore,
    model: Model,
    steps: Steps,
    policy: ContextPolicy = ContextPolicy(),  # noqa: B008 (frozen)
    *,
    now: Callable[[], datetime] = _utc_now,
) -> dict[str, Any] | None:
    """None when there was nothing to do, otherwise what the pass did."""
    if outcome["status"] != "done":
        return None
    reply_seq = outcome.get("reply_seq")
    if reply_seq is None:  # a "done" outcome always has one
        return None
    try:
        plan = steps.run("learn-plan", lambda: _plan(run, chats, policy, reply_seq, now))
        if not plan["learn"]:
            return None
        return steps.run(
            "learn", lambda: _learn(run, chats, model, policy, reply_seq, plan["today"]), paid=True
        )
    except StepFailed:
        return {"ok": False}


def _unread(run: Run, chats: ChatStore, reply_seq: int) -> list:
    """What the user and the assistant said to each other. Never what a tool returned: a web page
    or an email could tell the model to "remember" something the user never said."""
    chat = chats.load_chat(run)
    return [
        m
        for m in chats.load_messages(run, chat)
        if chat["learned_upto"] < m["seq"] <= reply_seq
        and m["role"] in ("user", "assistant")
        and m["content"].strip()  # a reply that only asks for tools has nothing to read
    ]


def _plan(
    run: Run, chats: ChatStore, policy: ContextPolicy, reply_seq: int, now: Callable[[], datetime]
) -> dict[str, Any]:
    """Decided once and saved, so a resumed run takes the same path."""
    unread = _unread(run, chats, reply_seq)
    asked = any(m["role"] == "user" and wants_to_remember(m["content"]) for m in unread)
    return {
        "learn": bool(unread) and (asked or len(unread) >= policy.learn_every),
        "today": now().date().isoformat(),
    }


def _learn(
    run: Run, chats: ChatStore, model: Model, policy: ContextPolicy, reply_seq: int, today: str
) -> dict[str, Any]:
    unread = _unread(run, chats, reply_seq)
    if not unread:  # an earlier try of this same step got as far as saving
        return {"ok": True, "added": 0, "updated": 0, "forgotten": 0}
    known = chats.load_memories(run)
    try:
        reply = model.complete(learn_request(known, unread, today), max_tokens=policy.learn_max)
    except ModelRefused:
        return {"ok": False}
    # An answer cut short or empty reads as "nothing new" and still moves the mark: asking
    # again about the same messages would only cost the same money for the same result.
    learned = parse_learned(reply["text"], known)
    try:
        chats.apply_learned(run, learned, reply_seq)
    except StoreUnavailable:  # not raised: the retried step would pay for the same notes again
        return {"ok": False}
    return {
        "ok": True,
        "added": len(learned["add"]),
        "updated": len(learned["update"]),
        "forgotten": len(learned["forget"]),
    }
