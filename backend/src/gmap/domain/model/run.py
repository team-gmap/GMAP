from enum import StrEnum
from typing import NotRequired, TypedDict

from gmap.domain.model.tool import ToolCall

# One run = one durable execution = one answer to one user message.
RUN_LEASE_SECONDS = 30 * 60  # a run that goes quiet this long loses its hold on the chat
PERSONAL_SPACE = "personal"  # the one workspace an Individual user has


class WorkspaceKind(StrEnum):
    INDIVIDUAL = "individual"
    BUSINESS = "business"


class Failure(StrEnum):
    """Why a run ended without an answer. Stored in the run record and shown to the client."""

    NO_KEY = "no_key"
    BAD_KEY = "bad_key"
    NO_BALANCE = "no_balance"
    MODEL_UNAVAILABLE = "model_unavailable"
    MODEL_REFUSED = "model_refused"
    REPLY_TOO_LONG = "reply_too_long"
    CONTEXT_TOO_LARGE = "context_too_large"
    SUPERSEDED = "superseded"
    TIMED_OUT = "timed_out"
    INTERNAL = "internal"


FAILURE_TEXT = {
    Failure.NO_KEY: "No model key is saved. Add your DeepSeek key, then try again.",
    Failure.BAD_KEY: "DeepSeek did not accept your key. Check it and save it again.",
    Failure.NO_BALANCE: "Your DeepSeek account has no balance left.",
    Failure.MODEL_UNAVAILABLE: "The model could not be reached. Try again in a minute.",
    Failure.MODEL_REFUSED: "The model did not accept the request.",
    Failure.REPLY_TOO_LONG: "The answer was too long to finish. Ask for something shorter.",
    Failure.CONTEXT_TOO_LARGE: "This chat is too long to continue. Start a new chat.",
    Failure.SUPERSEDED: "Another message took over this chat, so this answer was dropped.",
    Failure.TIMED_OUT: "The answer took too long and was stopped.",
    Failure.INTERNAL: "Something went wrong on our side.",
}


# TypedDicts are plain dicts, so Durable Functions can save them in a checkpoint.
class Run(TypedDict):
    user_id: str  # the Cognito sub
    space_id: str  # "personal", or a company id
    space_kind: WorkspaceKind
    run_id: str
    chat_id: str
    user_seq: int  # the user message this run answers
    trigger: str  # "user"; later "schedule" and "webhook"


class Usage(TypedDict):
    prompt_tokens: int  # everything sent
    cache_hit_tokens: int  # the part of it billed at the cheap cached rate
    completion_tokens: int  # everything written, thinking included
    reasoning_tokens: int  # the thinking part of it


class ModelReply(TypedDict):
    text: str  # can be empty when it asks for tools
    reasoning: str  # the model's thinking: goes back to the model with the rest of the reply
    finish_reason: str  # "stop", "tool_calls", or "length" when it ran into the output limit
    usage: Usage
    tool_calls: NotRequired[list[ToolCall]]  # absent when it used no tool


class Outcome(TypedDict):
    status: str  # "done" or "failed"
    compacted: bool
    error: NotRequired[Failure]
    reply_seq: NotRequired[int]
    usage: NotRequired[Usage]
    stopped_at: NotRequired[str]  # the step a failed run ended in


# What a client may show for a run that ended without an answer and without a failure.
STATUS_TEXT = {
    "interrupted": "A newer message took over before this was answered.",
    "cancelled": "This answer was stopped.",
}
