# 启动 Lambda（普通 Lambda，代码在 functions/start_run/）：POST /v1/runs。设计文档 3.8 节。
# 确认是谁、检查请求、建 run 记录、异步调用 agent 的 live 别名，然后马上返回 202。现在是 mock，以后归 Yijiang。
# API Gateway 直接调它，所以不开 Durable、也不发布版本；允许 API Gateway 调用的权限和路由一起写（第 6 步）。
# Start Lambda (plain Lambda, code in functions/start_run/): POST /v1/runs. Design doc 3.8.
# Checks who is calling and the request, writes the run record, invokes the agent's live alias asynchronously
# and answers 202 at once. A mock for now; Yijiang owns it. API Gateway invokes it directly, so it is neither
# durable nor versioned; the permission for API Gateway sits with the route (step 6).

locals {
  start_run_function_name = "${local.name}-start-run"
}

# ---------- 打包 / Package ----------

# 只打包 functions/start_run/ 里的文件，不装依赖：只用运行时自带的 boto3。
# Zips functions/start_run/ as is, no dependencies installed: it only uses the boto3 that comes with the runtime.
data "archive_file" "start_run" {
  type        = "zip"
  source_dir  = "${path.module}/../functions/start_run"
  output_path = "${path.module}/build/start_run.zip"
  excludes    = ["__pycache__"]
}

# ---------- 日志 / Logs ----------

# 自己建日志组，才能设保留天数（Lambda 自动建的永不过期）。
# Created here so it has a retention period (the one Lambda creates by itself never expires).
resource "aws_cloudwatch_log_group" "start_run" {
  name              = "/aws/lambda/${local.start_run_function_name}"
  retention_in_days = var.log_retention_days
}

# ---------- 角色：只给启动 Lambda 自己要的权限 / Role: only what the start Lambda needs ----------

resource "aws_iam_role" "start_run" {
  name               = local.start_run_function_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# 只能写日志。
# Logs only.
resource "aws_iam_role_policy_attachment" "start_run_logs" {
  role       = aws_iam_role.start_run.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "start_run" {
  # 建 run 记录，调用 agent 失败时标成 failed。不能读、不能删。
  # Create the run record, and mark it failed if the agent cannot be started. No reads, no deletes.
  statement {
    sid       = "RunRecords"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.main.arn]
  }

  # 只能调 agent 的 live 别名：不能调 $LATEST，也不能调别的函数。
  # Only the agent's live alias: not $LATEST, and no other function.
  statement {
    sid       = "StartAgent"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_alias.agent_live.arn]
  }
}

resource "aws_iam_role_policy" "start_run" {
  name   = "run-records-and-start-agent"
  role   = aws_iam_role.start_run.id
  policy = data.aws_iam_policy_document.start_run.json
}

# ---------- 函数 / Function ----------

resource "aws_lambda_function" "start_run" {
  function_name    = local.start_run_function_name
  role             = aws_iam_role.start_run.arn
  runtime          = "python3.14"
  handler          = "app.handler"
  filename         = data.archive_file.start_run.output_path
  source_code_hash = data.archive_file.start_run.output_base64sha256
  memory_size      = 256
  timeout          = 10 # 只写一条记录、发一次异步调用 / one write and one async call

  environment {
    variables = {
      TABLE_NAME       = aws_dynamodb_table.main.name
      AGENT_FUNCTION   = aws_lambda_alias.agent_live.arn # 带别名的 ARN / qualified with the alias
      MAX_PROMPT_CHARS = "20000"
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.start_run,
    aws_iam_role_policy_attachment.start_run_logs,
  ]
}
