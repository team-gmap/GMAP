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
