"""启动 Lambda（functions/start_run/app.py）的测试。在 backend/ 下跑：uv run pytest
Tests for the start Lambda (functions/start_run/app.py). Run from backend/: uv run pytest

DynamoDB 用 moto 模拟（条件写入等行为是真的）；lambda.invoke 换成假的 client，只记录调用时传了什么
（moto 模拟 Lambda 调用要 Docker）。凭证和 region 都是假的，绝不会碰到真的 AWS。
DynamoDB is mocked with moto (conditional writes behave for real); lambda.invoke is replaced by a fake client
that only records its arguments (moto needs Docker to run Lambda). Fake credentials and region guarantee real
AWS is never touched.
"""

import importlib.util
import json
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

APP_PATH = Path(__file__).parent.parent / "functions" / "start_run" / "app.py"
REGION = "ap-southeast-2"
TABLE_NAME = "gmap-test"
AGENT_ALIAS_ARN = "arn:aws:lambda:ap-southeast-2:123456789012:function:gmap-test-agent:live"
MAX_PROMPT_CHARS = 50
CALLER_SUB = "user-a"


class FakeLambdaClient:
    """代替 boto3 的 lambda client：记下每次 invoke 的参数，需要时抛出指定的错误。
    Stands in for boto3's lambda client: records each invoke's arguments and raises a given error on demand.
    """

    def __init__(self):
        self.invoke_calls = []
        self.error_to_raise = None

    def invoke(self, **kwargs):
        self.invoke_calls.append(kwargs)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        return {"StatusCode": 202}


@pytest.fixture
def start_run(monkeypatch):
    """在 moto 里建好表，再导入启动 Lambda，把它的 lambda client 换成假的。
    Creates the table in moto, imports the start Lambda, and swaps its lambda client for the fake one.
    """
    # 假的凭证和 region；去掉 AWS_PROFILE，免得读到本机真的 profile。
    # Fake credentials and region; drop AWS_PROFILE so the real local profile is never read.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)

    monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("AGENT_FUNCTION", AGENT_ALIAS_ARN)
    monkeypatch.setenv("MAX_PROMPT_CHARS", str(MAX_PROMPT_CHARS))

    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name=REGION)
        table = dynamodb.create_table(
            TableName=TABLE_NAME,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
        )

        # 两个 Lambda 的文件都叫 app.py，所以按路径导入并起一个独有的模块名。
        # Both Lambdas are app.py, so import by path under a module name of its own.
        spec = importlib.util.spec_from_file_location("start_run_app", APP_PATH)
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)

        fake_lambda = FakeLambdaClient()
        monkeypatch.setattr(app, "lambda_client", fake_lambda)

        yield app, table, fake_lambda


def make_event(body, sub=CALLER_SUB):
    """API Gateway（Lambda proxy + Cognito 授权器）交给 Lambda 的事件里，我们用到的部分。
    The parts we use of the event API Gateway (Lambda proxy + Cognito authorizer) hands to the Lambda.
    """
    claims = {"sub": sub}
    request_context = {"authorizer": {"claims": claims}}
    return {"requestContext": request_context, "body": body}


def all_items(table):
    response = table.scan()
    return response["Items"]


# ---------- 正常请求 / Valid request ----------


def test_valid_prompt_creates_run_and_starts_agent(start_run):
    app, table, fake_lambda = start_run
    event = make_event(json.dumps({"prompt": "你好"}))

    response = app.handler(event, None)

    assert response["statusCode"] == 202
    assert response["headers"]["Content-Type"] == "application/json"
    body = json.loads(response["body"])
    run_id = body["run_id"]
    assert run_id.startswith("r-")
    assert body["status"] == "running"

    items = all_items(table)
    assert len(items) == 1
    item = items[0]
    assert item["pk"] == f"USER#{CALLER_SUB}"
    assert item["sk"] == f"RUN#{run_id}"
    assert item["run_id"] == run_id
    assert item["trigger"] == "user"
    assert item["status"] == "running"
    assert item["prompt"] == "你好"
    assert item["created_at"] == item["updated_at"]

    assert len(fake_lambda.invoke_calls) == 1
    call = fake_lambda.invoke_calls[0]
    assert call["FunctionName"] == AGENT_ALIAS_ARN
    assert call["InvocationType"] == "Event"
    payload = json.loads(call["Payload"])
    assert payload == {"user_id": CALLER_SUB, "run_id": run_id}


def test_prompt_exactly_at_limit_is_accepted(start_run):
    app, table, fake_lambda = start_run
    prompt = "a" * MAX_PROMPT_CHARS
    event = make_event(json.dumps({"prompt": prompt}))

    response = app.handler(event, None)

    assert response["statusCode"] == 202
    assert len(all_items(table)) == 1


