# REST API 里整个 API 只有一份的东西：API 本身、Cognito 授权器、/v1、API Gateway 自己的错误响应、deployment、stage、限流。
# 每个接口自己的路径、方法、集成、调用权限跟着它的 Lambda 文件（接口都在 lambda-api.tf）。
# 选 REST API 不选 HTTP API：以后要用的 WAF、按用户限流（usage plan）、API key 只有 REST API 有（设计文档第 5 节）。
# The parts of the REST API there is one of: the API, the Cognito authorizer, /v1, API Gateway's own error
# responses, the deployment, the stage and throttling. Each endpoint's path, method, integration and invoke
# permission live with its Lambda (the endpoints are in lambda-api.tf).
# REST rather than HTTP API: WAF, per-user throttling (usage plans) and API keys are REST-only (design doc 5).

resource "aws_api_gateway_rest_api" "api" {
  name = "${local.name}-api"

  endpoint_configuration {
    types = ["REGIONAL"]
  }
}

# Authorization 请求头里放 Cognito 的 ID token 本身（不带 "Bearer "）。API Gateway 先检查签名、签发方（我们的
# user pool）和有效期，不通过直接 401，Lambda 不会被调用；通过了才把 claims 交给 Lambda：
# event["requestContext"]["authorizer"]["claims"]。
# The Authorization header carries the Cognito ID token itself (no "Bearer "). API Gateway checks its signature,
# issuer (our user pool) and expiry first; on failure it answers 401 and no Lambda runs. On success the claims
# reach the Lambda in event["requestContext"]["authorizer"]["claims"].
resource "aws_api_gateway_authorizer" "cognito" {
  name            = "cognito"
  rest_api_id     = aws_api_gateway_rest_api.api.id
  type            = "COGNITO_USER_POOLS"
  provider_arns   = [aws_cognito_user_pool.users.arn]
  identity_source = "method.request.header.Authorization"
}

# 所有接口都放在 /v1 下面：以后改接口用 /v2，不影响旧客户端。
# Every endpoint sits under /v1, so a later /v2 leaves old clients working.
resource "aws_api_gateway_resource" "v1" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  parent_id   = aws_api_gateway_rest_api.api.root_resource_id
  path_part   = "v1"
}

# ---------- API Gateway 自己的错误 / API Gateway's own errors ----------
#
# 这些错误到不了 Lambda（401 没登录、404 路径不存在、429 限流、5xx），默认 body 是 {"message": "..."}。
# 改成和 Lambda 一样的 RFC 9457 Problem Details 加 code，客户端只解析一种格式。
# 模板里拿不到状态码，所以常见的几种各设一个、写死 status 和 title；其他的走 DEFAULT_4XX / DEFAULT_5XX，
# body 里没有 status。$context.error.messageString 本身带引号，所以不再加引号。
# Content-Type 用模板的键来设：gatewayresponse.header.Content-Type 实测不生效。
# These never reach a Lambda (401 signed out, 404 unknown path, 429 throttled, 5xx); their default body is
# {"message": "..."}. They are turned into the same RFC 9457 Problem Details plus code as the Lambdas return, so
# clients parse one format. Templates cannot read the status code, so the common types each get one with status
# and title written out; the rest fall back to DEFAULT_4XX / DEFAULT_5XX without status.
# $context.error.messageString is already quoted. The template key sets the Content-Type:
# gatewayresponse.header.Content-Type had no effect when tested.

locals {
  gateway_error_responses = {
    UNAUTHORIZED  = { status = 401, title = "Unauthorized" }
    ACCESS_DENIED = { status = 403, title = "Forbidden" }
    # 路径或方法不存在时 AWS 默认回 403，容易被当成没权限，改成 404。
    # AWS answers 403 for an unknown path or method, which reads like "no permission"; make it 404.
    MISSING_AUTHENTICATION_TOKEN = { status = 404, title = "Not Found" }
    THROTTLED                    = { status = 429, title = "Too Many Requests" }
  }
}

resource "aws_api_gateway_gateway_response" "known" {
  for_each = local.gateway_error_responses

  rest_api_id   = aws_api_gateway_rest_api.api.id
  response_type = each.key
  status_code   = tostring(each.value.status)

  response_templates = {
    "application/problem+json" = "{\"type\":\"about:blank\",\"title\":\"${each.value.title}\",\"status\":${each.value.status},\"detail\":$context.error.messageString,\"code\":\"$context.error.responseType\"}"
  }
}

