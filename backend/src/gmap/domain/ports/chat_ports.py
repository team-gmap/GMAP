from typing import Protocol

from gmap.domain.model.chat import Chat, Message, MessagePage, NewReply, RunStatus, Summary
from gmap.domain.model.memory import Learned, Memory
from gmap.domain.model.run import Outcome, Run
from gmap.domain.model.tool import ToolResult


class ChatStore(Protocol):
    """Everything a run reads and writes. Every call is scoped to the run's owner and chat.
    Any of them may raise StoreUnavailable: the store failed for the moment.
    The three that save what a model wrote (save_summary, commit_reply, apply_learned) wait
    out such a failure themselves: the caller will not ask the model again."""

    def load_run(self, user_id: str, space_id: str, run_id: str) -> Run:
        """Raises LookupError if the owner has no such run."""
        ...

    def load_chat(self, run: Run) -> Chat: ...

    def load_summary(self, run: Run, chat: Chat) -> Summary | None: ...

    def load_messages(self, run: Run, chat: Chat) -> list[Message]:
        """The messages after the summary, oldest first."""
        ...

    def save_summary(self, run: Run, summary: Summary, ctx_tokens: int, ctx_messages: int) -> None:
        """Save it and move the chat's summary mark. Safe to repeat.
        Raises Superseded if the run no longer holds the chat."""
        ...

    def commit_reply(self, run: Run, seq: int, reply: NewReply) -> Message:
        """Save the reply as message `seq` and update the chat's size. Safe to repeat: a second
        call returns the message already saved. Raises Superseded if the run lost the chat."""
        ...

    def find_reply(self, run: Run) -> int | None:
        """The seq of the answer this run saved, or None if it saved none. A reply that asks for
        tools is not an answer."""
        ...

    def load_memories(self, run: Run) -> list[Memory]:
        """The notes about this run's owner in this workspace: at most MAX_MEMORIES of them."""
        ...

    def apply_learned(self, run: Run, learned: Learned, upto: int) -> None:
        """Write what was learned and mark the chat as read up to `upto`. Safe to repeat. Needs
        no hold on the chat: it runs after the run has let go of it."""
        ...

    def finish_run(self, run: Run, outcome: Outcome) -> None:
        """Record how the run ended and let go of the chat, if the run still holds it. Safe to
        repeat. A run that was interrupted or cancelled keeps that status."""
        ...


class ToolStore(Protocol):
    """What a run needs besides ChatStore when the model may use tools. Scoped the same way."""

    def load_round(self, run: Run, seq: int) -> list[Message]:
        """The reply this run saved as message `seq`, then the results saved for it so far.
        Raises LookupError if this run saved no such reply."""
        ...

    def save_tool_result(self, run: Run, seq: int, index: int, result: ToolResult) -> None:
        """Save what came of call number `index` (from 0) of reply `seq`. Safe to repeat: the
        first result saved stays. Needs no hold on the chat: a tool that finishes just after an
        interrupt has done its work, and the next run has to know that."""
        ...


class ChatApi(Protocol):
    """What the request handlers need: start a turn, read history. Every call is scoped to the
    owner's id, which the handler takes from the verified token and from nowhere else.
    Any of them may raise StoreUnavailable: the store failed for the moment."""

    def create_chat(self, user_id: str, space_id: str) -> Chat: ...

    def list_chats(self, user_id: str, space_id: str, before: str | None, limit: int) -> list[Chat]:
        """Newest first. `before` is the chat_id of the last one already seen."""
        ...

    def read_messages(
        self, user_id: str, space_id: str, chat_id: str, after: int, limit: int
    ) -> MessagePage:
        """Messages with seq > after, oldest first. Raises ChatNotFound."""
        ...

    def start_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> int:
        """Save the user's message, take hold of the chat and create the run record.
        Returns the message's seq. Raises ChatNotFound or ChatBusy."""
        ...

    def take_over_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> tuple[int, str | None]:
        """Like start_turn, but if a run is still working on the chat it is cut off: the new
        run takes the chat in one atomic step and the old one can write nothing more. Returns
        the message's seq and the id of the run that was cut off (None if none was working,
        or if its answer was already saved). Raises ChatNotFound."""
        ...

    def abort_turn(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        """Undo the hold taken by start_turn when the run could not be started."""
        ...

    def cancel_run(self, user_id: str, space_id: str, run_id: str) -> bool:
        """Stop a run and free its chat, with no new message. True if this call stopped it,
        False if it had already ended. Raises LookupError if the owner has no such run."""
        ...

    def list_memories(self, user_id: str, space_id: str) -> list[Memory]:
        """What is remembered about the user in this workspace, newest first."""
        ...

    def forget_memory(self, user_id: str, space_id: str, memory_id: str) -> None:
        """Raises LookupError if the owner has no such note."""
        ...

    def forget_all(self, user_id: str, space_id: str) -> int:
        """Delete every note of this owner and workspace. Returns how many."""
        ...

    def get_run(self, user_id: str, space_id: str, run_id: str) -> RunStatus:
        """Raises LookupError if the owner has no such run."""
        ...
