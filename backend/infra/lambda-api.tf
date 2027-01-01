# 普通 Lambda（不是 Durable）：API Gateway 背后的所有接口。代码都在 backend/src/gmap/entrypoints/api/，打成同一个 zip
#（scripts/build_lambda.sh），每个函数只是入口不同、角色不同。设计文档 3.8 节。
# 每个函数有自己的角色，只给它用得到的权限；agent 在 lambda-agent-run.tf。
# The ordinary (non-durable) Lambdas behind API Gateway. Their code is in backend/src/gmap/entrypoints/api/, zipped once
# (scripts/build_lambda.sh); the functions differ only in entry point and role. Each has its own role with only
# what it uses. The agent is in lambda-agent-run.tf.
#
# 用户身份只从 token 的 claims["sub"] 取；数据只在 USER#<sub>... 下查；查不到就 404。
# The caller comes only from claims["sub"]; data is looked up only under USER#<sub>...; not found is 404.

locals {
  # 先 build：bash scripts/build_lambda.sh，zip 在 infra/build/（已被 git 忽略）。
  # Build first: bash scripts/build_lambda.sh. The zip lands in infra/build/ (git-ignored).
  lambda_package = "${path.module}/build/lambda.zip"

  api_functions = {
    "start-run" = {
      description = "POST /v1/runs: save the prompt, start the agent, or take the chat over from a running one"
      handler     = "gmap.entrypoints.api.start_run.handler"
      policy_name = "chats-runs-and-start-agent"
      actions     = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
      extra = [
        # 只能调 agent 的 live 别名，不能调 $LATEST，也不能调别的函数。
        # Only the agent's live alias: not $LATEST, no other function.
        { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_alias.agent_run_live.arn },
      ]
    }
    "cancel-run" = {
      description = "POST /v1/runs/{run_id}/cancel: stop an answer, send nothing new"
      handler     = "gmap.entrypoints.api.cancel_run.handler"
      policy_name = "chats-and-runs"
      actions     = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
      extra       = []
    }
    "chats" = {
      description = "Read chats, messages and run status"
      handler     = "gmap.entrypoints.api.chats.handler"
      policy_name = "read-chats-and-runs"
      actions     = ["dynamodb:GetItem", "dynamodb:Query"]
      extra       = []
    }
    "files" = {
      description = "List the files the agent made and hand out download links"
      handler     = "gmap.entrypoints.api.files.handler"
      policy_name = "read-files"
      actions     = ["dynamodb:GetItem", "dynamodb:Query"]
      # 下载链接用的就是这个角色的权限。/ The download link works with this role's permission.
      extra = [{ Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.files.arn}/users/*" }]
    }
    "memory" = {
      description = "See and delete what the agent remembers about the user"
      handler     = "gmap.entrypoints.api.memory.handler"
      policy_name = "read-and-delete-notes"
      actions     = ["dynamodb:Query", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"]
      extra       = []
    }
    "model-key" = {
      description = "PUT /v1/settings/model-key: save the user's model key, encrypted"
      handler     = "gmap.entrypoints.api.model_key.handler"
      policy_name = "save-model-key"
      actions     = ["dynamodb:PutItem"]
      extra       = [{ Effect = "Allow", Action = "kms:Encrypt", Resource = aws_kms_key.secrets.arn }]
    }
  }

  # 每个接口：哪个函数、什么方法、哪个路径资源、以及调用权限里的路径写法（路径参数用 *）。
  # Every endpoint: which function, which method, which path resource, and the path as the invoke permission
  # writes it (path parameters are *).
  routes = {
    start_run     = { function = "start-run", method = "POST", path = "runs", arn_path = "v1/runs" }
    cancel_run    = { function = "cancel-run", method = "POST", path = "run_cancel", arn_path = "v1/runs/*/cancel" }
    run_status    = { function = "chats", method = "GET", path = "run", arn_path = "v1/runs/*" }
    list_chats    = { function = "chats", method = "GET", path = "chats", arn_path = "v1/chats" }
    read_messages = { function = "chats", method = "GET", path = "chat_messages", arn_path = "v1/chats/*/messages" }
    list_files    = { function = "files", method = "GET", path = "files", arn_path = "v1/files" }
    download_file = { function = "files", method = "GET", path = "file_download", arn_path = "v1/files/*/download" }
    list_memory   = { function = "memory", method = "GET", path = "memory", arn_path = "v1/memory" }
    forget_all    = { function = "memory", method = "DELETE", path = "memory", arn_path = "v1/memory" }
    forget_one    = { function = "memory", method = "DELETE", path = "memory_item", arn_path = "v1/memory/*" }
    save_key      = { function = "model-key", method = "PUT", path = "model_key", arn_path = "v1/settings/model-key" }
  }

  # 路径资源的 id，路由按名字找。
  # Path resource ids, looked up by name from the routes.
  path_ids = {
    runs          = aws_api_gateway_resource.runs.id
    run           = aws_api_gateway_resource.run.id
    run_cancel    = aws_api_gateway_resource.run_cancel.id
    chats         = aws_api_gateway_resource.chats.id
    chat_messages = aws_api_gateway_resource.chat_messages.id
    files         = aws_api_gateway_resource.files.id
    file_download = aws_api_gateway_resource.file_download.id
    memory        = aws_api_gateway_resource.memory.id
    memory_item   = aws_api_gateway_resource.memory_item.id
    model_key     = aws_api_gateway_resource.model_key.id
  }
}

# ---------- 日志 / Logs ----------

# 自己建日志组，才能设保留天数（Lambda 自动建的永不过期）。
# Created here so they have a retention period (the ones Lambda creates by itself never expire).
resource "aws_cloudwatch_log_group" "api" {
  for_each = local.api_functions

  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = var.log_retention_days
}

# ---------- 角色 / Roles ----------

resource "aws_iam_role" "api" {
  for_each = local.api_functions

  name               = "${local.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# 只能写日志。
# Logs only.
resource "aws_iam_role_policy_attachment" "api_logs" {
  for_each = local.api_functions

  role       = aws_iam_role.api[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "api" {
  for_each = local.api_functions

  name = each.value.policy_name
  role = aws_iam_role.api[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{ Effect = "Allow", Action = each.value.actions, Resource = aws_dynamodb_table.main.arn }],
      each.value.extra,
    )
  })
}

# ---------- 函数 / Functions ----------

resource "aws_lambda_function" "api" {
  for_each = local.api_functions

  function_name    = "${local.name}-${each.key}"
  description      = each.value.description
  role             = aws_iam_role.api[each.key].arn
  runtime          = "python3.14"
  handler          = each.value.handler
  filename         = local.lambda_package
  source_code_hash = filebase64sha256(local.lambda_package)
  memory_size      = 1024 # CPU 按内存分，256 MB 时冷启动要 7 秒 / CPU follows memory; at 256 MB a cold start took 7 seconds
  timeout          = 15   # API Gateway 最多等 29 秒 / API Gateway gives up after 29 seconds

  environment {
    variables = {
      TABLE_NAME     = aws_dynamodb_table.main.name
      KMS_KEY_ID     = aws_kms_key.secrets.key_id
      AGENT_FUNCTION = aws_lambda_function.agent_run.function_name # 代码里再加 live 别名 / the code adds the live alias
      FILES_BUCKET   = aws_s3_bucket.files.id
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.api,
    aws_iam_role_policy_attachment.api_logs,
  ]
}

# ---------- 接口路径 / Endpoint paths ----------
#
# 加接口时，把所在文件的 filesha1 和这里的资源 id 加进 api-gateway-rest.tf 的 deployment triggers（用 for 表达式已经覆盖
# routes 里的全部方法和集成，只有新的路径资源要手动加）。
# Adding an endpoint: its path resource goes in path_ids above and in the deployment triggers in api-gateway-rest.tf
# (the for expressions there already cover every method and integration in routes).

# /v1/runs
resource "aws_api_gateway_resource" "runs" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "runs"
}

# /v1/runs/{run_id}
resource "aws_api_gateway_resource" "run" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.runs.id
  path_part   = "{run_id}"
}

# /v1/runs/{run_id}/cancel
resource "aws_api_gateway_resource" "run_cancel" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.run.id
  path_part   = "cancel"
}

