# ==============================================================================
# CodeLens AI — sandbox: the whole app on one small EC2 instance.
#
# WHY NOT THE PRODUCTION STACK (../main.tf)?
#   Priced at its own minimum settings it is ~$145 for 27 days -- NAT gateway
#   $29, ALB $15+LCU, RDS $13, ElastiCache $10, four Fargate services ~$64,
#   Secrets Manager $4 -- and it needs a registered domain for ACM. That is the
#   entire credit, spent on a test.
#
# WHAT THIS DOES INSTEAD
#   Runs the repository's own docker-compose.yml on one t3.medium. Postgres,
#   Redis and Qdrant run as containers instead of managed services; Caddy
#   terminates TLS instead of ALB+ACM. Roughly $34 for 27 days.
#
#   The application code is IDENTICAL and no new setting is invented: the compose
#   file already parameterises every host port binding, so binding the data
#   services to loopback is pure configuration.
# ==============================================================================

locals {
  name = "codelens-sandbox"

  # Default: sslip.io resolves 1-2-3-4.sslip.io -> 1.2.3.4 with nothing to
  # register and no DNS to manage, which is what lets Caddy obtain a real
  # certificate for a box that owns nothing but an Elastic IP. The EIP is
  # allocated before the instance precisely so this name exists at render time.
  #
  # Override with var.site_hostname when a certificate MUST be issued -- see that
  # variable's description for why sslip.io cannot promise one.
  sslip_hostname = "${replace(aws_eip.this.public_ip, ".", "-")}.sslip.io"
  hostname       = var.site_hostname != "" ? var.site_hostname : local.sslip_hostname
  public_url     = "https://${local.hostname}"

  ssm_prefix = "/codelens/sandbox"

  # Values Terraform can generate itself.
  generated_parameters = {
    SECRET_KEY             = random_password.secret_key.result
    POSTGRES_PASSWORD      = random_password.postgres.result
    GRAFANA_ADMIN_PASSWORD = random_password.grafana.result
  }

  # Values Terraform CANNOT know at apply time: the GitHub App cannot be created
  # until its webhook URL exists, and that URL is an output of this stack. These
  # are created empty and filled in afterwards by `./sandbox.sh set-secret`.
  placeholder_parameters = {
    GITHUB_APP_ID          = "GitHub App ID (integer, top of the App settings page)"
    GITHUB_APP_PRIVATE_KEY = "PEM contents of the App private key"
    GITHUB_WEBHOOK_SECRET  = "Webhook secret; deliveries are rejected 401 until set"
    GITHUB_CLIENT_ID       = "OAuth client id (Iv23li...)"
    GITHUB_CLIENT_SECRET   = "OAuth client secret"
    GEMINI_API_KEY         = "Only needed if llm_provider is switched to gemini; Bedrock needs no key"
  }

  all_parameter_names = concat(
    [for k in keys(local.generated_parameters) : "${local.ssm_prefix}/${k}"],
    [for k in keys(local.placeholder_parameters) : "${local.ssm_prefix}/${k}"],
  )
}

# ==============================================================================
# Network — a minimal VPC with NO NAT gateway.
#
# The instance sits in a public subnet with an Elastic IP and egresses straight
# through the internet gateway. That is the single biggest saving against the
# production stack: a NAT gateway is $0.045/hr = $29 for 27 days, which would
# roughly double the cost of this whole environment.
# ==============================================================================

resource "aws_vpc" "this" {
  cidr_block           = "10.50.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = local.name }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = local.name }
}

