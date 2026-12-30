"""In-memory stand-ins for the ports. Tests never reach a real model or AWS account."""

from collections.abc import Callable
from typing import Any

from gmap.domain.exceptions.agent_exceptions import StepFailed, Superseded, Transient
from gmap.domain.model.chat import Chat, Message, NewReply, Summary
from gmap.domain.model.memory import Learned, Memory
from gmap.domain.model.run import Outcome, Run, Usage, WorkspaceKind

CHAT_ID = "c-test"
USER_ID = "user-1"


def usage(prompt: int = 1_000, completion: int = 50, reasoning: int = 20) -> Usage:
    return Usage(
        prompt_tokens=prompt,
        cache_hit_tokens=0,
        completion_tokens=completion,
        reasoning_tokens=reasoning,
    )


def model_reply(text: str = "ok", finish: str = "stop", **numbers: int) -> dict[str, Any]:
    return {
        "text": text,
        "reasoning": "thinking",
        "finish_reason": finish,
        "usage": usage(**numbers),
    }


class FakeChatStore:
    """Behaves as the real store promises: scoped to one chat, writes are fenced and repeatable."""

    def __init__(self, history: list[tuple[str, str, int]], run_id: str = "r-1") -> None:
        """`history`: (role, content, tokens) per message, the last being the new user message."""
        self.messages: dict[int, Message] = {
            i: Message(
                seq=i, role=role, content=content, tokens=tokens, created_at="t", run_id="r-0"
            )
            for i, (role, content, tokens) in enumerate(history, start=1)
        }
        self.summary: Summary | None = None
        self.saved_summaries: list[tuple[Summary, int, int]] = []
        total = sum(m["tokens"] for m in self.messages.values())
        self.chat = Chat(
            chat_id=CHAT_ID,
            title="t",
            next_seq=len(history) + 1,
            summary_upto=0,
            learned_upto=0,
            ctx_tokens=total,
            ctx_messages=len(history),
            created_at="t",
            updated_at="t",
            active_run_id=run_id,
        )
        self.run = Run(
            user_id=USER_ID,
            space_id="personal",
            space_kind=WorkspaceKind.INDIVIDUAL,
            run_id=run_id,
            chat_id=CHAT_ID,
            user_seq=len(history),
            trigger="user",
        )
        self.outcome: Outcome | None = None
        self.memories: list[Memory] = []
        self.applied: list[tuple[Learned, int]] = []

    def load_run(self, user_id: str, space_id: str, run_id: str) -> Run:
        if (user_id, space_id, run_id) != (USER_ID, "personal", self.run["run_id"]):
            raise LookupError("no such run")
        return self.run

    def load_chat(self, run: Run) -> Chat:
        return Chat(**self.chat)

    def load_summary(self, run: Run, chat: Chat) -> Summary | None:
        return self.summary

    def load_messages(self, run: Run, chat: Chat) -> list[Message]:
        return [m for seq, m in sorted(self.messages.items()) if seq > self.chat["summary_upto"]]

    def _holds_the_chat(self, run: Run) -> bool:
        return self.chat.get("active_run_id") == run["run_id"]

    def save_summary(self, run: Run, summary: Summary, ctx_tokens: int, ctx_messages: int) -> None:
        if not self._holds_the_chat(run):
            raise Superseded
        if self.chat["summary_upto"] >= summary["upto"]:
            return
        self.summary = summary
        self.saved_summaries.append((summary, ctx_tokens, ctx_messages))
        self.chat["summary_upto"] = summary["upto"]
        self.chat["ctx_tokens"] = ctx_tokens
        self.chat["ctx_messages"] = ctx_messages

    def commit_reply(self, run: Run, seq: int, reply: NewReply) -> Message:
        if seq in self.messages:
            existing = self.messages[seq]
            if existing["run_id"] != run["run_id"]:
                raise Superseded
            return existing
        if not self._holds_the_chat(run):
            raise Superseded
        message = Message(
            seq=seq,
            role="assistant",
            content=reply["content"],
            tokens=reply["tokens"],
            created_at="t",
            run_id=run["run_id"],
        )
        if reply["truncated"]:
            message["truncated"] = True
        self.messages[seq] = message
        self.chat["next_seq"] = seq + 1
        self.chat["ctx_tokens"] = reply["ctx_tokens"]
        self.chat["ctx_messages"] += 1
        return message

    def find_reply(self, run: Run) -> int | None:
        seq = run["user_seq"] + 1
        if seq not in self.messages or self.messages[seq]["run_id"] != run["run_id"]:
            return None
        return seq

    def load_memories(self, run: Run) -> list[Memory]:
        return list(self.memories)

    def apply_learned(self, run: Run, learned: Learned, upto: int) -> None:
        self.applied.append((learned, upto))
        self.chat["learned_upto"] = max(self.chat["learned_upto"], upto)

    def finish_run(self, run: Run, outcome: Outcome) -> None:
        self.outcome = outcome
        if self._holds_the_chat(run):
            del self.chat["active_run_id"]


class ScriptedModel:
    """Answers from a list, in order. An Exception in the list is raised instead."""

    def __init__(self, *script: dict[str, Any] | Exception) -> None:
        self.script = list(script)
        self.requests: list[list[dict[str, str]]] = []
        self.max_tokens: list[int] = []
        self.on_call: Callable[[], None] | None = None  # runs while the answer is being written
        self.can_be_stopped: list[bool] = []  # per request: was `still_wanted` given?

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        still_wanted: Callable[[], bool] | None = None,
    ) -> Any:
        self.requests.append(messages)
        self.max_tokens.append(max_tokens)
        self.can_be_stopped.append(still_wanted is not None)
        if self.on_call:
            self.on_call()
        if still_wanted is not None and not still_wanted():
            raise Superseded
        if not self.script:
            raise AssertionError("the model was asked more times than the test expected")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class InlineSteps:
    """Runs each step at once and remembers its result. Give it `saved` to imitate a replay."""

    def __init__(self, saved: dict[str, Any] | None = None) -> None:
        self.saved: dict[str, Any] = dict(saved or {})
        self.names: list[str] = []

    def run(self, name: str, fn: Callable[[], Any], *, retry: bool = False) -> Any:
        self.names.append(name)
        if name in self.saved:
            return self.saved[name]
        attempts = 3 if retry else 1
        for attempt in range(1, attempts + 1):
            try:
                result = fn()
            except Transient as error:
                if attempt == attempts:
                    raise StepFailed(name, type(error).__name__) from error
            except Exception as error:
                raise StepFailed(name, type(error).__name__) from error
            else:
                self.saved[name] = result
                return result
        raise AssertionError("unreachable")
