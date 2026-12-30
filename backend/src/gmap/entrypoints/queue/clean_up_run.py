"""Behind the agent's dead-letter queue: close the runs the agent could not close itself.

Lambda puts the event the agent was started with on that queue when a durable execution fails,
times out or is stopped. If this function fails too, SQS hands it the message again, and after a
few tries moves it to a second queue (see infra/sqs-failed-runs.tf).
"""

import json
import logging
import os
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.command_handlers.clean_up import clean_up_run
from gmap.domain.ports.chat_ports import ChatStore
from gmap.entrypoints.api.http import aws_config

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass(frozen=True)
class Deps:
    chats: ChatStore


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.dynamo_chats import DynamoChatStore

    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())  # no type stubs
    return Deps(DynamoChatStore(dynamodb.Table(os.environ["TABLE_NAME"])))


def handler(event: dict[str, Any], context: Any) -> None:
    d = deps()
    # Terraform sets the batch size to 1, so an error here returns only its own message.
    for record in event["Records"]:
        # The ids our own start function sent to the agent. Nobody else can write to this queue.
        ids = json.loads(record["body"])
        user_id, space_id, run_id = ids["user_id"], ids["space_id"], ids["run_id"]
        outcome = clean_up_run(user_id, space_id, run_id, d.chats)
        # "found" is what the table showed. A run that had already ended keeps its own status.
        logger.info(
            json.dumps({"event": "run_cleaned_up", "run_id": run_id, "found": outcome["status"]})
        )
