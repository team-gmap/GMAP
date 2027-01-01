# 主 agent（Lambda Durable Functions，代码在 src/gmap/entrypoints/agent/agent_run.py）。设计文档第 3 节。
# 一次 run = 一次 durable 执行 = 回答一条用户消息：必要时先压缩历史 → 调模型 → 存回复 → 交还对话 → 再学习用户的习惯。
# 只由启动 Lambda 异步调用，走 live 别名。
# Durable 只能在建函数时打开：改 durable_config 会删掉函数重建（连同版本和别名）。
# Main agent on Lambda Durable Functions (code in src/gmap/entrypoints/agent/agent_run.py). Design doc section 3.
# One run = one durable execution = one answer to one user message: compact the history if needed -> call the
# model -> save the reply -> hand the chat back -> then learn the user's habits.
# Invoked only by the start Lambda, asynchronously, through the live alias.
# Durable execution can only be turned on when a function is created: changing durable_config replaces the
# function (with its versions and alias).

locals {
  agent_run_function_name = "${local.name}-agent-run"
}

# ---------- 日志 / Logs ----------

# 自己建日志组，才能设保留天数（Lambda 自动建的永不过期）。
# Created here so it has a retention period (the one Lambda creates by itself never expires).
resource "aws_cloudwatch_log_group" "agent_run" {
  name              = "/aws/lambda/${local.agent_run_function_name}"
  retention_in_days = var.log_retention_days
}

# ---------- 角色：只给 agent 自己要的权限 / Role: only what the agent needs ----------

resource "aws_iam_role" "agent_run" {
  name               = local.agent_run_function_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Durable 的存档权限（lambda:CheckpointDurableExecution、lambda:GetDurableExecutionState）加上写日志。
# Durable checkpoint permissions (lambda:CheckpointDurableExecution, lambda:GetDurableExecutionState) plus logs.
resource "aws_iam_role_policy_attachment" "agent_run_durable" {
  role       = aws_iam_role.agent_run.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicDurableExecutionRolePolicy"
}

# 这张表：读对话、写回复和摘要、更新 run；学习用户习惯时写和删笔记。KMS 只能解密，且只在调用模型的 step 里用。
# The table: read the chat, write replies and summaries, update the run; write and delete notes about the user.
# KMS decrypt only, used only inside the step that calls the model.
data "aws_iam_policy_document" "agent_run" {
  statement {
    sid = "ChatsRunsAndNotes"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
      "dynamodb:Query",
    ]
    resources = [aws_dynamodb_table.main.arn]
  }

  # agent 生成的文件：写新的，读旧的。只限 users/ 下面。
  # The files the agent makes: write new ones, read earlier ones. Under users/ only.
  statement {
    sid       = "FilesOfUsers"
    actions   = ["s3:PutObject", "s3:GetObject"]
    resources = ["${aws_s3_bucket.files.arn}/users/*"]
  }

  statement {
    sid       = "DecryptModelKeys"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.secrets.arn]
  }
}

resource "aws_iam_role_policy" "agent_run" {
  name   = "chats-runs-notes-and-keys"
  role   = aws_iam_role.agent_run.id
  policy = data.aws_iam_policy_document.agent_run.json
}

# 执行失败时，Lambda 用 agent 自己的角色把消息放进死信队列。
# When an execution fails, Lambda uses the agent's own role to put the message on the dead-letter queue.
data "aws_iam_policy_document" "agent_run_dlq" {
  statement {
    sid       = "SendFailedRuns"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.agent_run_dlq.arn]
  }
}

resource "aws_iam_role_policy" "agent_run_dlq" {
  name   = "send-failed-runs"
  role   = aws_iam_role.agent_run.id
  policy = data.aws_iam_policy_document.agent_run_dlq.json
}

# ---------- 函数 / Function ----------

resource "aws_lambda_function" "agent_run" {
  function_name    = local.agent_run_function_name
  role             = aws_iam_role.agent_run.arn
  description      = "Answers one chat message, then learns from it. Durable: checkpoints each step."
  runtime          = "python3.14" # Durable 只支持 python3.13 / 3.14 / durable needs python3.13 or 3.14
  handler          = "gmap.entrypoints.agent.agent_run.handler"
  filename         = local.lambda_package # 见 lambda-api.tf / see lambda-api.tf
  source_code_hash = filebase64sha256(local.lambda_package)
  memory_size      = 512
  # 每次实际运行最长 30 分钟（AWS 的上限），让整个 run 在一次运行里做完：代码里 run 到 15 分钟就开始收尾
  # （ContextPolicy.max_run_seconds）。超过了会从存档继续，但没做完的那次模型调用不会重做（不重复付费），这个 run 记为失败。
  # One invocation may take 30 minutes (the AWS maximum), so that a whole run fits in one: the code starts to
  # wrap a run up after 15 (ContextPolicy.max_run_seconds). Past the limit it carries on from the last
  # checkpoint, but the model call that was cut off is not made again (never pay twice): the run fails.
  timeout = 1800

  # 每次改代码都发布一个新的编号版本；live 别名跟着指向它。暂停中的执行留在它开始时的版本上。
  # Every code change publishes a new numbered version and live follows it. Paused executions stay on the
  # version they started on.
  publish = true

  durable_config {
    execution_timeout = 3600 # 整次执行最长 1 小时（秒），硬上限之一（设计文档 3.7）/ whole run cap, seconds
    retention_period  = 7    # 执行记录保留天数 / days of execution history
  }

  # Durable 执行失败后 Lambda 不会重试，只会把调用参数放到这里（sqs-failed-runs.tf）。
  # Lambda does not retry a failed durable execution; it only puts the event here (sqs-failed-runs.tf).
  dead_letter_config {
    target_arn = aws_sqs_queue.agent_run_dlq.arn
  }

  environment {
    variables = {
      TABLE_NAME         = aws_dynamodb_table.main.name
      FILES_BUCKET       = aws_s3_bucket.files.id
      KMS_KEY_ID         = aws_kms_key.secrets.key_id
      DEEPSEEK_MODEL     = var.deepseek_model
      COMPACT_AT_TOKENS  = tostring(var.compact_at_tokens)
      KEEP_RECENT_TOKENS = tostring(var.keep_recent_tokens)
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.agent_run,
    aws_iam_role_policy_attachment.agent_run_durable,
    aws_iam_role_policy.agent_run_dlq, # 配死信队列时 AWS 会检查这个权限 / AWS checks this permission when the queue is set
  ]
}

# 启动 Lambda 只调这个别名，不调 $LATEST：别名在调用那一刻解析成编号版本，执行之后一直固定在那个版本上。
# The start Lambda only invokes this alias, never $LATEST: the alias resolves to a numbered version when the
# call starts, and the execution stays on that version.
resource "aws_lambda_alias" "agent_run_live" {
  name             = "live"
  function_name    = aws_lambda_function.agent_run.function_name
  function_version = aws_lambda_function.agent_run.version
}
