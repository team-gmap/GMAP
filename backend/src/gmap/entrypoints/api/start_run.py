"""POST /v1/runs: save the user's message and start a run to answer it.

Body: {"prompt": "...", "chat_id": "c-...", "interrupt": true}
  chat_id    optional. Without it a new chat is started; with it the message continues that chat.
  interrupt  optional. If a run is still answering the chat, take the chat over from it: the
             old run is cut off and the new one sees everything, including the old message.
"""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.exceptions.chat_exceptions import ChatBusy, ChatNotFound
from gmap.domain.model.chat import MAX_MESSAGE_CHARS
from gmap.domain.model.ids import is_chat_id, new_id
from gmap.domain.model.run import FAILURE_TEXT, PERSONAL_SPACE, Failure
from gmap.domain.ports.chat_ports import ChatApi
from gmap.entrypoints.api.http import (
    aws_config,
    bad_request,
    json_object,
    not_found,
    problem,
    reply,
    unauthorised,
    verified_user,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass(frozen=True)
class Deps:
    chats: ChatApi
    has_key: Callable[[str, str], bool]  # (owner, provider)
    launch: Callable[[str, str, str, str], None]  # (user, space, chat, run)
    stop: Callable[[str], None]  # (run): stop its durable execution


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore
    from gmap.adapters.lambda_runs import LambdaRunStarter
    from gmap.adapters.secrets import SecretVault

    aws = aws_config()
    dynamodb: Any = boto3.resource("dynamodb", config=aws)  # no type stubs
    table = dynamodb.Table(os.environ["TABLE_NAME"])
    vault = SecretVault(table, boto3.client("kms", config=aws), os.environ["KMS_KEY_ID"])
    starter = LambdaRunStarter(boto3.client("lambda", config=aws), os.environ["AGENT_FUNCTION"])
    return Deps(DynamoChatStore(table), vault.has, starter.start, starter.stop)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)  # the only source of who is asking
    if user_id is None:
        return unauthorised()
    body = json_object(event)
    if body is None:
        return bad_request("The request body must be a JSON object.")

    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return bad_request("prompt must be a non-empty string.", "INVALID_PROMPT")
    if len(prompt) > MAX_MESSAGE_CHARS:
        return bad_request(
            f"prompt must be at most {MAX_MESSAGE_CHARS} characters.", "INVALID_PROMPT"
        )
    interrupt = body.get("interrupt", False)
    if not isinstance(interrupt, bool):
        return bad_request("interrupt must be true or false.")
    chat_id = body.get("chat_id")
    if "chat_id" in body and not is_chat_id(chat_id):
        return not_found()

    d = deps()
    if not d.has_key(f"USER#{user_id}", "deepseek"):  # fail now, not after the run has started
        return problem(409, "NO_KEY", FAILURE_TEXT[Failure.NO_KEY])

    run_id = new_id("r")
    try:
        if chat_id is None:
            chat_id = d.chats.create_chat(user_id, PERSONAL_SPACE)["chat_id"]
        assert isinstance(chat_id, str)
        if interrupt:
            seq, cut_off = d.chats.take_over_turn(user_id, PERSONAL_SPACE, chat_id, run_id, prompt)
        else:
            seq, cut_off = (
                d.chats.start_turn(user_id, PERSONAL_SPACE, chat_id, run_id, prompt),
                None,
            )
    except ChatNotFound:
        return not_found()
    except ChatBusy:
        return problem(
            409,
            "CHAT_BUSY",
            "The last message is still being answered. Send this again with interrupt set to "
            "true to stop that answer and continue from here.",
        )

    try:
        d.launch(user_id, PERSONAL_SPACE, chat_id, run_id)
    except Exception:
        # The run never began, so nothing will ever release the chat: do it here. The cause is
        # logged (class only) and not returned: it could name internal resources.
        logger.exception("could not start run %s", run_id)
        d.chats.abort_turn(user_id, PERSONAL_SPACE, chat_id, run_id)
        return problem(
            500, "AGENT_START_FAILED", "The run was created but the agent could not be started."
        )

    if cut_off:
        try:  # saves money, nothing else: the old run is already shut out of the chat
            d.stop(cut_off)
        except Exception:
            logger.exception("could not stop interrupted run %s", cut_off)
    logger.info('{"event": "run_started", "run_id": "%s", "chat_id": "%s"}', run_id, chat_id)
    started: dict[str, Any] = {
        "run_id": run_id,
        "chat_id": chat_id,
        "seq": seq,
        "status": "running",
    }
    if cut_off:
        started["interrupted_run_id"] = cut_off
    return reply(202, started)
