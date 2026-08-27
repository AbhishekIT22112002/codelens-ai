# ==============================================================================
# Sandbox variables.
#
# Defaults are chosen for ONE constraint: $139 of AWS credit that expires in 27
# days, serving 1-2 concurrent users. Every default below is the cheapest option
# that still runs the full stack without swapping itself to death. Running cost
# at these defaults is roughly $34 for 27 days -- see README.md for the itemised
# breakdown.
# ==============================================================================

# ------------------------------------------------------------------------------
# Account targeting -- the safety rail
# ------------------------------------------------------------------------------

variable "aws_account_id" {
  description = <<-EOT
    The ONLY account this stack may touch. Enforced by provider
    allowed_account_ids, so a wrong credential aborts the apply.
    913771848281 = personal. 113892880337 = work (anand-admin), never this one.
  EOT
  type        = string
  default     = "913771848281"

  validation {
    condition     = var.aws_account_id != "113892880337"
    error_message = "113892880337 is the work account (anand-admin). This project must never deploy there."
  }

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "aws_account_id must be exactly 12 digits."
  }
}

variable "aws_profile" {
  description = <<-EOT
    Named AWS CLI profile holding the personal account's access key.
    Deliberately NOT "default": the default profile on this machine is the work
    account, and this stack must never silently inherit it.
  EOT
  type        = string
  default     = "codelens-personal"

  validation {
    condition     = var.aws_profile != "default"
    error_message = "Refusing to use the 'default' profile -- on this machine it resolves to the work account."
  }
}

variable "aws_region" {
  description = "Region. us-east-1 is the cheapest for every service used here."
  type        = string
  default     = "us-east-1"
}

# ------------------------------------------------------------------------------
# Instance sizing
# ------------------------------------------------------------------------------

variable "instance_type" {
  description = <<-EOT
    m7i-flex.large = 2 vCPU / 8 GiB, ~$0.098/hr.

    THE FAMILY IS NOT A FREE CHOICE. This account is on the AWS "FREE" account
    plan, which rejects RunInstances for any type that is not free-tier eligible:

      InvalidParameterCombination: The specified instance type is not eligible
      for Free Tier.

    t3.large is NOT on that list and fails at apply. The eligible types, and all
    of them, are: t3.micro, t4g.micro, t3.small, t4g.small (all <= 2 GiB, far too
    small to build these images), c7i-flex.large (4 GiB) and m7i-flex.large
    (8 GiB). So m7i-flex.large is not merely the best choice here, it is the only
    eligible type with enough memory to run every service at once.

    Re-check with:
      aws ec2 describe-instance-types --filters Name=free-tier-eligible,Values=true

    8 GiB is sized so EVERY compose service runs together -- postgres, redis,
    qdrant, api, worker, beat, web, prometheus and grafana -- with the ceilings in
    docker-compose.sandbox.yml summing to ~5.6 GiB and ~1.4 GiB spare.

    "flex" means sustained CPU up to ~40% of the 2 vCPU with bursts above it,
    which suits a box that idles between pull requests and spikes during an
    analysis. There are no CPU credits to exhaust and no surprise surplus charge,
    unlike the t3 family.

    If the account is ever upgraded to a paid plan, m7i.large or c7i.large remove
    the flex ceiling for a little more per hour.
  EOT
  type        = string
  default     = "m7i-flex.large"
}

