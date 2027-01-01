# 网页的入口：浏览器只访问 CloudFront 这一个网址。/v1/* 转给 API Gateway，其他的从 S3 拿网页文件。
# 网页和 API 同一个网址，所以不用配 CORS。
# The way in for the web page: the browser talks to this one address. /v1/* goes to API Gateway, everything else
# is a file from S3. The page and the API share an address, so no CORS is needed.

locals {
  web_origin = "web"
  api_origin = "api"
}

# ---------- AWS 现成的策略 / Policies AWS provides ----------

# 网页文件：缓存。/ Page files: cached.
data "aws_cloudfront_cache_policy" "optimized" {
  name = "Managed-CachingOptimized"
}

# API：不缓存，不然一个用户的对话可能发给另一个用户。
# The API: never cached, or one user's chats could be sent to another.
data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}

# API：把浏览器发来的请求头都转过去，包括 Authorization（默认会被删掉）。Host 除外：API Gateway 要看到自己的域名。
# The API: pass on every header from the browser, Authorization too (dropped by default). Except Host: API Gateway
# has to see its own domain there.
data "aws_cloudfront_origin_request_policy" "all_except_host" {
  name = "Managed-AllViewerExceptHostHeader"
}

# 网页：加上常用的安全响应头，比如不让别的网站把我们的页面嵌进去。
# The page: the usual security headers, such as not letting other sites embed it.
data "aws_cloudfront_response_headers_policy" "security" {
  name = "Managed-SecurityHeadersPolicy"
}

# ---------- 读 S3 的身份 / Access to S3 ----------

# CloudFront 读 S3 时给请求签名，bucket 就不用公开。
# CloudFront signs its requests to S3, so the bucket stays private.
resource "aws_cloudfront_origin_access_control" "web" {
  name                              = "${local.name}-web"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# ---------- 网址和文件名 / Addresses and file names ----------

# 网址是 /chat，S3 里的文件是 chat.html。带点的是真文件名（.js、.css），不改。"/" 由 default_root_object 处理。
# The address is /chat and the file in S3 is chat.html. A path with a dot is a real file name (.js, .css) and
# stays as it is. default_root_object takes care of "/".
# 最后多一个斜杠的（/chat/）跳到 /chat，和 Next.js 自己的服务器一样。跳转地址写全域名：不然 //evil.com/ 会跳到别人的网站。
# An extra slash at the end (/chat/) redirects to /chat, as Next.js's own server does. The redirect names our host
# in full: otherwise //evil.com/ would lead to someone else's site.
resource "aws_cloudfront_function" "add_html" {
  name    = "${local.name}-add-html"
  runtime = "cloudfront-js-2.0"
  comment = "/chat -> /chat.html, /chat/ redirects to /chat"

  code = <<-EOT
    function handler(event) {
      const request = event.request;

      if (request.uri !== "/" && request.uri.endsWith("/")) {
        const path = request.uri.replace(/\/+$/, "");
        const query = request.rawQueryString();
        let location = "https://" + request.headers.host.value + path;
        if (query) {
          location += "?" + query;
        }
        return {
          statusCode: 308,
          statusDescription: "Permanent Redirect",
          headers: { location: { value: location } },
        };
      }

      if (request.uri !== "/" && !request.uri.includes(".")) {
        request.uri += ".html";
      }
      return request;
    }
  EOT
}

# ---------- CloudFront ----------

resource "aws_cloudfront_distribution" "web" {
  comment             = "${local.name}-web"
  enabled             = true
  is_ipv6_enabled     = true
  default_root_object = "index.html"

  origin {
    origin_id                = local.web_origin
    domain_name              = aws_s3_bucket.web.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.web.id
  }

  # origin_path 补上 stage：/v1/runs 变成 /dev/v1/runs。
  # origin_path adds the stage: /v1/runs becomes /dev/v1/runs.
  origin {
    origin_id   = local.api_origin
    domain_name = "${aws_api_gateway_rest_api.api.id}.execute-api.${var.region}.amazonaws.com"
    origin_path = "/${aws_api_gateway_stage.api.stage_name}"

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  ordered_cache_behavior {
    path_pattern             = "/v1/*"
    target_origin_id         = local.api_origin
    viewer_protocol_policy   = "https-only"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_except_host.id
  }

  default_cache_behavior {
    target_origin_id           = local.web_origin
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.optimized.id
    response_headers_policy_id = data.aws_cloudfront_response_headers_policy.security.id

    function_association {
      event_type   = "viewer-request"
      function_arn = aws_cloudfront_function.add_html.arn
    }
  }

  # 不设自定义错误页（custom_error_response）：它对 /v1/* 也生效，会把 API 返回的 404 JSON 换成网页。
  # No custom_error_response: it would also apply to /v1/* and replace the API's 404 JSON with a page.

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  # 先用 CloudFront 自带的 https://xxxx.cloudfront.net；以后换自己的域名再加证书。
  # CloudFront's own https://xxxx.cloudfront.net for now; our own domain will need a certificate here.
  viewer_certificate {
    cloudfront_default_certificate = true
  }
}
