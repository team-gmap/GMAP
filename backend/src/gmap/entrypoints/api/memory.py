"""What the agent remembers about the user, for the user to see and delete.

GET    /v1/memory                  the notes, newest first
DELETE /v1/memory/{memory_id}      forget one
DELETE /v1/memory                  forget everything
"""

import os
import re
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.model.memory import Memory
from gmap.domain.model.run import PERSONAL_SPACE
from gmap.domain.ports.chat_ports import ChatApi
from gmap.entrypoints.api.http import aws_config, not_found, reply, unauthorised, verified_user

MEMORY_ID = re.compile(r"m-[0-9a-f]{20}")


@dataclass(frozen=True)
class Deps:
    chats: ChatApi


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore

    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())  # no type stubs
    return Deps(DynamoChatStore(dynamodb.Table(os.environ["TABLE_NAME"])))


def _view(note: Memory) -> dict[str, str]:
    keep = ("memory_id", "kind", "text", "updated_at")
    return {name: note[name] for name in keep}  # type: ignore[literal-required]


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)
    if user_id is None:
        return unauthorised()
    chats = deps().chats

    match (event.get("httpMethod"), event.get("resource")):
        case ("GET", "/v1/memory"):
            notes = chats.list_memories(user_id, PERSONAL_SPACE)
            return reply(200, {"memories": [_view(n) for n in notes]})

        case ("DELETE", "/v1/memory"):
            return reply(200, {"deleted": chats.forget_all(user_id, PERSONAL_SPACE)})

        case ("DELETE", "/v1/memory/{memory_id}"):
            memory_id = (event.get("pathParameters") or {}).get("memory_id")
            if not isinstance(memory_id, str) or not MEMORY_ID.fullmatch(memory_id):
                return not_found()
            try:
                chats.forget_memory(user_id, PERSONAL_SPACE, memory_id)
            except LookupError:
                return not_found()
            return reply(204)

    return not_found()
