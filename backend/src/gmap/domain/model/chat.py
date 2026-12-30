"""What a chat is made of. Plain dicts, so they can be stored and checkpointed as they are."""

from typing import NotRequired, TypedDict

from gmap.domain.model.tool import ToolCall

MAX_MESSAGE_CHARS = 20_000  # one message from the user


class Message(TypedDict):
    seq: int  # 1, 2, 3 ... in the order the chat happened; a tool result has its reply's seq
    role: str  # "user", "assistant" or "tool" (the result of one tool call)
    content: str
    tokens: int  # what this message costs in the model's context (see domain/model/context.py)
    created_at: str  # ISO 8601, UTC
    run_id: str  # the run that wrote it
    truncated: NotRequired[bool]  # the model hit its output limit part-way
    reasoning: NotRequired[str]  # assistant: the model's thinking. For the model, never the user
    tool_calls: NotRequired[list[ToolCall]]  # assistant: absent when it used no tool
    call_id: NotRequired[str]  # tool: the call this is the result of
    is_error: NotRequired[bool]  # tool: the call failed, and `content` says why


class Summary(TypedDict):
    """Stands in for every message up to and including `upto`."""

    upto: int
    text: str
    tokens: int


class Chat(TypedDict):
    chat_id: str
    title: str
    next_seq: int  # the seq the next message gets
    summary_upto: int  # messages up to this seq are covered by the summary; 0 = no summary yet
    learned_upto: int  # messages up to this seq were already read for notes about the user
    ctx_tokens: int  # best estimate of the size of the next request to the model
    ctx_messages: int  # messages after summary_upto
    created_at: str
    updated_at: str
    active_run_id: NotRequired[str]  # the one run allowed to write to this chat
    lease_until: NotRequired[int]  # epoch seconds: a run that stops answering loses its place


def holds_chat(chat: Chat, run_id: str) -> bool:
    """False once an interrupt or a cancel has taken the chat from the run."""
    return chat.get("active_run_id") == run_id


class NewReply(TypedDict):
    """What a run hands the store to save as one assistant message: the answer, or a reply that
    asks for tools."""

    content: str  # can be empty when it asks for tools
    reasoning: str
    tool_calls: NotRequired[list[ToolCall]]  # absent when it used no tool
    tokens: int  # what the content costs in later requests
    ctx_tokens: int  # the real size of the request that produced it, plus this content
    truncated: bool


class MessagePage(TypedDict):
    messages: list[Message]
    has_more: bool
    summary_upto: int  # messages up to here were summarised for the model; all are still shown


class RunStatus(TypedDict):
    run_id: str
    chat_id: str
    user_seq: int
    status: str  # "running", "done", "failed", "interrupted" or "cancelled"
    error: NotRequired[str]  # a Failure code
    reply_seq: NotRequired[int]
    interrupted_by: NotRequired[str]  # the run that took the chat over