data "aws_availability_zones" "available" {
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.this.id
  cidr_block              = "10.50.1.0/24"
  availability_zone       = data.aws_availability_zones.available.names[0]
  map_public_ip_on_launch = true

  tags = { Name = "${local.name}-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }

  tags = { Name = "${local.name}-public" }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

# ------------------------------------------------------------------------------
# Security group.
#
# Ingress is 80 and 443 ONLY. Postgres, Redis and Qdrant are never exposed: the
# instance binds them to 127.0.0.1 via the *_PORT variables the compose file
# already reads, so even a misconfigured group leaves them unreachable. Two
# independent layers, deliberately.
#
# Port 22 is closed by default -- shell access is SSM Session Manager, which
# needs no inbound rule at all.
# ------------------------------------------------------------------------------

resource "aws_security_group" "instance" {
  name        = "${local.name}-instance"
  description = "CodeLens sandbox: HTTP/HTTPS in, everything out"
  vpc_id      = aws_vpc.this.id

  tags = { Name = "${local.name}-instance" }
}

resource "aws_vpc_security_group_ingress_rule" "http" {
  for_each = toset(var.http_ingress_cidrs)

  security_group_id = aws_security_group.instance.id
  description       = "HTTP; Caddy redirects to HTTPS and answers the ACME http-01 challenge"
  cidr_ipv4         = each.value
  from_port         = 80
  to_port           = 80
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "https" {
  for_each = toset(var.http_ingress_cidrs)

  security_group_id = aws_security_group.instance.id
  description       = "HTTPS; dashboard, API, GitHub webhook deliveries"
  cidr_ipv4         = each.value
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  for_each = toset(var.ssh_ingress_cidrs)

  security_group_id = aws_security_group.instance.id
  description       = "Raw SSH; normally unused because SSM Session Manager is preferred"
  cidr_ipv4         = each.value
  from_port         = 22
  to_port           = 22
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.instance.id
  description       = "git clone, GitHub API, Gemini, container registries, SSM, ACME"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# ==============================================================================
# Elastic IP — allocated separately from the instance.
#
# Two reasons: the hostname must exist before the instance boots, because Caddy
# needs it to request a certificate; and the address survives stop/start, so
# pausing the box to save credit does not invalidate the GitHub App's webhook URL.
# ==============================================================================

resource "aws_eip" "this" {
  domain = "vpc"
  tags   = { Name = local.name }
}

resource "aws_eip_association" "this" {
  instance_id   = aws_instance.this.id
  allocation_id = aws_eip.this.id
}

# ==============================================================================
# Secrets
# ==============================================================================

resource "random_password" "secret_key" {
  length  = 64
  special = false
}

resource "random_password" "postgres" {
  length  = 32
  special = false
}

# Grafana is reachable from the internet at /grafana, so it gets a real password and
# the overlay turns off the anonymous Viewer access the base compose file enables.
resource "random_password" "grafana" {
  length  = 24
  special = false
}

# SecureString parameters on the default aws/ssm key. Standard-tier parameters
# are FREE, which is why this stack uses Parameter Store rather than Secrets
# Manager ($0.40 per secret per month, times eight, on a box that costs $27).
resource "aws_ssm_parameter" "generated" {
  for_each = local.generated_parameters

  name  = "${local.ssm_prefix}/${each.key}"
  type  = "SecureString"
  value = each.value

  tags = { Name = "${local.name}-${lower(each.key)}" }
}

# Created empty so the instance's render script can read every parameter
# uniformly, then filled in by `./sandbox.sh set-secret` once the GitHub App exists.
# ignore_changes is what makes that safe: without it, the next `terraform apply`
# would silently wipe the real values back to empty.
resource "aws_ssm_parameter" "placeholder" {
  for_each = local.placeholder_parameters

  name        = "${local.ssm_prefix}/${each.key}"
  description = each.value
  type        = "SecureString"
  value       = "unset"

  lifecycle {
    ignore_changes = [value]
  }

  tags = { Name = "${local.name}-${lower(each.key)}" }
}

# ==============================================================================
# IAM — what the instance itself is allowed to do.
#
# Nothing beyond: be managed by SSM, read its own source bundle, read its own
# parameters. It cannot create, modify or delete any AWS resource.
# ==============================================================================

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "instance" {
  name               = "${local.name}-instance"
  description        = "CodeLens sandbox instance: SSM managed, reads its own bundle and parameters"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

# Session Manager. This is what replaces an open port 22.
resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "instance" {
  statement {
    sid       = "ReadOwnSourceBundle"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/*"]
  }

  statement {
    sid       = "ListOwnBucket"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.artifacts.arn]
  }

  statement {
    sid = "ReadOwnParameters"

    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
    ]

    resources = [
      "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.ssm_prefix}",
      "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.ssm_prefix}/*",
    ]
  }

  # The whole reason this deployment holds no LLM API key: the application calls
  # Bedrock as this role. InvokeModel only -- the instance cannot list, create,
  # modify or delete anything in Bedrock, and cannot reach any other AWS service.
  statement {
    sid = "InvokeBedrockModels"

    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
    ]

    # Anthropic models are invoked through cross-region inference profiles, which
    # fan out to sibling regions -- so both the profile ARN and the underlying
    # foundation-model ARNs in every region must be allowed, or the call fails with
    # AccessDenied on the region it happened to route to.
    resources = [
      "arn:aws:bedrock:*::foundation-model/*",
      "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/*",
      "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:application-inference-profile/*",
    ]
  }

  # Decrypting SecureStrings needs the aws/ssm key. Scoping by ViaService rather
  # than by key ARN avoids a chicken-and-egg problem: the aws/ssm alias does not
  # exist in a fresh account until the first SecureString is created, which
  # happens in this same apply.
  statement {
    sid       = "DecryptOwnParametersViaSsmOnly"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.aws_region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "instance" {
  name   = "sandbox-runtime"
  role   = aws_iam_role.instance.id
  policy = data.aws_iam_policy_document.instance.json
}

resource "aws_iam_instance_profile" "instance" {
  name = "${local.name}-instance"
  role = aws_iam_role.instance.name
}

# ==============================================================================
# Artifact bucket — how the source and the boot configuration reach the instance.
#
# The repository is ~7 MB of tracked files, far past the 16 KB user_data limit,
# so user_data is only a bootstrap that pulls this bucket. Using S3 rather than
# `git clone` means the instance needs no GitHub credential of any kind, and
# deploys whatever is in the working tree rather than whatever was last pushed.
# ==============================================================================

resource "random_id" "bucket" {
  byte_length = 4
}

resource "aws_s3_bucket" "artifacts" {
  bucket = "${local.name}-${random_id.bucket.hex}"

  # This bucket holds only a source bundle and rendered config, both of which
  # Terraform can recreate. Letting destroy remove it keeps teardown one command.
  force_destroy = true

  tags = { Name = "${local.name}-artifacts" }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# The repository, zipped by ./sandbox.sh package (which runs `git archive`, so .gitignore
# decides what is excluded and .env can never be swept in by accident).
resource "aws_s3_object" "source" {
  bucket = aws_s3_bucket.artifacts.id
  key    = "source.zip"
  source = "${path.module}/${var.source_archive_path}"
  etag   = filemd5("${path.module}/${var.source_archive_path}")

  lifecycle {
    precondition {
      condition     = fileexists("${path.module}/${var.source_archive_path}")
      error_message = "Source bundle not found at ${var.source_archive_path}. Run `./sandbox.sh package` first -- it builds the zip from `git archive`."
    }
  }
}

# ------------------------------------------------------------------------------
# Boot configuration. Rendered here so the instance never has to work out its own
# hostname, and so changing a template is a normal `terraform apply` + redeploy
# rather than an SSH session.
# ------------------------------------------------------------------------------

locals {
  # Compose profiles are additive flags rather than a boolean inside the scripts, so
  # the same rendered command works whether or not observability is enabled.
  compose_profile_flags = var.enable_observability ? "--profile observability" : ""

  bootstrap_files = {
    "setup.sh" = templatefile("${path.module}/templates/setup.sh.tftpl", {
      bucket                = aws_s3_bucket.artifacts.id
      region                = var.aws_region
      hostname              = local.hostname
      compose_profile_flags = local.compose_profile_flags
    })

    "render-env.sh" = templatefile("${path.module}/templates/render-env.sh.tftpl", {
      region     = var.aws_region
      ssm_prefix = local.ssm_prefix
    })

    "redeploy.sh" = templatefile("${path.module}/templates/redeploy.sh.tftpl", {
      bucket                = aws_s3_bucket.artifacts.id
      region                = var.aws_region
      compose_profile_flags = local.compose_profile_flags
    })

    "Caddyfile" = templatefile("${path.module}/templates/Caddyfile.tftpl", {
      hostname = local.hostname
      email    = var.budget_alert_email
    })

    "docker-compose.sandbox.yml" = templatefile("${path.module}/templates/docker-compose.sandbox.yml.tftpl", {
      worker_concurrency    = var.worker_concurrency
      hostname              = local.hostname
      instance_type         = var.instance_type
      compose_profile_flags = local.compose_profile_flags
    })

    "codelens.env.base" = templatefile("${path.module}/templates/codelens.env.tftpl", {
      public_url                    = local.public_url
      aws_region                    = var.aws_region
      llm_provider                  = var.llm_provider
      bedrock_model_id              = var.bedrock_model_id
      llm_cost_per_1k_input         = var.llm_cost_per_1k_input
      llm_cost_per_1k_output        = var.llm_cost_per_1k_output
      embedding_provider            = var.embedding_provider
      bedrock_embedding_model       = var.bedrock_embedding_model
      bedrock_embedding_concurrency = var.bedrock_embedding_concurrency
      embedding_dimension           = var.embedding_dimension
      root_volume_gb                = var.root_volume_gb
    })
  }
}

resource "aws_s3_object" "bootstrap" {
  for_each = local.bootstrap_files

  bucket        = aws_s3_bucket.artifacts.id
  key           = "bootstrap/${each.key}"
  content       = each.value
  content_type  = "text/plain"
  etag          = md5(each.value)
  cache_control = "no-store"
}

# ==============================================================================
# The instance
# ==============================================================================

data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

resource "tls_private_key" "ssh" {
  algorithm = "ED25519"
}

resource "aws_key_pair" "this" {
  key_name   = local.name
  public_key = tls_private_key.ssh.public_key_openssh
}

# Written locally as a fallback path in. Normal access is `./sandbox.sh shell`
# (SSM Session Manager), which needs neither this key nor an open port.
resource "local_sensitive_file" "ssh_key" {
  filename        = "${path.module}/build/${local.name}.pem"
  content         = tls_private_key.ssh.private_key_openssh
  file_permission = "0600"
}

resource "aws_instance" "this" {
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.public.id
  vpc_security_group_ids = [aws_security_group.instance.id]
  iam_instance_profile   = aws_iam_instance_profile.instance.name
  key_name               = aws_key_pair.this.key_name

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true

    tags = { Name = "${local.name}-root" }
  }

  # IMDSv2 only: a plain SSRF in the application cannot read the instance role's
  # credentials, because it would have to issue a PUT to get a token first.
  #
  # The hop limit is 2, NOT the more restrictive 1, and that is load-bearing. Every
  # part of this application runs in a Docker container, and traffic from a container
  # to 169.254.169.254 crosses the bridge — one extra hop. At a limit of 1 the
  # response TTL expires before it gets back, boto3 finds no credentials, and Bedrock
  # silently degrades to MockLLMProvider with nothing obviously wrong.
  #
  # 2 is the standard value for containerised workloads on EC2. It is what lets this
  # deployment hold no LLM API key.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
    instance_metadata_tags      = "disabled"
  }

  user_data = templatefile("${path.module}/templates/user-data.sh.tftpl", {
    bucket = aws_s3_bucket.artifacts.id
    region = var.aws_region
  })

  # Deliberately false. Editing a template should NOT rebuild the box and lose
  # the database; `./sandbox.sh redeploy` re-syncs the bundle and restarts in place.
  user_data_replace_on_change = false

  # The bundle and the boot scripts must exist in S3 before first boot reads them.
  depends_on = [
    aws_s3_object.source,
    aws_s3_object.bootstrap,
    aws_iam_role_policy.instance,
    aws_iam_role_policy_attachment.ssm_core,
  ]

  tags = { Name = local.name }
}

# ==============================================================================
# Cost guardrail.
#
# $139 of credit against a stack that should cost ~$34 leaves a wide margin, and
# the point of this budget is to catch the case where that assumption is wrong --
# a runaway analysis loop pulling data, or a resource left behind after destroy.
# Budgets emails directly, so there is no SNS subscription to confirm.
# ==============================================================================

resource "aws_budgets_budget" "credit" {
  name         = "${local.name}-credit"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # 40% of the credit is already more than this stack should ever spend, so this
  # first alert is the real signal that something is wrong.
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 40
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 75
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  # Forecast, not actual: this one is meant to fire while there is still credit
  # left to react with.
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_alert_email]
  }
}
