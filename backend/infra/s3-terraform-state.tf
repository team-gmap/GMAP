# 放 Terraform state 的私有 bucket（backend.tf 的 backend "s3" 用它），团队共用一份 state。
# Private bucket for the Terraform state (used by backend "s3" in backend.tf), shared by the team.
#
# 它由这份 state 自己管：bucket 先用 aws cli 建好，再用下面的 import 块收编，不用 -migrate-state。
# state 里有 smoke test 账号的明文密码，所以不公开、加密、开版本控制，并防止被 destroy。
# 名字不带环境：dev 和以后的 prod 共用这个 bucket。加 prod 时只让 dev 这套管它（给这些资源加条件）。
# This state manages its own bucket: the bucket was created with the aws cli, then taken over by the import
# blocks below, with no -migrate-state. The state holds the smoke test user's password in plain text, so the
# bucket is private, encrypted, versioned and protected from destroy.
# The name has no environment: dev and a later prod share this bucket. When prod is added, only the dev set
# should manage it (put a condition on these resources).

locals {
  # 要和 backend.tf 的 bucket 一致（backend 块不能用变量）。
  # Keep equal to the bucket in backend.tf (backend blocks cannot use variables).
  terraform_state_bucket = "team-gmap-tfstate"
}

import {
  to = aws_s3_bucket.terraform_state
  id = local.terraform_state_bucket
}

resource "aws_s3_bucket" "terraform_state" {
  bucket = local.terraform_state_bucket

  # 删了它就丢了所有资源的记录；真要删先手动去掉这一行。
  # Deleting it loses the record of every resource; remove this line by hand first if you really mean it.
  lifecycle {
    prevent_destroy = true
  }
}

import {
  to = aws_s3_bucket_public_access_block.terraform_state
  id = local.terraform_state_bucket
}

resource "aws_s3_bucket_public_access_block" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

import {
  to = aws_s3_bucket_ownership_controls.terraform_state
  id = local.terraform_state_bucket
}

# 关掉 ACL：bucket 里所有对象都归本账号所有，权限只看 bucket policy 和 IAM。
# ACLs off: every object belongs to this account, and access is decided by bucket policy and IAM only.
resource "aws_s3_bucket_ownership_controls" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

import {
  to = aws_s3_bucket_server_side_encryption_configuration.terraform_state
  id = local.terraform_state_bucket
}

resource "aws_s3_bucket_server_side_encryption_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

import {
  to = aws_s3_bucket_versioning.terraform_state
  id = local.terraform_state_bucket
}

# 官方强烈建议开：state 被写坏或误删时可以找回旧版本。
# Strongly recommended by HashiCorp: old versions can be restored if the state is corrupted or deleted.
resource "aws_s3_bucket_versioning" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  versioning_configuration {
    status = "Enabled"
  }
}

# 每次 apply 都会留一个旧版本，留 90 天够回滚了。这条是新建的，不是收编的。
# Every apply leaves an old version; 90 days is enough for rollbacks. This one is new, not imported.
resource "aws_s3_bucket_lifecycle_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }

  depends_on = [aws_s3_bucket_versioning.terraform_state]
}
