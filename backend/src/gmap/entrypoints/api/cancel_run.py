"""POST /v1/runs/{run_id}/cancel: stop an answer that is being written, with no new message."""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.model.ids import is_run_id
from gmap.domain.model.run import PERSONAL_SPACE
from gmap.domain.ports.chat_ports import ChatApi
from gmap.entrypoints.api.chats import run_view
from gmap.entrypoints.api.http import aws_config, not_found, reply, unauthorised, verified_user

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass(frozen=True)
class Deps:
    chats: ChatApi
    stop: Callable[[str], None]


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore
    from gmap.adapters.lambda_runs import LambdaRunStarter

    aws = aws_config()
    dynamodb: Any = boto3.resource("dynamodb", config=aws)  # no type stubs
    starter = LambdaRunStarter(boto3.client("lambda", config=aws), os.environ["AGENT_FUNCTION"])
    return Deps(DynamoChatStore(dynamodb.Table(os.environ["TABLE_NAME"])), starter.stop)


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
        stopped = d.chats.cancel_run(user_id, PERSONAL_SPACE, run_id)
        status = d.chats.get_run(user_id, PERSONAL_SPACE, run_id)
    except LookupError:
        return not_found()
    if stopped:
        try:  # saves money, nothing else: the run is already shut out of the chat
            d.stop(run_id)
        except Exception:
            logger.exception("could not stop cancelled run %s", run_id)
    return reply(200, run_view(status))