variable "root_volume_gb" {
  description = <<-EOT
    60 GiB. The backend image is not small: the build installs a venv, plus
    SEPARATE venvs for semgrep and pip-audit (backend/Dockerfile "isolated CLI
    tools" layer). On top of that the worker clones analysed repositories to disk,
    Qdrant stores 1024-wide vectors, and Prometheus keeps 7 days of TSDB.
    gp3 is $0.08/GiB-month, so each extra 10 GiB is $0.72 for 27 days -- far
    cheaper than discovering a full disk mid-test.
  EOT
  type        = number
  default     = 60
}

variable "worker_concurrency" {
  description = <<-EOT
    Celery worker processes. 2 matches the compose default and lets one analysis
    proceed while another is queued, which is what makes a two-person test feel
    responsive. Each process is a full Python interpreter that shells out to ruff
    and mypy, so this trades directly against the worker's memory ceiling.
  EOT
  type        = number
  default     = 2
}

variable "enable_observability" {
  description = <<-EOT
    Start the compose `observability` profile: Prometheus (scraping the api's
    /metrics inside the compose network) and Grafana with the repository's own
    dashboards. Costs ~900 MiB of the instance's 8 GiB.

    Grafana is published at https://<hostname>/grafana with anonymous access
    turned OFF -- the base compose file enables it, which is right for a laptop and
    wrong for something on the internet. Log in as `admin` with the password in
    SSM at /codelens/sandbox/GRAFANA_ADMIN_PASSWORD.
  EOT
  type        = bool
  default     = true
}

# ------------------------------------------------------------------------------
# Access
# ------------------------------------------------------------------------------

variable "ssh_ingress_cidrs" {
  description = <<-EOT
    Who may reach port 22. Defaults to [] -- NO inbound SSH at all, because SSM
    Session Manager (`./sandbox.sh shell`) gives you a shell without opening a port.
    Set to ["<your.ip>/32"] only if you specifically want raw SSH.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = !contains(var.ssh_ingress_cidrs, "0.0.0.0/0")
    error_message = "Refusing to open SSH to the whole internet."
  }
}

