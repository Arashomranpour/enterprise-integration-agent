output "url" {
  description = "Approvals console and API (HTTPS, through CloudFront)."
  value       = "https://${aws_cloudfront_distribution.app.domain_name}"
}

output "function_url" {
  value = aws_lambda_function_url.app.function_url
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "function_name" {
  value = aws_lambda_function.app.function_name
}
