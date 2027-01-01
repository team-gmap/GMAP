"""In-memory stand-ins for the ports. Tests never reach a real model or AWS account."""

from collections.abc import Callable, Sequence
from typing import Any

from gmap.domain.exceptions.agent_exceptions import (
    StepFailed,
    StoreUnavailable,
    Superseded,
    Transient,
)
from gmap.domain.model.chat import Chat, Message, NewReply, Summary
from gmap.domain.model.file import FileRecord, run_prefix
from gmap.domain.model.memory import Learned, Memory
from gmap.domain.model.run import Outcome, Run, Usage, WorkspaceKind
from gmap.domain.model.tool import ToolCall, ToolResult, ToolSpec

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


def tool_reply(*calls: tuple[str, str], text: str = "", **numbers: int) -> dict[str, Any]:
    """A reply that asks for tools: (name, arguments) for each. Their ids are call-0, call-1 ..."""
    reply = model_reply(text, "tool_calls", **numbers)
    reply["tool_calls"] = [
        ToolCall(id=f"call-{i}", name=name, arguments=arguments)
        for i, (name, arguments) in enumerate(calls)
    ]
    return reply


class FakeChatStore:
    """Behaves as the real store promises: scoped to one chat, writes are fenced and repeatable.
    It is a ToolStore too."""

    def __init__(self, history: list[tuple[str, str, int]], run_id: str = "r-1") -> None:
        """`history`: (role, content, tokens) per message, the last being the new user message."""
        self.messages: dict[int, Message] = {
            i: Message(
                seq=i, role=role, content=content, tokens=tokens, created_at="t", run_id="r-0"
            )
            for i, (role, content, tokens) in enumerate(history, start=1)
        }
        self.results: dict[tuple[int, int], Message] = {}  # (reply seq, call index) -> result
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
        found: list[Message] = []
        for seq in sorted(self.messages):
            if seq > self.chat["summary_upto"]:
                found += [self.messages[seq], *self._results_of(seq)]
        return found

    def _results_of(self, seq: int) -> list[Message]:
        return [self.results[key] for key in sorted(self.results) if key[0] == seq]

    def load_round(self, run: Run, seq: int) -> list[Message]:
        reply = self.messages.get(seq)
        if reply is None or reply["role"] != "assistant" or reply["run_id"] != run["run_id"]:
            raise LookupError("no such reply")
        return [reply, *self._results_of(seq)]

    def save_tool_result(self, run: Run, seq: int, index: int, result: ToolResult) -> None:
        message = Message(
            seq=seq,
            role="tool",
            content=result["content"],
            tokens=result["tokens"],
            created_at="t",
            run_id=run["run_id"],
            call_id=result["call_id"],
            is_error=result["is_error"],
        )
        self.results.setdefault((seq, index), message)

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
        message["reasoning"] = reply["reasoning"]
        if "tool_calls" in reply:
            message["tool_calls"] = reply["tool_calls"]
        self.messages[seq] = message
        self.chat["next_seq"] = seq + 1
        self.chat["ctx_tokens"] = reply["ctx_tokens"]
        self.chat["ctx_messages"] += 1
        return message

    def find_reply(self, run: Run) -> int | None:
        for seq, message in self.messages.items():
            mine = message["role"] == "assistant" and message["run_id"] == run["run_id"]
            if mine and "tool_calls" not in message:
                return seq
        return None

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
        self.requests: list[list[dict[str, Any]]] = []
        self.tools: list[list[str]] = []  # per request: the names of the tools it came with
        self.may_use_tools: list[bool] = []
        self.max_tokens: list[int] = []
        self.on_call: Callable[[], None] | None = None  # runs while the answer is being written
        self.can_be_stopped: list[bool] = []  # per request: was `still_wanted` given?

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        tools: Sequence[ToolSpec] = (),
        may_use_tools: bool = True,
        still_wanted: Callable[[], bool] | None = None,
    ) -> Any:
        self.requests.append(messages)
        self.max_tokens.append(max_tokens)
        self.tools.append([tool["name"] for tool in tools])
        self.may_use_tools.append(may_use_tools)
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

    def run(
        self,
        name: str,
        fn: Callable[[], Any],
        *,
        retry: bool = False,
        patient: bool = False,
        paid: bool = False,
    ) -> Any:
        self.names.append(name)
        if name in self.saved:
            return self.saved[name]
        attempts = 3 if retry or paid else 1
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


class FakeFileStore:
    """A FileStore and FileApi. Files are kept by owner and workspace, as the real one keeps them.
    With `failures`, that many of the next saves fail for the moment."""

    def __init__(self, failures: int = 0) -> None:
        self.files: dict[tuple[str, str, str], tuple[FileRecord, bytes]] = {}
        self.failures = failures
        self.saves = 0

    def save(self, user_id: str, space_id: str, record: FileRecord, data: bytes) -> None:
        self.saves += 1
        if self.failures:
            self.failures -= 1
            raise StoreUnavailable("files")
        self.files[user_id, space_id, record["file_id"]] = (record, data)

    def load(self, user_id: str, space_id: str, file_id: str) -> tuple[FileRecord, bytes]:
        found = self.files.get((user_id, space_id, file_id))
        if not found:
            raise LookupError("no such file")
        return found

    def find(self, user_id: str, space_id: str, file_id: str) -> FileRecord:
        return self.load(user_id, space_id, file_id)[0]

    def newest(
        self, user_id: str, space_id: str, limit: int, run_id: str | None = None
    ) -> list[FileRecord]:
        prefix = run_prefix(run_id) if run_id else "f-"
        mine = [
            record
            for (user, space, file_id), (record, _) in self.files.items()
            if (user, space) == (user_id, space_id) and file_id.startswith(prefix)
        ]
        return sorted(mine, key=lambda record: record["file_id"], reverse=True)[:limit]

    def download_url(self, user_id: str, space_id: str, file_id: str, seconds: int) -> str:
        self.find(user_id, space_id, file_id)
        return f"https://files.invalid/{file_id}?expires={seconds}"
