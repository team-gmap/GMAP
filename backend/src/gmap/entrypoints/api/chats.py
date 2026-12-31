"""The read side of the API.

GET  /v1/chats?before=&limit=          the user's chats, newest first
GET  /v1/chats/{chat_id}/messages      the whole history, oldest first: ?after=<seq>&limit=
GET  /v1/runs/{run_id}                 is the answer ready?
"""

import os
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.exceptions.chat_exceptions import ChatNotFound
from gmap.domain.model.chat import Chat, Message, RunStatus
from gmap.domain.model.ids import is_chat_id, is_run_id
from gmap.domain.model.run import FAILURE_TEXT, PERSONAL_SPACE, STATUS_TEXT, Failure
from gmap.domain.ports.chat_ports import ChatApi
from gmap.entrypoints.api.http import (
    aws_config,
    bad_request,
    int_param,
    not_found,
    reply,
    unauthorised,
    verified_user,
)

# (default, least, most) for int_param
CHATS_PER_PAGE = (30, 1, 100)
MESSAGES_PER_PAGE = (100, 1, 200)


@dataclass(frozen=True)
class Deps:
    chats: ChatApi


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore

    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())  # no type stubs
    return Deps(DynamoChatStore(dynamodb.Table(os.environ["TABLE_NAME"])))


def _chat_view(chat: Chat) -> dict[str, str]:
    keep = ("chat_id", "title", "created_at", "updated_at")
    return {name: chat[name] for name in keep}  # type: ignore[literal-required]


def _message_view(message: Message) -> dict[str, Any]:
    """What the user may see of a message: never the model's thinking. A reply that only asks for
    tools has no text, but it always has tools_used."""
    view: dict[str, Any] = {key: message[key] for key in ("seq", "role", "content", "created_at")}  # type: ignore[literal-required]
    if message.get("truncated"):
        view["truncated"] = True
    if "tool_calls" in message:
        # Names only: what the model asked for and what came back can hold anything.
        view["tools_used"] = [call["name"] for call in message["tool_calls"]]
    return view


def run_view(run: RunStatus) -> dict[str, Any]:
    view: dict[str, Any] = {
        "run_id": run["run_id"],
        "chat_id": run["chat_id"],
        "user_seq": run["user_seq"],
        "status": run["status"],
    }
    for optional in ("reply_seq", "interrupted_by"):
        if optional in run:
            view[optional] = run[optional]  # type: ignore[literal-required]
    if "error" in run:
        view["error"] = run["error"]
        try:
            view["message"] = FAILURE_TEXT[Failure(run["error"])]
        except ValueError:
            pass
    elif run["status"] in STATUS_TEXT:
        view["message"] = STATUS_TEXT[run["status"]]
    return view


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)
    if user_id is None:
        return unauthorised()
    chats = deps().chats
    path = event.get("pathParameters") or {}
    query = event.get("queryStringParameters") or {}

    match (event.get("httpMethod"), event.get("resource")):
        case ("GET", "/v1/chats"):
            limit = int_param(query, "limit", *CHATS_PER_PAGE)
            before = query.get("before")
            if limit is None or (before is not None and not is_chat_id(before)):
                return bad_request(
                    "limit must be a positive number and before a chat id.", "INVALID_PARAMETER"
                )
            found = chats.list_chats(user_id, PERSONAL_SPACE, before, limit)
            return reply(200, {"chats": [_chat_view(c) for c in found]})

        case ("GET", "/v1/chats/{chat_id}/messages"):
            chat_id = path.get("chat_id")
            if not is_chat_id(chat_id):
                return not_found()
            assert chat_id is not None
            after = int_param(query, "after", 0, 0, 10**9)
            limit = int_param(query, "limit", *MESSAGES_PER_PAGE)
            if after is None or limit is None:
                return bad_request(
                    "after must be 0 or more and limit a positive number.", "INVALID_PARAMETER"
                )
            try:
                page = chats.read_messages(user_id, PERSONAL_SPACE, chat_id, after, limit)
            except ChatNotFound:
                return not_found()
            return reply(
                200,
                {
                    "messages": [_message_view(m) for m in page["messages"]],
                    "has_more": page["has_more"],
                    "summarised_up_to": page["summary_upto"],
                },
            )

        case ("GET", "/v1/runs/{run_id}"):
            run_id = path.get("run_id")
            if not is_run_id(run_id):
                return not_found()
            assert run_id is not None
            try:
                return reply(200, run_view(chats.get_run(user_id, PERSONAL_SPACE, run_id)))
            except LookupError:
                return not_found()

    return not_found()
