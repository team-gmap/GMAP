# Terraform and provider versions.
# Terraform 和 provider 的版本。

terraform {
  # 1.10+ for use_lockfile in backend.tf.
  # backend.tf 里的 use_lockfile 要 1.10 以上。
  required_version = ">= 1.10.0"

  required_providers {
    # 6.75+ for durable_config on aws_lambda_function (the agent Lambda).
    # 6.75 起 aws_lambda_function 才有 durable_config（主 agent Lambda 要用）。
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }

    # Zips each Lambda's code folder.
    # 把每个 Lambda 的代码目录打成 zip。
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }

    # Password for the smoke test user, so none is written in this public repo.
    # 生成 smoke test 账号的密码，公开仓库里不写密码。
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}