# /v1/chats
resource "aws_api_gateway_resource" "chats" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "chats"
}

# /v1/chats/{chat_id}
resource "aws_api_gateway_resource" "chat" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.chats.id
  path_part   = "{chat_id}"
}

# /v1/chats/{chat_id}/messages
resource "aws_api_gateway_resource" "chat_messages" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.chat.id
  path_part   = "messages"
}

# /v1/files
resource "aws_api_gateway_resource" "files" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "files"
}

# /v1/files/{file_id}
resource "aws_api_gateway_resource" "file" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.files.id
  path_part   = "{file_id}"
}

# /v1/files/{file_id}/download
resource "aws_api_gateway_resource" "file_download" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.file.id
  path_part   = "download"
}

# /v1/memory
resource "aws_api_gateway_resource" "memory" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "memory"
}

# /v1/memory/{memory_id}
resource "aws_api_gateway_resource" "memory_item" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.memory.id
  path_part   = "{memory_id}"
}

# /v1/settings
resource "aws_api_gateway_resource" "settings" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.v1.id
  path_part   = "settings"
}

# /v1/settings/model-key
resource "aws_api_gateway_resource" "model_key" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_resource.settings.id
  path_part   = "model-key"
}

# ---------- 方法、集成、调用权限 / Methods, integrations, invoke permissions ----------

# 全部要登录：API Gateway 先用 Cognito 授权器检查 ID token，不通过直接 401，不调用 Lambda。
# All need sign-in: the Cognito authorizer checks the ID token first; on failure it answers 401 without the Lambda.
resource "aws_api_gateway_method" "route" {
  for_each = local.routes

  rest_api_id   = aws_api_gateway_rest_api.api.id
  resource_id   = local.path_ids[each.value.path]
  http_method   = each.value.method
  authorization = "COGNITO_USER_POOLS"
  authorizer_id = aws_api_gateway_authorizer.cognito.id
}

# Lambda proxy：整个请求原样交给 Lambda，它返回的 statusCode / headers / body 原样回给客户端。
# 调 Lambda 本身永远是 POST，和接口的方法无关。
# Lambda proxy: the whole request goes to the Lambda as is, and its statusCode / headers / body go back as is.
# Invoking a Lambda is always POST, whatever the endpoint's method.
resource "aws_api_gateway_integration" "route" {
  for_each = local.routes

  rest_api_id             = aws_api_gateway_rest_api.api.id
  resource_id             = local.path_ids[each.value.path]
  http_method             = aws_api_gateway_method.route[each.key].http_method
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = aws_lambda_function.api[each.value.function].invoke_arn
}

# 只允许这个 API 的这个方法和路径调用这个函数（任何 stage）。
# Only this API's method and path may invoke the function (any stage).
resource "aws_lambda_permission" "route" {
  for_each = local.routes

  statement_id  = "Allow-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api[each.value.function].function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.api.execution_arn}/*/${each.value.method}/${each.value.arn_path}"
}
