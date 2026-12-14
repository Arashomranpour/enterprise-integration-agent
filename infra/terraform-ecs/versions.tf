terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # Use remote, encrypted state for anything shared: it holds the API-keys secret value.
  # backend "s3" {
  #   bucket       = "my-tf-state"
  #   key          = "enterprise-integration-agent/terraform.tfstate"
  #   region       = "eu-west-1"
  #   use_lockfile = true
  #   encrypt      = true
  # }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project     = var.project
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}

locals {
  name = "${var.project}-${var.environment}"
  azs  = slice(data.aws_availability_zones.available.names, 0, 2)
  mcp_servers = {
    crm       = { port = 8101 }
    erp       = { port = 8102 }
    ticketing = { port = 8103 }
  }
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
}
