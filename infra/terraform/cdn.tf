# CloudFront is the public HTTPS entry point. Nothing is cached: every request is an API call or the
# small console page. Free-tier usage for a demo.

data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}

data "aws_cloudfront_origin_request_policy" "all_viewer" {
  name = "Managed-AllViewerExceptHostHeader" # forwards X-API-Key and X-Groq-Api-Key
}

locals {
  function_host = trimsuffix(trimprefix(aws_lambda_function_url.app.function_url, "https://"), "/")
}

resource "aws_cloudfront_distribution" "app" {
  enabled         = true
  comment         = local.name
  price_class     = "PriceClass_100"
  is_ipv6_enabled = true

  origin {
    origin_id   = "lambda"
    domain_name = local.function_host
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
      origin_read_timeout    = 60
    }
  }

  default_cache_behavior {
    target_origin_id         = "lambda"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer.id
    compress                 = true
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}
