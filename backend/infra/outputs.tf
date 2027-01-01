output "agent_function" {
  description = "agent 函数名，看日志和 Durable executions 时用 / Agent function name, for logs and Durable executions."
  value       = aws_lambda_function.agent_run.function_name
}

output "api_url" {
  description = "REST API stage 的地址，所有接口都在它下面（如 <api_url>/v1/runs）/ Base URL of the REST API stage; every endpoint sits under it (e.g. <api_url>/v1/runs)."
  value       = aws_api_gateway_stage.api.invoke_url
}

output "region" {
  description = "部署区域，scripts/chat.py 登录要用 / Deployment region; scripts/chat.py needs it to sign in."
  value       = var.region
}

output "runs_url" {
  description = "POST /v1/runs 的完整地址（发 prompt、打断）/ Full URL of POST /v1/runs (send a prompt, interrupt)."
  # trimsuffix：不管 invoke_url 末尾有没有 /，都不会拼出 //。
  # trimsuffix: no double slash whether or not invoke_url ends with /.
  value = "${trimsuffix(aws_api_gateway_stage.api.invoke_url, "/")}/v1/runs"
}

output "smoke_test_password" {
  description = "smoke test 账号的密码，用 terraform output -raw smoke_test_password 取 / Smoke test user's password; read with terraform output -raw smoke_test_password."
  value       = random_password.smoke_test.result
  sensitive   = true
}

output "smoke_test_username" {
  description = "smoke test 账号 / Smoke test user."
  value       = aws_cognito_user.smoke_test.username
}

output "table_name" {
  description = "DynamoDB 单表的名字，调试时 aws dynamodb get-item 用 / DynamoDB single table name, for aws dynamodb get-item while debugging."
  value       = aws_dynamodb_table.main.name
}

output "user_pool_client_id" {
  description = "app client ID，登录时要用 / App client ID, needed to sign in."
  value       = aws_cognito_user_pool_client.app.id
}

output "user_pool_id" {
  description = "user pool ID / User pool ID."
  value       = aws_cognito_user_pool.users.id
}

output "web_bucket" {
  description = "放网页文件的 bucket，部署时把 frontend/out 传到这里 / Bucket for the web page; frontend/out is uploaded here."
  value       = aws_s3_bucket.web.id
}

output "web_distribution_id" {
  description = "CloudFront distribution ID，部署后清缓存要用 / CloudFront distribution ID, needed to clear its cache after an upload."
  value       = aws_cloudfront_distribution.web.id
}

output "web_url" {
  description = "网页的地址 / Address of the web page."
  value       = "https://${aws_cloudfront_distribution.web.domain_name}"
}
