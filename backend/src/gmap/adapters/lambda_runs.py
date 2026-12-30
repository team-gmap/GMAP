import json
from typing import Any

# The agent function is invoked through an alias, never $LATEST: a run that is waiting keeps
# running the code it started with, even after a new version is deployed.
ALIAS = "live"


class LambdaRunStarter:
    def __init__(self, client: Any, function_name: str, alias: str = ALIAS) -> None:
        self._client, self._function, self._alias = client, function_name, alias

    def start(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        """Start the durable execution and return at once. Ids only: the message text stays in
        the chat store, the user's key stays in the vault."""
        self._client.invoke(
            FunctionName=self._function,
            Qualifier=self._alias,
            InvocationType="Event",  # asynchronous: the run outlives this request
            DurableExecutionName=run_id,  # the same run cannot be started twice
            Payload=json.dumps(
                {"user_id": user_id, "space_id": space_id, "chat_id": chat_id, "run_id": run_id}
            ),
        )
