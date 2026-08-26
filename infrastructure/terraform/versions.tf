# ==============================================================================
# CodeLens AI — Terraform and provider version constraints.
#
# `terraform >= 1.9` is required for:
#   * `variable` blocks with multiple `validation` blocks and cross-attribute
#     `precondition` checks (used in modules/loadbalancer),
#   * the `templatestring`-free `for`/`merge` composition used to build container
#     definitions without a `local_file` round trip.
#
# Provider pins stay on the AWS provider 5.x line. Moving to 6.x is a deliberate
# upgrade, not a drive-by: it changed defaults on several resources used here
# (notably S3 and default tags), so bump it in its own commit with a fresh plan.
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
  }
}

# ------------------------------------------------------------------------------
# Remote state — INTENTIONALLY COMMENTED OUT.
#
# A first-time `terraform init` must succeed on a clean machine, and it cannot if
# it is pointed at an S3 bucket that does not exist yet. So: apply once with local
# state, or create the bucket and table out of band, then uncomment this block and
# run `terraform init -migrate-state`.
#
# The state file contains the generated `SECRET_KEY`, the RDS master password and
# the ElastiCache auth token in plaintext. Treat it as a secret:
#
#   1. Create the bucket with versioning + default encryption + public access
#      blocked, in the same account and region as the stack:
#
#        aws s3api create-bucket --bucket <STATE_BUCKET> --region <REGION> \
#          --create-bucket-configuration LocationConstraint=<REGION>
#        aws s3api put-bucket-versioning --bucket <STATE_BUCKET> \
#          --versioning-configuration Status=Enabled
#        aws s3api put-bucket-encryption --bucket <STATE_BUCKET> \
#          --server-side-encryption-configuration \
#          '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"}}]}'
#        aws s3api put-public-access-block --bucket <STATE_BUCKET> \
#          --public-access-block-configuration \
#          'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'
#
#   2. Create the lock table (skip if you use `use_lockfile`, see below):
#
#        aws dynamodb create-table --table-name <LOCK_TABLE> \
#          --attribute-definitions AttributeName=LockID,AttributeType=S \
#          --key-schema AttributeName=LockID,KeyType=HASH \
#          --billing-mode PAY_PER_REQUEST
#
#   3. Uncomment, fill in, and run `terraform init -migrate-state`.
#
# terraform {
#   backend "s3" {
#     bucket  = "<STATE_BUCKET>"                       # globally unique; no default is invented here
#     key     = "codelens/production/terraform.tfstate"
#     region  = "<REGION>"                             # same value as var.aws_region
#     encrypt = true
#
#     # State locking. On Terraform 1.9 use the DynamoDB table created above:
#     dynamodb_table = "<LOCK_TABLE>"
#     # On Terraform >= 1.10 prefer native S3 locking and delete the line above:
#     # use_lockfile = true
#   }
# }
# ------------------------------------------------------------------------------
