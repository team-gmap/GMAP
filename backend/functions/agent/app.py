"""主 agent 循环（Lambda Durable Functions）—— MOCK，以后由 David 写成真的。
Main agent loop on Lambda Durable Functions -- MOCK, to be replaced by David.

只由启动 Lambda 异步调用，走 `live` 别名，输入只有 {"user_id": <Cognito sub>, "run_id": <run_id>}。
两个值都来自服务端代码（sub 取自验证过的 Cognito claims），可以信任；prompt 等内容从 run 记录里读。
以后模型给的 ID 不可信，要在 USER#<user_id> 下查（设计文档 6.4）。约定见 local_docs 的 start-run handoff。

Invoked only by the start Lambda, asynchronously, through the `live` alias, with exactly
{"user_id": <Cognito sub>, "run_id": <run_id>}. Both come from server code, so they are trusted; the prompt
and the rest come from the run record. IDs from the model later are not trusted (design doc 6.4).

mock 只做三件事：读 run 记录 → 假的“LLM” → 把结果写回 run 记录。真正的循环（设计文档 3.4）
把 mock_llm 换成调 LLM 和工具，每一次都放进 context.step。
The mock does three things: load the run -> fake "LLM" -> write the result back. The real loop
(design doc 3.4) replaces mock_llm with LLM and tool calls, each inside context.step.

重放规则（设计文档 3.3）/ Replay rules (design doc 3.3):
- 有副作用或结果不确定的操作（LLM、工具、DynamoDB、当前时间、uuid、随机数）都放进 step。
  Anything with side effects or a non-deterministic result goes inside a step.
- step 外面的代码必须是确定的：同样的输入和 step 结果，要走同样的分支。
  Code outside steps must be deterministic.
- 用 step 的返回值传数据，不在 step 里改外面的变量（重放时 step 里的代码不会跑）。
  Pass data by step return values, never by mutating outer variables.
- step 的返回值会存档：不能含 key 或 token；结果太大就存 S3，只返回引用。
  Step return values are checkpointed: no keys or tokens; store big results in S3 and return a reference.
- step 的名字固定，改 step 的顺序或名字会让暂停中的执行恢复失败。
  Keep step names fixed; reordering or renaming steps breaks paused executions.

Durable SDK 用 Lambda 运行时自带的（python3.14 自带）。正式上线前按官方建议，把固定版本的
aws-durable-execution-sdk-python 打进包里：大版本更新可能让暂停中的执行出错。
The durable SDK comes with the python3.14 runtime. Before launch, bundle a pinned version as AWS recommends.
"""

import os
from datetime import datetime, timezone

import boto3
from aws_durable_execution_sdk_python import (
    DurableContext,
    durable_execution,
    durable_step,
)

# 模块级只放和用户无关的东西（设计文档 6.5）：下一次调用可能是另一个用户。
# Module level holds nothing about a user (design doc 6.5): the next invocation may be another user.
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["TABLE_NAME"])


def run_key(user_id, run_id):
    return {"pk": f"USER#{user_id}", "sk": f"RUN#{run_id}"}


@durable_step
def load_run(step_context, user_id, run_id):
    response = table.get_item(Key=run_key(user_id, run_id))
    item = response.get("Item")
    if item is None:
        raise ValueError(f"run {run_id} not found")

    # 只返回循环要用的：返回值会存档。
    # Return only what the loop needs: this is checkpointed.
    return {"prompt": item["prompt"]}


@durable_step
def mock_llm(step_context, prompt):
    # TODO(David)：换成真的 LLM 调用。用户的 BYOK key 在这里解密、用完即弃，不放进返回值。
    # TODO(David): the real LLM call. Decrypt the user's BYOK key here and never return it.
    short_prompt = prompt[:200]
    text = f"[mock agent] 收到 / got: {short_prompt}"
    return {"text": text}


@durable_step
def finish_run(step_context, user_id, run_id, status, result):
    now = datetime.now(timezone.utc).isoformat()
    table.update_item(
        Key=run_key(user_id, run_id),
        UpdateExpression="SET #status = :status, #result = :result, updated_at = :now",
        ExpressionAttributeNames={"#status": "status", "#result": "result"},
        ExpressionAttributeValues={":status": status, ":result": result, ":now": now},
    )
    return status


@durable_execution
def handler(event, context: DurableContext):
    user_id = event["user_id"]
    run_id = event["run_id"]

    run = context.step(load_run(user_id, run_id), name="load_run")
    reply = context.step(mock_llm(run["prompt"]), name="llm-0")
    context.step(finish_run(user_id, run_id, "done", reply["text"]), name="finish_run")

    return {"run_id": run_id, "status": "done"}
