"""The only durable function: it answers one user message, then learns from it. It wires real
parts into the loop.

A resumed run replays this function from its first line. Finished steps return what they saved;
nothing outside a step may touch storage, the clock or the network.
"""

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache, partial
from typing import Any

from aws_durable_execution_sdk_python import DurableContext, durable_execution

from gmap.adapters.durable_steps import DurableSteps
from gmap.domain.command_handlers.learn import learn
from gmap.domain.command_handlers.loop import run_agent
from gmap.domain.command_handlers.tools.current_time_tool import current_time_tool
from gmap.domain.command_handlers.tools.excel_tools import excel_tools
from gmap.domain.command_handlers.tools.toolbox import Toolbox
from gmap.domain.model.context import ContextPolicy
from gmap.domain.ports.agent_ports import Model
from gmap.domain.ports.chat_ports import ChatStore
from gmap.entrypoints.agent.config import policy_from_env

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass(frozen=True)
class Deps:
    """Everything the handler needs from outside. Holds clients and settings, never user data."""

    chats: ChatStore
    model_for: Callable[[str], Model]  # the model, set up with that user's own key
    policy: ContextPolicy
    toolbox: Toolbox | None = None  # None: the model is offered no tools


@cache
def deps() -> Deps:
    import boto3
    from botocore.config import Config

    from gmap.adapters.deepseek import CONTEXT_WINDOW_TOKENS, DeepSeekModel
    from gmap.adapters.dynamo_chats import DynamoChatStore
    from gmap.adapters.excel import ExcelWorkbooks
    from gmap.adapters.secrets import SecretVault
    from gmap.adapters.stored_files import StoredFiles, s3_client

    aws = Config(
        connect_timeout=2,
        read_timeout=10,
        retries={"mode": "standard", "total_max_attempts": 3},
    )
    dynamodb: Any = boto3.resource("dynamodb", config=aws)  # no type stubs
    table = dynamodb.Table(os.environ["TABLE_NAME"])
    vault = SecretVault(table, boto3.client("kms", config=aws), os.environ["KMS_KEY_ID"])
    model_name = os.environ["DEEPSEEK_MODEL"]

    def model_for(user_id: str) -> Model:
        # The key is read from the vault inside the step that calls the model, then dropped.
        return DeepSeekModel(lambda: vault.load(f"USER#{user_id}", "deepseek"), model_name)

    policy = policy_from_env(os.environ, CONTEXT_WINDOW_TOKENS)
    store = DynamoChatStore(table)
    files = StoredFiles(table, s3_client(None), os.environ["FILES_BUCKET"])
    now = partial(datetime.now, UTC)
    tools = (current_time_tool(now), *excel_tools(files, ExcelWorkbooks(), now))
    toolbox = Toolbox(tools, store)
    return Deps(store, model_for, policy, toolbox)


@durable_execution
def handler(event: dict[str, Any], context: DurableContext) -> dict[str, str]:
    d = deps()
    steps = DurableSteps(context)
    # Only ids arrive in the event, from our own start function. The record is the truth.
    user_id, space_id, run_id = event["user_id"], event["space_id"], event["run_id"]
    run = steps.run("load-run", lambda: d.chats.load_run(user_id, space_id, run_id), retry=True)

    model = d.model_for(run["user_id"])
    outcome = run_agent(run, d.chats, model, steps, d.policy, toolbox=d.toolbox)
    steps.run("finish", lambda: d.chats.finish_run(run, outcome), patient=True)
    # Only now, with the answer saved and the chat handed back: the user is not kept waiting,
    # and whatever goes wrong while learning leaves the answer as it is.
    learned = learn(run, outcome, d.chats, model, steps, d.policy)

    # No message text and no key: ids, the result and counts only.
    logger.info(
        json.dumps(
            {
                "event": "run_finished",
                "run_id": run["run_id"],
                "chat_id": run["chat_id"],
                "status": outcome["status"],
                "error": outcome.get("error"),
                "compacted": outcome["compacted"],
                "usage": outcome.get("usage"),
                "tool_calls": outcome.get("tool_calls", 0),
                "hit_limit": outcome.get("hit_limit", False),
                "learned": learned,
            }
        )
    )
    result = {"status": outcome["status"]}
    if "error" in outcome:
        result["error"] = outcome["error"].value
    return result
