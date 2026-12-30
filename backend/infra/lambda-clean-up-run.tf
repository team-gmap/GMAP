# 收尾函数（代码在 src/gmap/entrypoints/queue/clean_up_run.py）：读 agent 的死信队列，关掉 agent 没能自己关的 run。
# The clean-up function (code in src/gmap/entrypoints/queue/clean_up_run.py): reads the agent's dead-letter queue
# and closes the runs the agent could not close itself.

locals {
  clean_up_run_function_name = "${local.name}-clean-up-run"
  clean_up_run_timeout       = 60 # 秒，队列的 visibility timeout 按它算 / seconds; the queue's visibility timeout follows it
}

resource "aws_cloudwatch_log_group" "clean_up_run" {
  name              = "/aws/lambda/${local.clean_up_run_function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "clean_up_run" {
  name               = local.clean_up_run_function_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "clean_up_run_logs" {
  role       = aws_iam_role.clean_up_run.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "clean_up_run" {
  statement {
    sid       = "ChatsAndRuns"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.main.arn]
  }

  statement {
    sid       = "ReadFailedRuns"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.agent_run_dlq.arn]
  }
}

resource "aws_iam_role_policy" "clean_up_run" {
  name   = "chats-runs-and-failed-runs"
  role   = aws_iam_role.clean_up_run.id
  policy = data.aws_iam_policy_document.clean_up_run.json
}

resource "aws_lambda_function" "clean_up_run" {
  function_name    = local.clean_up_run_function_name
  description      = "Closes runs the agent could not close itself, from the agent's dead-letter queue"
  role             = aws_iam_role.clean_up_run.arn
  runtime          = "python3.14"
  handler          = "gmap.entrypoints.queue.clean_up_run.handler"
  filename         = local.lambda_package # 见 lambda-api.tf / see lambda-api.tf
  source_code_hash = filebase64sha256(local.lambda_package)
  memory_size      = 256
  timeout          = local.clean_up_run_timeout

  environment {
    variables = {
      TABLE_NAME = aws_dynamodb_table.main.name
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.clean_up_run,
    aws_iam_role_policy_attachment.clean_up_run_logs,
  ]
}

resource "aws_lambda_event_source_mapping" "clean_up_run" {
  event_source_arn = aws_sqs_queue.agent_run_dlq.arn
  function_name    = aws_lambda_function.clean_up_run.arn
  batch_size       = 1 # 一次一条：一条出错不会连累别的 / one at a time: a failure returns only its own message

  # 建映射时 AWS 会检查角色能不能读队列。/ AWS checks that the role can read the queue when this is created.
  depends_on = [aws_iam_role_policy.clean_up_run]
}
