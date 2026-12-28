import json

import boto3
from botocore.stub import Stubber

from gmap.adapters.lambda_runs import LambdaRunStarter


def lambda_client():
    return boto3.client(
        "lambda",
        region_name="ap-southeast-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


def test_a_run_is_started_through_the_alias_asynchronously_and_only_once_per_run_id():
    client = lambda_client()
    ids = {"user_id": "u1", "space_id": "personal", "chat_id": "c-1", "run_id": "r-1"}
    with Stubber(client) as stub:  # checks every parameter against AWS's own service model
        stub.add_response(
            "invoke",
            {"StatusCode": 202},
            expected_params={
                "FunctionName": "gmap-dev-agent",
                "Qualifier": "live",
                "InvocationType": "Event",
                "DurableExecutionName": "r-1",
                "Payload": json.dumps(ids),
            },
        )
        LambdaRunStarter(client, "gmap-dev-agent").start("u1", "personal", "c-1", "r-1")
        stub.assert_no_pending_responses()


def test_a_run_that_is_still_going_is_found_by_its_name_and_stopped():
    client = lambda_client()
    function = "arn:aws:lambda:ap-southeast-2:123456789012:function:gmap-dev-agent:1"
    arn = f"{function}/durable-execution/r-1/abc"
    with Stubber(client) as stub:
        stub.add_response(
            "list_durable_executions_by_function",
            {
                "DurableExecutions": [
                    {
                        "DurableExecutionArn": arn,
                        "DurableExecutionName": "r-1",
                        "FunctionArn": function,
                        "Status": "RUNNING",
                        "StartTimestamp": "2026-12-18T09:00:00Z",
                    }
                ]
            },
            expected_params={
                "FunctionName": "gmap-dev-agent",
                "Qualifier": "live",
                "DurableExecutionName": "r-1",
                "Statuses": ["RUNNING"],
            },
        )
        stub.add_response(
            "stop_durable_execution",
            {"StopTimestamp": "2026-12-18T09:00:01Z"},
            expected_params={"DurableExecutionArn": arn},
        )
        LambdaRunStarter(client, "gmap-dev-agent").stop("r-1")
        stub.assert_no_pending_responses()


def test_stopping_a_run_that_already_ended_stops_nothing():
    client = lambda_client()
    with Stubber(client) as stub:
        stub.add_response("list_durable_executions_by_function", {"DurableExecutions": []})
        LambdaRunStarter(client, "gmap-dev-agent").stop("r-1")
        stub.assert_no_pending_responses()  # and no stop call was made: the stub would refuse it
