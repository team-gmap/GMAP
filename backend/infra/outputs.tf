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
