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

    def stop(self, run_id: str) -> None:
        """Stop the run's durable execution, if it is still going. This saves money and nothing
        else: a run that was interrupted is already shut out of the chat by the store, so it
        cannot write whatever it does until it stops."""
        found = self._client.list_durable_executions_by_function(
            FunctionName=self._function,
            Qualifier=self._alias,
            DurableExecutionName=run_id,
            Statuses=["RUNNING"],
        )
        for execution in found["DurableExecutions"]:
            self._client.stop_durable_execution(
                DurableExecutionArn=execution["DurableExecutionArn"]
            )
