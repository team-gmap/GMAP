# 放网页文件的私有 bucket：`npm run build` 导出的 frontend/out/ 传到这里。只有 CloudFront 能读（cloudfront-web.tf）。
# 和放用户文件的 bucket（s3-files.tf）分开：网页是公开的，随时能重新 build；用户文件是私有的，删了就没了。
# The private bucket for the web page: frontend/out/, which `npm run build` exports, is uploaded here. Only
# CloudFront can read it (cloudfront-web.tf). Separate from the users' files (s3-files.tf): the page is public
# and can be built again at any time; the files are private and cannot be replaced.

resource "aws_s3_bucket" "web" {
  bucket = "${local.name}-web-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "web" {
  bucket = aws_s3_bucket.web.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# 只有我们这一个 CloudFront distribution 能读，别人的 CloudFront 也不行。
# Only our own CloudFront distribution may read, not anyone else's.
data "aws_iam_policy_document" "web_bucket" {
  statement {
    sid       = "AllowCloudFrontRead"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.web.arn}/*"]

    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.web.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "web" {
  bucket = aws_s3_bucket.web.id
  policy = data.aws_iam_policy_document.web_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.web]
}
