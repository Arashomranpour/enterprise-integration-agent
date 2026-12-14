variable "project" {
  type    = string
  default = "eia"
}

variable "environment" {
  type    = string
  default = "demo"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "image_tag" {
  description = "Tag of the image pushed to the ECR repository (see README: Deploy to AWS)."
  type        = string
  default     = "latest"
}

variable "database_url" {
  description = "Postgres connection string, e.g. from Neon (free tier): postgresql://user:pass@host/db?sslmode=require"
  type        = string
  sensitive   = true
}

variable "api_keys_json" {
  description = "JSON map of API key -> {user_id, role}. The defaults are the public demo keys from the README."
  type        = string
  sensitive   = true
  default     = <<-EOT
    {"demo-intake":{"user_id":"web-form","role":"intake"},
     "demo-agent":{"user_id":"sam","role":"support_agent"},
     "demo-supervisor":{"user_id":"pat","role":"supervisor"},
     "demo-finance":{"user_id":"fin","role":"finance_manager"},
     "demo-auditor":{"user_id":"aud","role":"auditor"},
     "demo-admin":{"user_id":"root","role":"admin"}}
  EOT
}

variable "groq_model" {
  type    = string
  default = "openai/gpt-oss-120b"
}

variable "memory_mb" {
  type    = number
  default = 1024
}

variable "log_retention_days" {
  type    = number
  default = 7
}
