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
  type    = string
  default = "latest"
}

variable "aurora_cluster_identifier" {
  description = "An existing Aurora PostgreSQL Serverless v2 cluster with IAM authentication (express configuration works, min capacity 0)."
  type        = string
}

variable "db_name" {
  type    = string
  default = "eia"
}

variable "db_user" {
  description = "Database role the function signs in as with IAM (created by scripts/aurora_init.py)."
  type        = string
  default     = "eia_app"
}

variable "api_keys_json" {
  description = "JSON map of API key -> {user_id, role}. The defaults are the public demo keys from the README."
  type        = string
  sensitive   = true
  default     = "{\"demo-intake\":{\"user_id\":\"web-form\",\"role\":\"intake\"},\"demo-agent\":{\"user_id\":\"sam.support\",\"role\":\"support_agent\"},\"demo-supervisor\":{\"user_id\":\"pat.supervisor\",\"role\":\"supervisor\"},\"demo-finance\":{\"user_id\":\"fran.finance\",\"role\":\"finance_manager\"},\"demo-auditor\":{\"user_id\":\"alex.audit\",\"role\":\"auditor\"},\"demo-admin\":{\"user_id\":\"root\",\"role\":\"admin\"}}"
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
