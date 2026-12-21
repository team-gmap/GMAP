# 用户登录：user pool、app client 和 smoke test 账号。
# REST API 的 Cognito 授权器用这个 user pool 检查 token；Lambda 只从 claims["sub"] 取用户身份（设计文档 6.2）。
# 没有前端，所以不建托管登录页（domain、branding、OAuth 设置），做客户端时再加。
# User sign-in: the user pool, the app client and the smoke test user.
# The REST API's Cognito authorizer checks tokens against this pool; Lambdas take the caller only from
# claims["sub"] (design doc 6.2). No frontend yet, so no managed login (domain, branding, OAuth settings).

resource "aws_cognito_user_pool" "users" {
  name = "${local.name}-users"

  # ---------- 建好后不能改 / Fixed once the pool exists ----------

  # 邮箱就是用户名。改这一项 Terraform 会删掉整个 user pool 重建（所有账号都没了）。
  # The email address is the username. Changing this makes Terraform replace the whole pool (all users lost).
  username_attributes = ["email"]

  # Foo@x.com 和 foo@x.com 是同一个账号。不写的话 API 默认区分大小写；改这一项也会重建 user pool。
  # Foo@x.com and foo@x.com are one account. The API default is case-sensitive; changing this also replaces the pool.
  username_configuration {
    case_sensitive = false
  }

  # 必填属性只有邮箱；名字等标准属性是选填的，存在 Cognito 里。必填属性建好后不能改（apply 会报错）。
  # Email is the only required attribute; name and other standard attributes are optional and live in Cognito.
  # Required attributes cannot change later (apply fails).
  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true

    string_attribute_constraints {
      min_length = 0
      max_length = 2048
    }
  }

  # ---------- 以后能改 / Can change later ----------

  auto_verified_attributes = ["email"]

  # 至少 8 位，大写、小写、数字，不要求符号（Cognito 默认要符号）。
  # At least 8 characters with upper case, lower case and a number; no symbol (Cognito's default wants one).
  password_policy {
    minimum_length                   = 8
    require_uppercase                = true
    require_lowercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 7
  }

  # 只有管理员能建账号：Cognito 默认任何人只凭 client ID 就能调 SignUp 自己注册。有了客户端再打开。
  # Only admins create users: by default anyone with the client ID can call SignUp. Open it when a client exists.
  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  mfa_configuration = "OFF"

  # 以后的托管登录页需要 Essentials 或以上。
  # Managed login (later) needs Essentials or higher.
  user_pool_tier = "ESSENTIALS"

  # Cognito 自带的邮件有每日上限，正式上线前换成 SES。
  # Cognito's own email has a daily limit; switch to SES before launch.
  email_configuration {
    email_sending_account = "COGNITO_DEFAULT"
  }

  # 删 user pool 会连所有账号一起删掉、找不回来。Terraform 不写时默认 INACTIVE。
  # Deleting the pool deletes every user for good. Terraform's default is INACTIVE.
  deletion_protection = "ACTIVE"
}

# 给以后的客户端用的 client。不带 secret：客户端代码是公开的，放不住 secret。
# The client for the future app. No secret: client code is public, so a secret would not stay secret.
resource "aws_cognito_user_pool_client" "app" {
  name         = "${local.name}-app"
  user_pool_id = aws_cognito_user_pool.users.id

  generate_secret = false

  # 两种账号密码登录都开：
  # - ADMIN_USER_PASSWORD_AUTH 走 AdminInitiateAuth，必须带 AWS 凭证；
  # - USER_PASSWORD_AUTH 走 InitiateAuth，有 client ID、邮箱和密码就能登录（命令行、Postman 都行），
  #   密码经 HTTPS 直接发给 Cognito。
  # 现在只有管理员能建账号，池里只有 smoke test 一个账号（24 位随机密码），所以风险小。官方给自建客户端推荐 SRP
  # （不在网络上传密码）：做客户端时加上它，再决定要不要去掉 USER_PASSWORD_AUTH。
  # token 有效期用默认值：ID / access 1 小时，refresh 30 天。
  # Both password sign-ins are on:
  # - ADMIN_USER_PASSWORD_AUTH goes through AdminInitiateAuth and needs AWS credentials;
  # - USER_PASSWORD_AUTH goes through InitiateAuth: the client ID, email and password are enough (CLI or
  #   Postman), and the password is sent to Cognito over HTTPS.
  # Only admins create users and the pool holds just the smoke test user (24-character random password), so the
  # risk is low. AWS recommends SRP for custom apps (no password on the wire): add it when a client exists, then
  # decide whether to drop USER_PASSWORD_AUTH. Token lifetimes are the defaults: ID / access 1 hour, refresh 30 days.
  explicit_auth_flows = [
    "ALLOW_ADMIN_USER_PASSWORD_AUTH",
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]

  # 登录失败时不透露这个邮箱有没有账号。
  # Sign-in errors do not reveal whether an email has an account.
  prevent_user_existence_errors = "ENABLED"
}

# ---------- smoke test 账号 / Smoke test user ----------
#
# 测试整条链路用。密码随机生成，不写进公开仓库；它存在 S3 的 state 里（明文），用
# terraform output -raw smoke_test_password 取。能读 state bucket 的人就能拿到密码。
# For end-to-end tests. The password is generated, never written in this public repo; it sits in the state in
# S3 (plain text) and is read with terraform output -raw smoke_test_password. Anyone who can read the state
# bucket can read it.

locals {
  smoke_test_username = "smoke-test@example.com" # example.com 是保留域名，没人收得到邮件 / reserved domain, nobody gets its mail
}

# 24 位字母和数字，大写、小写、数字各至少 1 个，符合上面的密码规则；不带符号，命令行里不用转义。
# 24 letters and digits with at least one upper, lower and digit, so it meets the policy above; no symbols,
# so nothing needs escaping on the command line.
resource "random_password" "smoke_test" {
  length      = 24
  special     = false
  min_upper   = 1
  min_lower   = 1
  min_numeric = 1
}

resource "aws_cognito_user" "smoke_test" {
  user_pool_id   = aws_cognito_user_pool.users.id
  username       = local.smoke_test_username
  password       = random_password.smoke_test.result # 永久密码，第一次登录不用改 / permanent: no change asked at first sign-in
  message_action = "SUPPRESS"                        # 不发邀请邮件 / no invitation email

  attributes = {
    email          = local.smoke_test_username
    email_verified = "true"
  }
}
