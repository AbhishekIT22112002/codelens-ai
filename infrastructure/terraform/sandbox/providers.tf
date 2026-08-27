# ==============================================================================
# Provider — pinned to ONE account, by construction.
#
# There are two AWS accounts on this machine:
#
#   113892880337  anand-admin          WORK ACCOUNT. Never used by this project.
#   913771848281  personal-account-iam this stack's target.
#
# `allowed_account_ids` is the guard that matters. It is not a comment or a
# convention: the AWS provider calls sts:GetCallerIdentity during plan/apply and
# ABORTS if the resolved credentials belong to any account not in this list. So
# if AWS_PROFILE, an env var, or a stale ~/.aws/credentials ever points at the
# work account, Terraform errors out before creating a single resource:
#
#   Error: AWS account ID not allowed: 113892880337
#
# Combined with `profile` below (which never defaults to "default"), the work
# account is unreachable from this directory by any accident short of someone
# editing this file.
# ==============================================================================

provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile

  allowed_account_ids = [var.aws_account_id]

  default_tags {
    tags = {
      Project     = "codelens"
      Environment = "sandbox"
      ManagedBy   = "terraform"
      Component   = "codelens-ai"
      CostCenter  = "personal-credit"
    }
  }
}

# A second, explicit assertion. `allowed_account_ids` already fails the apply,
# but this surfaces the account in `terraform output` and in the preflight check
# so the operator can SEE which account they are about to touch.
data "aws_caller_identity" "current" {
  lifecycle {
    postcondition {
      condition     = self.account_id == var.aws_account_id
      error_message = "REFUSING TO APPLY: credentials resolve to account ${self.account_id}, not the expected personal account ${var.aws_account_id}. Check AWS_PROFILE and var.aws_profile."
    }
  }
}

data "aws_region" "current" {}