# ---------- 不合法的请求：400，什么都不写、不启动 agent / Bad requests: 400, nothing written or started ----------


BAD_BODIES = [
    pytest.param(None, "BAD_REQUEST_BODY", id="no-body"),
    pytest.param("not json", "BAD_REQUEST_BODY", id="not-json"),
    pytest.param("[]", "BAD_REQUEST_BODY", id="not-an-object"),
    pytest.param("{}", "INVALID_PROMPT", id="no-prompt"),
    pytest.param(json.dumps({"prompt": 123}), "INVALID_PROMPT", id="prompt-not-a-string"),
    pytest.param(json.dumps({"prompt": "   \n"}), "INVALID_PROMPT", id="prompt-blank"),
    pytest.param(json.dumps({"prompt": "a" * (MAX_PROMPT_CHARS + 1)}), "INVALID_PROMPT", id="prompt-too-long"),
]


@pytest.mark.parametrize(("body", "expected_code"), BAD_BODIES)
def test_bad_request_returns_400_problem(start_run, body, expected_code):
    app, table, fake_lambda = start_run
    event = make_event(body)

    response = app.handler(event, None)

    assert response["statusCode"] == 400
    assert response["headers"]["Content-Type"] == "application/problem+json"
    problem = json.loads(response["body"])
    assert problem["type"] == "about:blank"
    assert problem["title"] == "Bad Request"
    assert problem["status"] == 400
    assert problem["code"] == expected_code
    assert problem["detail"] != ""

    assert all_items(table) == []
    assert fake_lambda.invoke_calls == []


# ---------- 安全：用户只能是 claims 里的 sub / Security: the caller is only the sub in the claims ----------


def test_user_id_in_body_is_ignored(start_run):
    app, table, fake_lambda = start_run
    body = json.dumps({"prompt": "你好", "user_id": "someone-else", "sub": "someone-else"})
    event = make_event(body)

    response = app.handler(event, None)

    assert response["statusCode"] == 202
    item = all_items(table)[0]
    assert item["pk"] == f"USER#{CALLER_SUB}"
    payload = json.loads(fake_lambda.invoke_calls[0]["Payload"])
    assert payload["user_id"] == CALLER_SUB


# ---------- 启动 agent 失败 / The agent cannot be started ----------


def test_agent_start_failure_returns_500_and_marks_run_failed(start_run):
    app, table, fake_lambda = start_run
    fake_lambda.error_to_raise = RuntimeError("invoke failed")
    event = make_event(json.dumps({"prompt": "你好"}))

    # 自己返回 500 Problem Details，不把异常抛出去。
    # Answers a 500 Problem Details itself instead of raising.
    response = app.handler(event, None)

    assert response["statusCode"] == 500
    assert response["headers"]["Content-Type"] == "application/problem+json"
    problem = json.loads(response["body"])
    assert problem["type"] == "about:blank"
    assert problem["title"] == "Internal Server Error"
    assert problem["status"] == 500
    assert problem["code"] == "AGENT_START_FAILED"

    items = all_items(table)
    assert len(items) == 1
    item = items[0]
    assert item["status"] == "failed"
    assert item["error"] == "Could not start the agent."
    assert item["prompt"] == "你好"


# ---------- 写 run 记录失败 / The run record cannot be written ----------


def test_run_create_failure_returns_500_and_does_not_start_agent(start_run):
    app, table, fake_lambda = start_run
    # 删掉表，put_item 就会真的报错。
    # With the table gone, put_item fails for real.
    table.delete()
    event = make_event(json.dumps({"prompt": "你好"}))

    response = app.handler(event, None)

    assert response["statusCode"] == 500
    assert response["headers"]["Content-Type"] == "application/problem+json"
    problem = json.loads(response["body"])
    assert problem["type"] == "about:blank"
    assert problem["title"] == "Internal Server Error"
    assert problem["status"] == 500
    assert problem["code"] == "RUN_CREATE_FAILED"

    assert fake_lambda.invoke_calls == []


def test_mark_failed_error_still_returns_500_problem(start_run, monkeypatch):
    app, table, fake_lambda = start_run

    # 记录建好之后，调 agent 时表没了：标 failed 也会失败。
    # The table vanishes while the agent is being started, so marking the run failed fails too.
    def delete_table_and_fail(**kwargs):
        table.delete()
        raise RuntimeError("invoke failed")

    monkeypatch.setattr(fake_lambda, "invoke", delete_table_and_fail)
    event = make_event(json.dumps({"prompt": "你好"}))

    response = app.handler(event, None)

    assert response["statusCode"] == 500
    problem = json.loads(response["body"])
    assert problem["code"] == "AGENT_START_FAILED"
