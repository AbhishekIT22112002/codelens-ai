# ==============================================================================
# CodeLens AI — sandbox stack, version constraints.
#
# This is NOT the production stack. See ../main.tf for that one (ECS Fargate,
# RDS, ElastiCache, ALB). This directory deploys the SAME docker-compose.yml the
# project already ships, onto ONE small EC2 instance, for cheap end-to-end
# testing against a real GitHub App.
#
# Terraform only reads .tf files in its own working directory, so this directory
# and the production stack above it are completely independent root modules with
# independent state. Nothing here can touch anything there.
# ==============================================================================

terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
    local = {
      source  = "hashicorp/local"
      version = "~> 2.5"
    }
  }
}

# ------------------------------------------------------------------------------
# State stays LOCAL and is gitignored.
#
# terraform.tfstate here contains the generated SECRET_KEY, the Postgres password
# and the SSH private key. A remote S3 backend is deliberately not used: this
# stack is a disposable test environment with a single operator, and the bucket
# would cost more setup than the stack itself. Do not commit the state file.
# ------------------------------------------------------------------------------
