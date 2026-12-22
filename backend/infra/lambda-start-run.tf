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

# ---------- 接口：POST /v1/runs / Endpoint: POST /v1/runs ----------
#
# 加接口时，要把所在文件的 filesha1 和下面三个资源的 id 加进 api-gateway-rest.tf 的 deployment triggers。
# Add this file's filesha1 and the ids of the three resources below to the deployment triggers in
# api-gateway-rest.tf.

resource "aws_api_gateway_resource" "runs" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "runs"
}

# 要登录：API Gateway 先用 Cognito 授权器检查 ID token，不通过直接 401，不调用 Lambda。
# Sign-in required: the Cognito authorizer checks the ID token first; on failure it answers 401 without the Lambda.
resource "aws_api_gateway_method" "runs_post" {
  rest_api_id   = aws_api_gateway_rest_api.api.id
  resource_id   = aws_api_gateway_resource.runs.id
  http_method   = "POST"
  authorization = "COGNITO_USER_POOLS"
  authorizer_id = aws_api_gateway_authorizer.cognito.id
}

# Lambda proxy：整个请求原样交给启动 Lambda，它返回的 statusCode / headers / body 原样回给客户端。
# 调 Lambda 本身永远是 POST，和接口的方法无关。
# Lambda proxy: the whole request goes to the start Lambda as is, and its statusCode / headers / body go back
# as is. Invoking a Lambda is always POST, whatever the endpoint's method.
resource "aws_api_gateway_integration" "runs_post" {
  rest_api_id             = aws_api_gateway_rest_api.api.id
  resource_id             = aws_api_gateway_resource.runs.id
  http_method             = aws_api_gateway_method.runs_post.http_method
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = aws_lambda_function.start_run.invoke_arn
}

# 只允许这个 API 的 POST /v1/runs 调用启动 Lambda（任何 stage）。
# Only this API's POST /v1/runs may invoke the start Lambda (any stage).
resource "aws_lambda_permission" "api_start_run" {
  statement_id  = "AllowApiGatewayPostRuns"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.start_run.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.api.execution_arn}/*/POST/v1/runs"
}
