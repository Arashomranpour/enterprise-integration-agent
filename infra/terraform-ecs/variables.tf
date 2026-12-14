variable "project" {
  type    = string
  default = "eia"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "region" {
  type    = string
  default = "eu-west-1"
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "image_tag" {
  description = "Tag of the image pushed to the ECR repository."
  type        = string
  default     = "latest"
}

variable "api_keys_json" {
  description = "JSON map of API key -> {user_id, role}. Replace with an IdP for real users."
  type        = string
  sensitive   = true
}

variable "llm_provider" {
  description = "heuristic | groq"
  type        = string
  default     = "groq"
}

variable "llm_key_mode" {
  description = "byok: callers send X-Groq-Api-Key per request (no key stored). server: workers use the Groq secret."
  type        = string
  default     = "byok"
  validation {
    condition     = contains(["byok", "server"], var.llm_key_mode)
    error_message = "llm_key_mode must be byok or server."
  }
}

variable "groq_api_key" {
  description = "Only for llm_key_mode = server (internal deployments). Leave empty for byok."
  type        = string
  default     = ""
  sensitive   = true
}

variable "groq_model" {
  type    = string
  default = "openai/gpt-oss-120b"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_multi_az" {
  type    = bool
  default = false
}

variable "api_desired_count" {
  type    = number
  default = 1
}

variable "worker_max_count" {
  type    = number
  default = 4
}

variable "acm_certificate_arn" {
  description = "Optional ACM certificate for HTTPS on the load balancer."
  type        = string
  default     = ""
}

variable "allowed_ingress_cidrs" {
  description = "Who may reach the load balancer."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "log_retention_days" {
  type    = number
  default = 30
}