resource "aws_api_gateway_gateway_response" "fallback" {
  for_each = toset(["DEFAULT_4XX", "DEFAULT_5XX"])

  rest_api_id   = aws_api_gateway_rest_api.api.id
  response_type = each.key

  response_templates = {
    "application/problem+json" = "{\"type\":\"about:blank\",\"title\":$context.error.messageString,\"code\":\"$context.error.responseType\"}"
  }
}

# ---------- 部署 / Deployment ----------

# 路由或错误响应有改动，就要新建一次 deployment，stage 才会用上。看的是代码文件变没变（filesha1，和 A2 一样）。
# 加接口时，在下面加两样：它所在文件的 filesha1；它的 resource、method、integration 的 id。
# 列 id 是为了让 deployment 排在它们之后建：API 里没有方法时，deployment 会失败。
# 不要放整个资源：没写的字段刚建好时是 null，下次刷新变成 {}，hash 会自己变，plan 就会多出一次重建。
# A route or error response change needs a new deployment before the stage serves it. What counts is whether the
# code files changed (filesha1, as in A2). When adding an endpoint, add two things below: the filesha1 of its
# file, and the ids of its resource, method and integration. The ids make the deployment wait for them: it fails
# while the API has no methods. Do not list whole resources: fields left unset are null right after creation and
# {} after the next refresh, so the hash changes by itself and the plan shows a needless replacement.
resource "aws_api_gateway_deployment" "api" {
  rest_api_id = aws_api_gateway_rest_api.api.id

  triggers = {
    redeployment = sha1(jsonencode([
      filesha1("${path.module}/api-gateway-rest.tf"),
      aws_api_gateway_authorizer.cognito.id,
      aws_api_gateway_resource.v1.id,
      [for response in aws_api_gateway_gateway_response.known : response.id],
      [for response in aws_api_gateway_gateway_response.fallback : response.id],

      # 全部接口（lambda-api.tf）：新路径资源在这里加，方法、集成按 routes 自动覆盖。
      # Every endpoint (lambda-api.tf): add a new path resource here; methods and integrations follow routes.
      filesha1("${path.module}/lambda-api.tf"),
      [for id in values(local.path_ids) : id],
      aws_api_gateway_resource.chat.id,
      aws_api_gateway_resource.file.id,
      aws_api_gateway_resource.settings.id,
      [for method in aws_api_gateway_method.route : method.id],
      [for integration in aws_api_gateway_integration.route : integration.id],
    ]))
  }

  # 先建新的 deployment、stage 切过去之后再删旧的，中间不会断。
  # Create the new deployment and move the stage before deleting the old one, so there is no gap.
  lifecycle {
    create_before_destroy = true
  }
}

# stage 名字跟着环境：地址是 https://<id>.execute-api.<region>.amazonaws.com/dev/v1/runs。
# 访问日志先不开：要先给整个账号设 CloudWatch 角色（aws_api_gateway_account，region 级的账号设置）。
# The stage is named after the environment: https://<id>.execute-api.<region>.amazonaws.com/dev/v1/runs.
# No access logs yet: they need an account-wide CloudWatch role (aws_api_gateway_account, a per-Region setting).
resource "aws_api_gateway_stage" "api" {
  rest_api_id   = aws_api_gateway_rest_api.api.id
  deployment_id = aws_api_gateway_deployment.api.id
  stage_name    = var.environment
}

# 成本保险：整个 stage 每秒 10 次、突发 20 次，超了 API Gateway 直接回 429，后面的 Lambda、DynamoDB 都不会被调用。
# API Gateway 自带的是账号级上限（悉尼每秒 10,000 次、突发 5,000 次，所有 API 共用），保护的是 AWS，不是我们的费用。
# Cost guard: 10 requests per second with a burst of 20 for the whole stage; beyond that API Gateway answers 429
# and no Lambda or DynamoDB call happens. The built-in limit is account-wide (10,000 rps, burst 5,000 in Sydney,
# shared by every API) and protects AWS, not our bill.
resource "aws_api_gateway_method_settings" "all" {
  rest_api_id = aws_api_gateway_rest_api.api.id
  stage_name  = aws_api_gateway_stage.api.stage_name
  method_path = "*/*"

  settings {
    throttling_rate_limit  = 10
    throttling_burst_limit = 20
  }
}
