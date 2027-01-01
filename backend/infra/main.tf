# 多个文件共用的 data source。
# Data sources shared by several files.

# AWS 账号 ID：bucket 名全球唯一，所以名字里带上它。
# The AWS account id: bucket names are global, so it is part of them.
data "aws_caller_identity" "current" {}

# 每个 Lambda 角色的信任策略：只有 Lambda 服务能扮演这个角色。只是一段 JSON，不会在 AWS 上建任何东西；
# 每个 Lambda 仍有自己的角色和自己的权限（设计文档 6.6）。
# Trust policy for every Lambda role: only the Lambda service may assume it. Just a JSON document, nothing is
# created in AWS; each Lambda still has its own role and its own permissions (design doc 6.6).
data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}
