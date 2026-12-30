"""What a chat is made of. Plain dicts, so they can be stored and checkpointed as they are."""

from typing import NotRequired, TypedDict

MAX_MESSAGE_CHARS = 20_000  # one message from the user


class Message(TypedDict):
    seq: int  # 1, 2, 3 ... in the order the chat happened; never reused
    role: str  # "user" or "assistant"
    content: str
    tokens: int  # what this message costs in the model's context (see domain/model/context.py)
    created_at: str  # ISO 8601, UTC
    run_id: str  # the run that wrote it
    truncated: NotRequired[bool]  # the model hit its output limit part-way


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


class NewReply(TypedDict):
    """What a run hands the store to save as the assistant's message."""

    content: str
    reasoning: str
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
