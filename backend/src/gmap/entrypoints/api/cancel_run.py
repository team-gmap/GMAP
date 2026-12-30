"""POST /v1/runs/{run_id}/cancel: stop an answer that is being written, with no new message.

This only takes the chat away from the run. The agent looks at the chat every few seconds while
the model writes, sees that it lost it, and hangs up on the model (see command_handlers/loop.py).
"""

import os
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.model.ids import is_run_id
from gmap.domain.model.run import PERSONAL_SPACE
from gmap.domain.ports.chat_ports import ChatApi
from gmap.entrypoints.api.chats import run_view
from gmap.entrypoints.api.http import aws_config, not_found, reply, unauthorised, verified_user


@dataclass(frozen=True)
class Deps:
    chats: ChatApi


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore

    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())  # no type stubs
    return Deps(DynamoChatStore(dynamodb.Table(os.environ["TABLE_NAME"])))


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)
    if user_id is None:
        return unauthorised()
    run_id = (event.get("pathParameters") or {}).get("run_id")
    if not is_run_id(run_id):
        return not_found()
    assert run_id is not None
    d = deps()
    try:
        d.chats.cancel_run(user_id, PERSONAL_SPACE, run_id)
        status = d.chats.get_run(user_id, PERSONAL_SPACE, run_id)
    except LookupError:
        return not_found()
    return reply(200, run_view(status))