variable "http_ingress_cidrs" {
  description = "Who may reach 80/443. Must stay open: GitHub delivers webhooks from a wide range."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

# ------------------------------------------------------------------------------
# Application configuration
# ------------------------------------------------------------------------------

variable "llm_provider" {
  description = <<-EOT
    bedrock | gemini | openai | anthropic | mock.

    bedrock is the default and the reason is credentials, not price: it
    authenticates with SigV4 over the EC2 instance role, so there is NO LLM API key
    anywhere on this box, in Parameter Store, or in Terraform state. Every other
    provider needs a long-lived secret that has to be stored and rotated.

    Bedrock is also billed to this AWS account, so the same credit that pays for
    the instance pays for inference.

    Any provider falls back to MockLLMProvider when it cannot authenticate, so a
    misconfiguration degrades the output rather than failing the pipeline.
  EOT
  type        = string
  default     = "bedrock"

  validation {
    condition     = contains(["bedrock", "gemini", "openai", "anthropic", "mock"], var.llm_provider)
    error_message = "llm_provider must be one of: bedrock, gemini, openai, anthropic, mock."
  }
}

variable "bedrock_model_id" {
  description = <<-EOT
    Bedrock model to call. openai.gpt-oss-120b-1:0 is the default, chosen by
    measurement rather than reputation.

    WHY THIS ONE. Anthropic models on Bedrock are gated behind a one-off "use case
    details" form that asks for a company name and website -- awkward for a personal
    project, and nothing else on Bedrock requires it. Every other family here is
    auto-enabled on first invoke.

    So the auto-enabled candidates were benchmarked on a planted-defect pull request
    (SQL injection; a cache key omitting tenant_id, so a cross-tenant data leak; and
    session.commit() inside a loop with rollback outside, so a partial write):

      openai.gpt-oss-120b-1:0        3/3   12.8s
      nvidia.nemotron-super-3-120b   2/3   13.8s
      qwen.qwen3-coder-next          2/3    6.7s
      qwen.qwen3-next-80b-a3b        2/3    6.7s
      us.amazon.nova-pro-v1:0        2/3    3.8s

    Only gpt-oss-120b caught the tenant cache leak, which is exactly the class of bug
    a reviewer is for -- invisible to a linter and expensive in production. Its two
    additional findings were both real. Latency is not the binding constraint when
    the work happens in a Celery worker behind a webhook.

    Swap for speed with qwen.qwen3-coder-next or us.amazon.nova-pro-v1:0.

    NOTE ON IDS: some models need a cross-region INFERENCE PROFILE id (the "us."
    prefix) and some reject it. Anthropic and Nova require it; gpt-oss, qwen and
    nvidia are invoked by their BARE id and answer ValidationException for the "us."
    form. `./sandbox.sh bedrock-check <id>` settles it either way.
  EOT
  type        = string
  default     = "openai.gpt-oss-120b-1:0"
}

variable "llm_cost_per_1k_input" {
  description = <<-EOT
    Reporting only -- drives the dashboard's cost column and the
    codelens_llm_cost_usd metric. Not billing. Set to the published Bedrock rate
    per 1K input tokens for bedrock_model_id (gpt-oss-120b is far cheaper than
    the Sonnet rate this previously assumed).
  EOT
  type        = string
  default     = "0.00015"
}

variable "llm_cost_per_1k_output" {
  description = "Reporting only. Published Bedrock rate per 1K output tokens."
  type        = string
  default     = "0.0006"
}

variable "embedding_provider" {
  description = <<-EOT
    bedrock uses Titan Text Embeddings V2 through the same keyless instance-role
    path as the LLM, which is why it is the default here.

    "hash" is the dependency-free fallback: no credential, no network, much worse
    retrieval quality. embedding_dimension MUST match whatever is chosen.
  EOT
  type        = string
  default     = "bedrock"
}

variable "bedrock_embedding_model" {
  description = <<-EOT
    amazon.titan-embed-text-v2:0 is 1024-wide and truncatable to 512 or 256, but
    embeds ONE text per request -- BedrockEmbedder fans a batch out concurrently to
    compensate.

    cohere.embed-english-v3 takes up to 96 texts per request and is meaningfully
    faster for indexing a large repository, at a fixed 1024 dimensions.
  EOT
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "bedrock_embedding_concurrency" {
  description = <<-EOT
    Parallel Titan requests per batch. Bounded because unbounded fan-out would trip
    Bedrock's per-account request quota and push the worker past its memory ceiling
    at the same time.
  EOT
  type        = number
  default     = 4
}

variable "embedding_dimension" {
  description = <<-EOT
    MUST match the embedding model: 1024 for Titan v2 and Cohere v3, 768 for Gemini
    text-embedding-004, 384 for the hash fallback.

    A Qdrant collection's width is fixed at creation, so this value is baked into
    the collection NAME (codelens_symbols_<dimension>). Changing it therefore
    creates a new collection instead of corrupting the existing one.
  EOT
  type        = number
  default     = 1024
}

variable "source_archive_path" {
  description = <<-EOT
    Zip of the repository, uploaded to S3 and unpacked on the instance.
    Produced by ./sandbox.sh package (which runs `git archive`), not by Terraform, so that
    packaging stays debuggable and Terraform never has to guess what to exclude.
  EOT
  type        = string
  default     = "build/source.zip"
}

# ------------------------------------------------------------------------------
# Cost guardrails
# ------------------------------------------------------------------------------

variable "budget_limit_usd" {
  description = "Monthly AWS Budgets ceiling. Set to the credit so alerts fire well before it is gone."
  type        = number
  default     = 139
}

variable "budget_alert_email" {
  description = "Where budget alerts go. Budgets emails directly -- no SNS subscription to confirm."
  type        = string
  default     = "abhishek.anand@shipiq.ai"
}

variable "site_hostname" {
  description = <<-EOT
    Public hostname. Empty (the default) derives <elastic-ip>.sslip.io, which
    needs no registration and no DNS records at all.

    CAVEAT, and the reason this is a variable: sslip.io is NOT on the Public
    Suffix List, so Let's Encrypt treats every *.sslip.io name on the internet as
    one registered domain sharing a 50-certificate-per-week limit. Issuance
    usually succeeds, but it can fail through no fault of this stack. Caddy keeps
    retrying and http://<elastic-ip>/ stays served either way.

    For a guaranteed certificate, use a name whose parent IS on the list --
    duckdns.org is free and takes two minutes:
      1. app.duckdns.org -> sign in, claim a subdomain, point it at the EIP
         printed by `terraform output public_ip`
      2. set site_hostname = "yourname.duckdns.org" here
      3. terraform apply && ./sandbox.sh redeploy
    A domain you already own works the same way.
  EOT
  type        = string
  default     = ""
}

variable "cost_horizon_days" {
  description = <<-EOT
    Days to price the cost estimate over. Defaults to 25: this account's FREE plan
    expires 2026-09-21 and `aws freetier get-account-plan-state` reported $136.49
    remaining on 2026-08-27. Pricing past the expiry would be misleading.
  EOT
  type        = number
  default     = 25
}
