# 放 agent 生成的文件（现在是 Excel）的私有 bucket。对象在 users/<sub>/spaces/<space>/files/ 下，记录在 DynamoDB。
# 用户只能用 files 函数给的 5 分钟链接下载；agent 能读写，files 函数只能读。没有过期规则：文件和对话一样一直留着。
# The private bucket for the files the agent makes (Excel for now). Objects live under
# users/<sub>/spaces/<space>/files/, their records in DynamoDB. A user downloads only through the five-minute
# link the files function gives; the agent reads and writes, the files function only reads. No expiry rule:
# files stay, as chats do.

data "aws_caller_identity" "current" {}

# bucket 名全球唯一，所以带上账号 ID。
# Bucket names are global, so the account id is part of it.
resource "aws_s3_bucket" "files" {
  bucket = "${local.name}-files-${data.aws_caller_identity.current.account_id}"

  # 删了它用户的文件就没了；真要删先手动去掉这一行。
  # Deleting it loses the users' files; remove this line by hand first if you really mean it.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "files" {
  bucket = aws_s3_bucket.files.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# 关掉 ACL：权限只看 bucket policy 和 IAM。
# ACLs off: access is decided by bucket policy and IAM only.
resource "aws_s3_bucket_ownership_controls" "files" {
  bucket = aws_s3_bucket.files.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "files" {
  bucket = aws_s3_bucket.files.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# 只允许 HTTPS。
# HTTPS only.
data "aws_iam_policy_document" "files_bucket" {
  statement {
    sid       = "DenyWithoutTLS"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.files.arn, "${aws_s3_bucket.files.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "files" {
  bucket = aws_s3_bucket.files.id
  policy = data.aws_iam_policy_document.files_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.files]
}

# 没传完的分段上传一周后删掉（现在都是一次上传，这是兜底）。
# Unfinished multipart uploads are removed after a week (uploads are single puts today; this is a backstop).
resource "aws_s3_bucket_lifecycle_configuration" "files" {
  bucket = aws_s3_bucket.files.id

  rule {
    id     = "abort-unfinished-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}
