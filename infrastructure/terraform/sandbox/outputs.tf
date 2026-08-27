# ==============================================================================
# Outputs.
#
# The GitHub App cannot be created until this stack exists, because its callback
# and webhook URLs are derived from the Elastic IP allocated here. So these
# outputs are not decoration -- github_app_callback_url and
# github_app_webhook_url are the values that get pasted into the App form, and
# they must match what the application is configured with, exactly.
# ==============================================================================

output "aws_account_id" {
  description = "The account this stack was applied to. Must be the personal account, never 113892880337."
  value       = data.aws_caller_identity.current.account_id
}

output "aws_region" {
  description = "Region the stack lives in."
  value       = var.aws_region
}

output "public_ip" {
  description = "Elastic IP. Survives instance stop/start, so the GitHub App's URLs stay valid."
  value       = aws_eip.this.public_ip
}

output "hostname" {
  description = "Public hostname Caddy holds a certificate for."
  value       = local.hostname
}

output "dashboard_url" {
  description = "The CodeLens dashboard."
  value       = local.public_url
}

output "api_docs_url" {
  description = "FastAPI's interactive docs."
  value       = "${local.public_url}/docs"
}

output "health_url" {
  description = "Liveness endpoint; the first thing to curl if something looks wrong."
  value       = "${local.public_url}/health"
}

# ------------------------------------------------------------------------------
# GitHub App registration values
# ------------------------------------------------------------------------------

output "github_app_callback_url" {
  description = "Paste into the App's 'Callback URL'. Must match GITHUB_OAUTH_REDIRECT_URI exactly."
  value       = "${local.public_url}/api/v1/github/callback"
}

output "github_app_webhook_url" {
  description = "Paste into the App's 'Webhook URL'."
  value       = "${local.public_url}/api/v1/webhooks/github"
}

output "github_app_homepage_url" {
  description = "Paste into the App's 'Homepage URL'."
  value       = local.public_url
}

# ------------------------------------------------------------------------------
# Operating the box
# ------------------------------------------------------------------------------

output "instance_id" {
  description = "EC2 instance id; every ./sandbox.sh subcommand addresses the box by this."
  value       = aws_instance.this.id
}

output "shell_command" {
  description = "Interactive shell with no open SSH port. Needs the Session Manager plugin."
  value       = "aws ssm start-session --target ${aws_instance.this.id} --profile ${var.aws_profile} --region ${var.aws_region}"
}

output "ssh_command" {
  description = "Fallback only, and only if var.ssh_ingress_cidrs is non-empty."
  value       = "ssh -i ${abspath(local_sensitive_file.ssh_key.filename)} ec2-user@${aws_eip.this.public_ip}"
}

output "grafana_url" {
  description = "Grafana, when enable_observability is true. Log in as admin; password is in SSM."
  value       = var.enable_observability ? "${local.public_url}/grafana" : "(observability profile disabled)"
}

output "bedrock_model_id" {
  description = "Inference profile the deployment calls. Verify with `./sandbox.sh bedrock-check`."
  value       = var.llm_provider == "bedrock" ? var.bedrock_model_id : "(llm_provider is ${var.llm_provider})"
}

output "artifacts_bucket" {
  description = "Where the source bundle and boot configuration live."
  value       = aws_s3_bucket.artifacts.id
}

output "ssm_parameter_prefix" {
  description = "Where the GitHub App and Gemini credentials go. Write them with `./sandbox.sh set-secret`."
  value       = local.ssm_prefix
}

output "unset_secrets" {
  description = "Credentials this stack cannot generate; the deployment runs in degraded mode until each is set."
  value       = sort(keys(local.placeholder_parameters))
}

# ------------------------------------------------------------------------------
# Cost
# ------------------------------------------------------------------------------

output "cost_estimate" {
  description = "On-demand us-east-1 list prices over var.cost_horizon_days. Excludes data transfer and Bedrock tokens."
  value = {
    instance  = format("%s: $%.2f", var.instance_type, local.hourly_instance_cost * 24 * local.credit_days)
    storage   = format("gp3 %d GiB: $%.2f", var.root_volume_gb, var.root_volume_gb * 0.08 * (local.credit_days / 30))
    public_ip = format("1 IPv4 address: $%.2f", 0.005 * 24 * local.credit_days)
    total     = format("~$%.2f of the $%v credit", (local.hourly_instance_cost + 0.005) * 24 * local.credit_days + var.root_volume_gb * 0.08 * (local.credit_days / 30), var.budget_limit_usd)
    note      = "S3, SSM Parameter Store (standard tier) and AWS Budgets are effectively free at this scale. NOT included: Bedrock inference, which is billed per token to this same account and credit -- a full analysis of a medium pull request is a few cents on Sonnet. Stop the instance with `./sandbox.sh stop` when idle; only the EBS volume and the IP keep charging."
  }
}

locals {
  # us-east-1 Linux on-demand, hourly. Only the sizes this stack realistically uses.
  # us-east-1 Linux on-demand, hourly. The flex types are the only free-tier
  # eligible ones with usable memory -- see var.instance_type.
  instance_hourly = {
    "t3.micro"       = 0.0104
    "t3.small"       = 0.0208
    "t4g.small"      = 0.0168
    "c7i-flex.large" = 0.08505
    "m7i-flex.large" = 0.09828
    "t3.medium"      = 0.0416
    "t3.large"       = 0.0832
  }

  hourly_instance_cost = lookup(local.instance_hourly, var.instance_type, 0.0416)

  # The FREE account plan expires 2026-09-21; there is no point pricing beyond it.
  credit_days = var.cost_horizon_days
}

# ------------------------------------------------------------------------------
# What to do next
# ------------------------------------------------------------------------------

output "next_steps" {
  description = "Ordered checklist; the build finishes on the instance after apply returns."
  value       = <<-EOT

    Terraform is done. The instance is still building -- first boot installs
    Docker and Caddy, then builds both images, which takes 20-35 minutes on a
    ${var.instance_type}.

      1. Watch it:            ./sandbox.sh status
      2. When it says ready:  ${local.public_url}

      3. Confirm Bedrock is usable by this account:
           ./sandbox.sh bedrock-check
         If it fails, submit the one-off Anthropic use case form and enable model
         access in the Bedrock console. Until then the LLM degrades to the mock
         provider and everything else still works.

      4. Create the GitHub App -- no values are typed by hand:
           python create-github-app.py --url ${local.public_url} --reload

      5. Install the App on a repository and open a pull request.

    There is no LLM API key to set. Bedrock authenticates with the instance role.

    Cost control: `./sandbox.sh stop` when you are not testing, `./sandbox.sh start` to resume.
    The Elastic IP is retained across a stop, so no GitHub URL changes.
  EOT
}
