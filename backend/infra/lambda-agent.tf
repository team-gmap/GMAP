# 主 agent 循环（Lambda Durable Functions，代码在 functions/agent/）。设计文档第 3 节。
# 只由启动 Lambda 异步调用，走 live 别名。现在是 mock，以后归 David。
# Durable 只能在建函数时打开：改 durable_config 会删掉函数重建（连同版本和别名）。
# Main agent loop on Lambda Durable Functions (code in functions/agent/). Design doc section 3.
# Invoked only by the start Lambda, asynchronously, through the live alias. A mock for now; David owns it.
# Durable execution can only be turned on when a function is created: changing durable_config replaces the
# function (with its versions and alias).

locals {
  agent_function_name = "${local.name}-agent"
}

# ---------- 打包 / Package ----------

# 只打包 functions/agent/ 里的文件，不装依赖：mock 只用运行时自带的 boto3 和 Durable SDK。
# Zips functions/agent/ as is, no dependencies installed: the mock only uses boto3 and the durable SDK that
# come with the runtime.
data "archive_file" "agent" {
  type        = "zip"
  source_dir  = "${path.module}/../functions/agent"
  output_path = "${path.module}/build/agent.zip"
  excludes    = ["__pycache__"]
}

# ---------- 日志 / Logs ----------

# 自己建日志组，才能设保留天数（Lambda 自动建的永不过期）。
# Created here so it has a retention period (the one Lambda creates by itself never expires).
resource "aws_cloudwatch_log_group" "agent" {
  name              = "/aws/lambda/${local.agent_function_name}"
  retention_in_days = var.log_retention_days
}

# ---------- 角色：只给 agent 自己要的权限 / Role: only what the agent needs ----------

resource "aws_iam_role" "agent" {
  name               = local.agent_function_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Durable 的存档权限（lambda:CheckpointDurableExecution、lambda:GetDurableExecutionState）加上写日志。
# Durable checkpoint permissions (lambda:CheckpointDurableExecution, lambda:GetDurableExecutionState) plus logs.
resource "aws_iam_role_policy_attachment" "agent_durable" {
  role       = aws_iam_role.agent.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicDurableExecutionRolePolicy"
}

# 只能读、改这张表里的 item（读 run 记录、写结果），不能建、不能删。
# Only read and update items in this table (load the run, write the result); no put, no delete.
data "aws_iam_policy_document" "agent" {
  statement {
    sid       = "RunRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.main.arn]
  }
}

resource "aws_iam_role_policy" "agent" {
  name   = "run-records"
  role   = aws_iam_role.agent.id
  policy = data.aws_iam_policy_document.agent.json
}

# ---------- 函数 / Function ----------

resource "aws_lambda_function" "agent" {
  function_name    = local.agent_function_name
  role             = aws_iam_role.agent.arn
  runtime          = "python3.14" # Durable 只支持 python3.13 / 3.14 / durable needs python3.13 or 3.14
  handler          = "app.handler"
  filename         = data.archive_file.agent.output_path
  source_code_hash = data.archive_file.agent.output_base64sha256
  memory_size      = 256
  timeout          = 300 # 每次实际运行（两次暂停之间）最长 5 分钟 / each run between pauses, max 900

  # 每次改代码都发布一个新的编号版本；live 别名跟着指向它。暂停中的执行留在它开始时的版本上。
  # Every code change publishes a new numbered version and live follows it. Paused executions stay on the
  # version they started on.
  publish = true

  durable_config {
    execution_timeout = 3600 # 整次执行最长 1 小时（秒），硬上限之一（设计文档 3.7）/ whole run cap, seconds
    retention_period  = 7    # 执行记录保留天数 / days of execution history
  }

  environment {
    variables = {
      TABLE_NAME = aws_dynamodb_table.main.name
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.agent,
    aws_iam_role_policy_attachment.agent_durable,
  ]
}

# 启动 Lambda 只调这个别名，不调 $LATEST：别名在调用那一刻解析成编号版本，执行之后一直固定在那个版本上。
# The start Lambda only invokes this alias, never $LATEST: the alias resolves to a numbered version when the
# call starts, and the execution stays on that version.
resource "aws_lambda_alias" "agent_live" {
  name             = "live"
  function_name    = aws_lambda_function.agent.function_name
  function_version = aws_lambda_function.agent.version
}
