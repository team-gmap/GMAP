"""启动 Lambda：POST /v1/runs —— MOCK，以后由 Yijiang 写成真的（额度检查等）。
Start Lambda: POST /v1/runs -- MOCK, to be finished by Yijiang (quota checks and so on).

普通 Lambda（不是 Durable）。负责“开一个 run”，然后马上回复；不调 LLM，也不等 agent 跑完。
职责和理由见 local_docs/start-run-lambda-handoff-zh.md。
A plain (non-durable) Lambda. It opens a run and answers at once; it never calls an LLM or waits for the agent.

1. 确认是谁：只从 Cognito 授权器的 claims["sub"] 取，绝不从 body、路径、查询参数里取（设计文档 6.2）。
   Who is calling: only claims["sub"] from the Cognito authorizer, never the body, path or query.
2. 检查请求：body 是 JSON 对象，prompt 是非空字符串且不超长。不对就 400。
   Validate the body: a JSON object whose prompt is a non-blank string within the length limit, else 400.
3. TODO 检查额度（设计文档 6.6），超了就 429。
   TODO quota checks (design doc 6.6) -> 429.
4. 在 USER#<sub> / RUN#<run_id> 下建 run 记录，status = running。
   Write the run record under USER#<sub> / RUN#<run_id> with status running.
5. 异步调用 agent 的 live 别名，只传 {"user_id", "run_id"}。
   Invoke the agent's live alias asynchronously with exactly {"user_id", "run_id"}.
6. 返回 202 和 run_id。
   Answer 202 with the run_id.

错误响应用 RFC 9457 Problem Details，加扩展字段 code（给程序判断，全大写加下划线，和 API Gateway 自己的错误一致）：
Errors are RFC 9457 Problem Details plus an extension field code (for programs; UPPER_SNAKE like API Gateway's own):
  400 BAD_REQUEST_BODY     没有 body、不是 JSON、不是 JSON 对象 / missing, not JSON, or not a JSON object
  400 INVALID_PROMPT       prompt 不是字符串、是空白、超长 / not a string, blank, or too long
  500 RUN_CREATE_FAILED    写 run 记录失败 / the run record could not be written
  500 AGENT_START_FAILED   调用 agent 失败 / the agent could not be started
  429 QUOTA_EXCEEDED       （以后 / later）
"""

import json
import logging
import os
import uuid
from datetime import datetime, timezone

import boto3

# 模块级只放和用户无关的东西（设计文档 6.5）：下一次调用可能是另一个用户。
# Module level holds nothing about a user (design doc 6.5): the next invocation may be another user.
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["TABLE_NAME"])
lambda_client = boto3.client("lambda")
logger = logging.getLogger(__name__)

# agent 的 live 别名 ARN：Durable 函数必须带版本号或别名才能调。
# The agent's live alias ARN: a durable function must be invoked with a version or alias.
AGENT_FUNCTION = os.environ["AGENT_FUNCTION"]
MAX_PROMPT_CHARS = int(os.environ["MAX_PROMPT_CHARS"])


def handler(event, context):
    # 1. 确认是谁 / Who is calling
    claims = event["requestContext"]["authorizer"]["claims"]
    user_id = claims["sub"]

    # 2. 检查请求 / Validate the request
    body_text = event.get("body")
    if body_text is None:
        return problem_response(400, "Bad Request", "BAD_REQUEST_BODY", "The request body is required.")

    try:
        body = json.loads(body_text)
    except json.JSONDecodeError:
        return problem_response(400, "Bad Request", "BAD_REQUEST_BODY", "The request body must be JSON.")

    if not isinstance(body, dict):
        detail = "The request body must be a JSON object."
        return problem_response(400, "Bad Request", "BAD_REQUEST_BODY", detail)

    prompt = body.get("prompt")
    if not isinstance(prompt, str):
        return problem_response(400, "Bad Request", "INVALID_PROMPT", "prompt must be a string.")

    if prompt.strip() == "":
        return problem_response(400, "Bad Request", "INVALID_PROMPT", "prompt must not be empty.")

    if len(prompt) > MAX_PROMPT_CHARS:
        detail = f"prompt must be at most {MAX_PROMPT_CHARS} characters."
        return problem_response(400, "Bad Request", "INVALID_PROMPT", detail)

    # 3. TODO(Yijiang)：检查额度（每天几次、同时几个），超了返回 429。
    # 3. TODO(Yijiang): quota checks (runs per day, concurrent runs) -> 429.

    # 4. 建 run 记录 / Write the run record
    run_id = f"r-{uuid.uuid4()}"
    try:
        create_run(user_id, run_id, prompt)
    except Exception:
        # 没有记录就不启动 agent。完整错误写进日志，自己返回 500，保持统一的错误格式。
        # Without a record the agent is not started. Log the full error and answer 500 in the shared error format.
        logger.exception("Could not create run %s", run_id)
        detail = "The run could not be created."
        return problem_response(500, "Internal Server Error", "RUN_CREATE_FAILED", detail)

    # 5. 异步启动 agent / Start the agent asynchronously
    try:
        start_agent(user_id, run_id)
    except Exception:
        # 记录已经建了，但没人会去跑它：标成 failed，客户端就不会一直等。
        # 完整错误写进日志；自己返回 500，不把异常抛给 API Gateway（那样会变成它自己的 {"message": ...} 格式）。
        # The record exists but nothing will run it: mark it failed so the client does not wait forever.
        # Log the full error and answer 500 ourselves rather than raising, which would turn into API Gateway's
        # own {"message": ...} format.
        logger.exception("Could not start the agent for run %s", run_id)
        mark_run_failed(user_id, run_id, "Could not start the agent.")
        detail = "The run was created but the agent could not be started."
        return problem_response(500, "Internal Server Error", "AGENT_START_FAILED", detail)

    # 6. 马上回复 / Answer at once
    return json_response(202, {"run_id": run_id, "status": "running"})


def run_key(user_id, run_id):
    return {"pk": f"USER#{user_id}", "sk": f"RUN#{run_id}"}


def create_run(user_id, run_id, prompt):
    now = datetime.now(timezone.utc).isoformat()
    key = run_key(user_id, run_id)
    item = {
        **key,
        "run_id": run_id,
        "trigger": "user",
        "status": "running",
        "prompt": prompt,
        "created_at": now,
        "updated_at": now,
    }

    # run_id 万一撞了也不覆盖旧记录。
    # Never overwrite an existing run if a run_id ever collides.
    table.put_item(Item=item, ConditionExpression="attribute_not_exists(sk)")


def start_agent(user_id, run_id):
    # 只传这两个字段：是和 agent 的约定，prompt 等内容 agent 自己从 run 记录里读。
    # Exactly these two fields, as agreed with the agent; it reads the prompt from the run record.
    payload = {"user_id": user_id, "run_id": run_id}

    # Event = 异步：Lambda 先收下、马上返回。同步调用会让 Durable 执行最长只有 30 分钟。
    # Event = asynchronous: Lambda queues it and returns at once. A sync call would cap the run at 30 minutes.
    lambda_client.invoke(
        FunctionName=AGENT_FUNCTION,
        InvocationType="Event",
        Payload=json.dumps(payload).encode("utf-8"),
    )


def mark_run_failed(user_id, run_id, error):
    now = datetime.now(timezone.utc).isoformat()
    try:
        table.update_item(
            Key=run_key(user_id, run_id),
            UpdateExpression="SET #status = :status, #error = :error, updated_at = :now",
            ExpressionAttributeNames={"#status": "status", "#error": "error"},
            ExpressionAttributeValues={":status": "failed", ":error": error, ":now": now},
        )
    except Exception:
        # 标不上也不抛：客户端仍要收到统一格式的 500。记录会停在 running，靠这条日志发现。
        # Do not raise: the client must still get the 500 in the shared format. The record stays "running";
        # this log line is how to find it.
        logger.exception("Could not mark run %s as failed", run_id)


def json_response(status, payload):
    body = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/json"}
    return {"statusCode": status, "headers": headers, "body": body}


def problem_response(status, title, code, detail):
    """生成 RFC 9457 Problem Details 错误响应，加扩展字段 code（和 API Gateway 的错误响应同一格式）。
    Builds an RFC 9457 Problem Details error response with the extension field code (same shape as API
    Gateway's own error responses).
    """
    payload = {"type": "about:blank", "title": title, "status": status, "detail": detail, "code": code}
    body = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/problem+json"}
    return {"statusCode": status, "headers": headers, "body": body}
