# ==============================================================================
# CodeLens AI — input variables.
#
# Everything environment-specific lives here. Nothing in this stack contains an
# account id, a region, a domain, an ARN or a credential — see
# terraform.tfvars.example for the shape of a real invocation.
#
# Float-valued application settings (temperatures, per-token costs, thresholds)
# are declared as STRINGS on purpose: they end up as environment variables, and
# Terraform is free to render a number like 0.0000375 in exponent form, which
# pydantic would still parse but which makes the rendered .env unreadable. A
# `can(tonumber(...))` validation keeps them honest.
# ==============================================================================

# ------------------------------------------------------------------------------
# Naming, region, tagging
# ------------------------------------------------------------------------------

variable "aws_region" {
  description = "AWS region to deploy into. No default: the region is a deliberate choice (data residency, latency to GitHub, and whether your Qdrant Cloud cluster is nearby)."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-gov)?-[a-z]+-[0-9]$", var.aws_region))
    error_message = "aws_region must look like a region code, e.g. us-east-1 or eu-west-2."
  }
}

variable "project" {
  description = "Short name prefixed onto every resource name and used as the ECR namespace."
  type        = string
  default     = "codelens"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.project))
    error_message = "project must be 2-21 lowercase letters, digits or hyphens, starting with a letter."
  }
}

variable "environment" {
  description = "Deployment tier. Also becomes the ENVIRONMENT environment variable the application reads (build-contract section 4)."
  type        = string
  default     = "production"

  validation {
    condition     = contains(["development", "staging", "production"], var.environment)
    error_message = "environment must be development, staging or production."
  }
}

variable "tags" {
  description = "Extra tags merged into the provider default_tags and applied to every resource."
  type        = map(string)
  default     = {}
}

# ------------------------------------------------------------------------------
# Networking
# ------------------------------------------------------------------------------

variable "vpc_cidr" {
  description = "CIDR block for the VPC. A /16 gives room for the /20 subnets this stack carves out."
  type        = string
  default     = "10.40.0.0/16"

  validation {
    condition     = can(cidrnetmask(var.vpc_cidr))
    error_message = "vpc_cidr must be a valid IPv4 CIDR block."
  }
}

variable "availability_zone_count" {
  description = "Number of AZs to spread subnets across. 2 is the minimum an RDS subnet group and an ALB will accept."
  type        = number
  default     = 2

  validation {
    condition     = var.availability_zone_count >= 2 && var.availability_zone_count <= 3
    error_message = "availability_zone_count must be 2 or 3."
  }
}

variable "single_nat_gateway" {
  description = "Route all private egress through one NAT gateway instead of one per AZ. true saves roughly USD 32/month per AZ removed, at the cost of cross-AZ data charges and a single point of failure for outbound traffic."
  type        = bool
  default     = true
}

variable "create_vpc_interface_endpoints" {
  description = "Create interface VPC endpoints for ECR, Secrets Manager and CloudWatch Logs. Each costs about USD 7.20/month per AZ, so at this stack's size it is usually MORE expensive than the NAT data-processing charges it avoids. The free S3 gateway endpoint is always created, because ECR layer downloads go through S3."
  type        = bool
  default     = false
}

variable "ingress_cidrs" {
  description = "CIDR blocks allowed to reach the public load balancer on 80/443."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

# ------------------------------------------------------------------------------
# TLS / DNS / public URL
# ------------------------------------------------------------------------------

variable "domain_name" {
  description = "Public hostname for the dashboard and API, e.g. codelens.example.com. Everything user-facing derives from it: the ACM certificate, FRONTEND_URL, CORS_ORIGINS and GITHUB_OAUTH_REDIRECT_URI."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.domain_name))
    error_message = "domain_name must be a bare hostname such as codelens.example.com (no scheme, no path)."
  }
}

variable "subject_alternative_names" {
  description = "Extra names to put on the ACM certificate. Ignored when acm_certificate_arn is set."
  type        = list(string)
  default     = []
}

variable "acm_certificate_arn" {
  description = "Existing ACM certificate to serve on the HTTPS listener. Leave empty to have Terraform request one and validate it via DNS, which requires route53_zone_id."
  type        = string
  default     = ""
}

variable "route53_zone_id" {
  description = "Hosted zone id that owns domain_name. Required unless acm_certificate_arn is supplied. Find it with: aws route53 list-hosted-zones"
  type        = string
  default     = ""
}

variable "create_dns_records" {
  description = "Create the A alias record pointing domain_name at the load balancer. Set false when DNS lives outside this stack (Cloudflare, an external registrar, a delegated zone)."
  type        = bool
  default     = true
}

variable "ssl_policy" {
  description = "ALB predefined TLS policy for the HTTPS listener."
  type        = string
  default     = "ELBSecurityPolicy-TLS13-1-2-2021-06"
}

variable "alb_idle_timeout_seconds" {
  description = "ALB idle timeout. Must exceed the SSE heartbeat interval on GET /api/v1/jobs/{id}/events, or the load balancer tears down live progress streams. uvicorn's --timeout-keep-alive is derived from this value plus 5s, so the target never closes a connection the ALB still considers usable."
  type        = number
  default     = 120

  validation {
    condition     = var.alb_idle_timeout_seconds >= 75 && var.alb_idle_timeout_seconds <= 4000
    error_message = "alb_idle_timeout_seconds must be between 75 (SSE heartbeat plus margin) and 4000 (the ALB maximum)."
  }
}

variable "enable_deletion_protection" {
  description = "Turn on deletion protection for the load balancer and the RDS instance. Recommended in production; it blocks terraform destroy until you turn it off and apply."
  type        = bool
  default     = false
}

variable "expose_api_docs" {
  description = "Route /docs, /redoc and /openapi.json through the load balancer. The local nginx topology exposes them, so this defaults to parity; set false to keep the schema off the public internet."
  type        = bool
  default     = true
}

variable "metrics_allowed_cidrs" {
  description = "Source CIDRs allowed to reach GET /metrics through the load balancer. Empty (the default) makes the ALB answer 403 for /metrics from everywhere, because the prometheus and grafana compose profiles are local-only and hosted observability goes out over OTLP instead."
  type        = list(string)
  default     = []
}

# ------------------------------------------------------------------------------
# Container images
# ------------------------------------------------------------------------------

variable "image_tag" {
  description = "Tag to deploy from the ECR repositories. `latest` is convenient for a first apply and wrong for anything after it: pin an immutable tag (a commit SHA) so a task restart cannot silently change the running code."
  type        = string
  default     = "latest"
}

variable "api_image" {
  description = "Full image reference for the backend. api, worker, beat and the migration task all run the SAME image and differ only by command. Empty means <ecr backend repo>:<image_tag>. Build it with the REPOSITORY ROOT as context: docker build -f backend/Dockerfile ."
  type        = string
  default     = ""
}

variable "web_image" {
  description = "Full image reference for the dashboard SPA. Empty means <ecr web repo>:<image_tag>. Build it with ./frontend as context and --build-arg VITE_API_URL=/api/v1."
  type        = string
  default     = ""
}

variable "cpu_architecture" {
  description = "Fargate CPU architecture. ARM64 is roughly 20 percent cheaper per vCPU-hour, but the image must be built for it (docker buildx --platform linux/arm64); a mismatch fails at task start with a manifest/platform error."
  type        = string
  default     = "X86_64"

  validation {
    condition     = contains(["X86_64", "ARM64"], var.cpu_architecture)
    error_message = "cpu_architecture must be X86_64 or ARM64."
  }
}

variable "ecr_image_tag_mutability" {
  description = "ECR tag mutability. IMMUTABLE is safer but blocks re-pushing `latest`, so it only works with SHA-tagged images."
  type        = string
  default     = "MUTABLE"

  validation {
    condition     = contains(["MUTABLE", "IMMUTABLE"], var.ecr_image_tag_mutability)
    error_message = "ecr_image_tag_mutability must be MUTABLE or IMMUTABLE."
  }
}

variable "ecr_keep_last_images" {
  description = "How many images to retain per ECR repository before the lifecycle policy expires the oldest."
  type        = number
  default     = 20
}

variable "ecr_force_delete" {
  description = "Allow terraform destroy to delete ECR repositories that still contain images."
  type        = bool
  default     = false
}

# ------------------------------------------------------------------------------
# ECS cluster and service sizing
# ------------------------------------------------------------------------------

variable "container_insights" {
  description = "CloudWatch Container Insights on the ECS cluster. `enabled` bills per metric and per ingested log GB; the application already exports its own Prometheus metrics and structured logs, so this defaults off."
  type        = string
  default     = "disabled"

  validation {
    condition     = contains(["enabled", "disabled"], var.container_insights)
    error_message = "container_insights must be enabled or disabled."
  }
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for every service log group."
  type        = number
  default     = 30
}

variable "enable_execute_command" {
  description = "Allow `aws ecs execute-command` into running tasks (an interactive shell for debugging). Adds an SSM messaging policy to the task role; leave false unless you need it."
  type        = bool
  default     = false
}

variable "api" {
  description = "Sizing for the FastAPI service. cpu/memory are Fargate task units (256 cpu = 0.25 vCPU) and must form a valid Fargate combination. desired_count is only the starting count: after the first apply the target-tracking policy owns it (the service ignores desired_count changes)."
  type = object({
    cpu           = number
    memory        = number
    desired_count = number
    min_capacity  = number
    max_capacity  = number
    cpu_target    = number
  })
  default = {
    cpu           = 512
    memory        = 1024
    desired_count = 2
    min_capacity  = 2
    max_capacity  = 6
    cpu_target    = 60
  }
}

variable "worker" {
  description = "Sizing for the Celery worker service. This is the expensive tier: cloning, parsing, static analysis and embedding all happen here. ephemeral_storage_gib must cover the largest allowed clone plus its git objects (see max_repo_size_mb)."
  type = object({
    cpu                   = number
    memory                = number
    desired_count         = number
    min_capacity          = number
    max_capacity          = number
    cpu_target            = number
    ephemeral_storage_gib = number
    concurrency           = number
    use_fargate_spot      = bool
  })
  default = {
    cpu                   = 1024
    memory                = 2048
    desired_count         = 1
    min_capacity          = 1
    max_capacity          = 4
    cpu_target            = 70
    ephemeral_storage_gib = 40
    concurrency           = 2
    use_fargate_spot      = false
  }

  validation {
    condition     = var.worker.ephemeral_storage_gib >= 21 && var.worker.ephemeral_storage_gib <= 200
    error_message = "worker.ephemeral_storage_gib must be between 21 and 200 (Fargate's configurable range; 20 GiB is the unconfigurable default)."
  }
}

variable "worker_queues" {
  description = "Celery queues this worker service consumes, in -Q order. One service consumes all four, matching docker-compose. To stop a slow full index starving PR reviews, run a second copy of the stack with `analysis,publish` here and `indexing` there (docs/operations.md section 3)."
  type        = string
  default     = "analysis,indexing,publish,default"
}

variable "beat" {
  description = "Sizing for the Celery beat scheduler. It is a SINGLETON: two beats would double-fire codelens.reap_stale_jobs and codelens.cleanup_clones, so it gets no autoscaling, desired_count is pinned to 1, and its deployment stops the old task before starting the new one."
  type = object({
    cpu    = number
    memory = number
  })
  default = {
    cpu    = 256
    memory = 512
  }
}

variable "web" {
  description = "Sizing for the dashboard SPA container (nginx serving the built Vite bundle)."
  type = object({
    cpu           = number
    memory        = number
    desired_count = number
  })
  default = {
    cpu           = 256
    memory        = 512
    desired_count = 2
  }
}

# ------------------------------------------------------------------------------
# Managed PostgreSQL
# ------------------------------------------------------------------------------

variable "postgres_engine_version" {
  description = "RDS PostgreSQL engine version. A major-only value lets RDS pick the current minor, and the provider treats it as a prefix so no perpetual diff appears. Contract section 13 specifies PostgreSQL 16."
  type        = string
  default     = "16"

  validation {
    condition     = can(regex("^16(\\.[0-9]+)?$", var.postgres_engine_version))
    error_message = "postgres_engine_version must be 16 or 16.x — the schema and migrations target PostgreSQL 16."
  }
}

variable "db_instance_class" {
  description = "RDS instance class. db.t4g.micro carries the demo workload; the recursive-CTE graph traversals in RelationshipRepo are the first thing that will want more."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_allocated_storage_gb" {
  description = "Initial gp3 storage in GB. Storage autoscaling is enabled up to db_max_allocated_storage_gb."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage_gb" {
  description = "Upper bound for RDS storage autoscaling. `symbols` and `relationships` are the tables that grow."
  type        = number
  default     = 100
}

variable "db_name" {
  description = "Database name inside the instance. Must match the database in DATABASE_URL."
  type        = string
  default     = "codelens"
}

variable "db_username" {
  description = "Master username, kept alphanumeric so it needs no URL escaping in DATABASE_URL."
  type        = string
  default     = "codelens"

  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{2,31}$", var.db_username))
    error_message = "db_username must be 3-32 lowercase alphanumeric or underscore characters starting with a letter, and must not be an RDS-reserved name such as `admin` or `rdsadmin`."
  }
}

variable "db_multi_az" {
  description = "Run a synchronous standby in a second AZ. Roughly doubles the instance cost and is the right default for real production; false keeps the demo stack cheap."
  type        = bool
  default     = false
}

variable "db_backup_retention_days" {
  description = "Automated backup retention in days. 0 disables backups, which also disables point-in-time recovery."
  type        = number
  default     = 7
}

variable "db_skip_final_snapshot" {
  description = "Skip the final RDS snapshot on destroy. false (the default) leaves a snapshot named <prefix>-final-<random> behind, which is what you want the first time you destroy something by accident. Set true while iterating."
  type        = bool
  default     = false
}

variable "db_performance_insights" {
  description = "Enable RDS Performance Insights. Free at 7 days retention on supported classes, but not supported on every burstable class — apply fails loudly if the chosen class cannot do it."
  type        = bool
  default     = false
}

variable "db_ca_cert_identifier" {
  description = "RDS server certificate authority (for example rds-ca-rsa2048-g1). null keeps whatever CA RDS currently defaults to, which is what psycopg trusts through the system store under sslmode=require."
  type        = string
  default     = null
}

variable "database_pool_size" {
  description = "DATABASE_POOL_SIZE — SQLAlchemy pool size per process. Keep it small: (pool_size + max_overflow) x task count must stay under the instance's max_connections, which on db.t4g.micro is about 112. Over-provisioning this is the most common managed-Postgres outage."
  type        = number
  default     = 5
}

variable "database_max_overflow" {
  description = "DATABASE_MAX_OVERFLOW — extra connections the pool may open beyond database_pool_size under burst."
  type        = number
  default     = 10
}

# ------------------------------------------------------------------------------
# Managed Redis
# ------------------------------------------------------------------------------

variable "redis_engine_version" {
  description = "ElastiCache Redis engine version. Must be 6 or later for in-transit encryption combined with an AUTH token."
  type        = string
  default     = "7.1"
}

variable "redis_node_type" {
  description = "ElastiCache node type. Redis holds job locks, cached installation tokens, the rate-limiter window and the Celery queues — all small. Memory pressure comes from queue backlog, not from stored data."
  type        = string
  default     = "cache.t4g.micro"
}

variable "redis_num_cache_clusters" {
  description = "Nodes in the replication group. 1 = primary only, no failover. 2 or more enables automatic failover and Multi-AZ."
  type        = number
  default     = 1

  validation {
    condition     = var.redis_num_cache_clusters >= 1 && var.redis_num_cache_clusters <= 6
    error_message = "redis_num_cache_clusters must be between 1 and 6."
  }
}

variable "redis_snapshot_retention_days" {
  description = "Daily snapshot retention in days. 0 disables snapshots."
  type        = number
  default     = 1
}

variable "redis_db_indexes" {
  description = "Logical Redis database index per URL. Local dev uses 0/1/2 so a FLUSHDB on the cache cannot drop queued work, and ElastiCache with cluster mode DISABLED keeps the default 16 logical databases. If you move to a provider that exposes only one (smaller Redis Cloud plans, or ElastiCache with cluster mode enabled), set all three to 0 — the application does not care."
  type = object({
    cache          = number
    broker         = number
    result_backend = number
  })
  default = {
    cache          = 0
    broker         = 1
    result_backend = 2
  }
}

# ------------------------------------------------------------------------------
# Qdrant (managed, third party — see README "What this does NOT provision")
# ------------------------------------------------------------------------------

variable "qdrant_url" {
  description = "HTTPS endpoint of your Qdrant Cloud cluster, e.g. https://<cluster-id>.<region>.aws.cloud.qdrant.io:6333. Terraform does not create the cluster: Qdrant Cloud is a third-party SaaS with no AWS-native resource. It does store the API key in Secrets Manager and wire both values into every task."
  type        = string

  validation {
    condition     = can(regex("^https://[a-z0-9.-]+(:[0-9]+)?$", var.qdrant_url))
    error_message = "qdrant_url must be an https:// URL with no path — managed Qdrant is TLS-only (build-contract section 13.1)."
  }
}

variable "qdrant_collection" {
  description = "Qdrant collection holding code-chunk embeddings. A collection's vector width is fixed at creation, so changing embedding_dimension needs a NEW collection name or a recreated collection."
  type        = string
  default     = "codelens_symbols"
}

# ------------------------------------------------------------------------------
# Application settings that map 1:1 onto .env.production.example
# ------------------------------------------------------------------------------

variable "app_name" {
  description = "APP_NAME — OpenAPI title, log field and GitHub check-run name."
  type        = string
  default     = "CodeLens AI"
}

variable "access_token_expire_minutes" {
  description = "ACCESS_TOKEN_EXPIRE_MINUTES. 720 = 12h, tighter than the local 24h default."
  type        = number
  default     = 720
}

variable "jwt_algorithm" {
  description = "ALGORITHM — the JWT signing algorithm used by create_access_token/decode_token."
  type        = string
  default     = "HS256"
}

variable "github_app_id" {
  description = "GITHUB_APP_ID. Leave empty to deploy without GitHub: the install/callback/sync endpoints answer 503 github_not_configured and webhook deliveries are rejected 401, while repositories connected from a public clone URL still index and analyse (build-contract section 15)."
  type        = string
  default     = ""
}

variable "github_client_id" {
  description = "GITHUB_CLIENT_ID — the App's OAuth client id. Not a secret; the matching client secret lives in Secrets Manager."
  type        = string
  default     = ""
}

variable "github_api_url" {
  description = "GITHUB_API_URL. Change only for GitHub Enterprise Server (https://ghe.example.com/api/v3)."
  type        = string
  default     = "https://api.github.com"
}

variable "llm_provider" {
  description = "LLM_PROVIDER: mock | gemini | openai | anthropic. `gemini` is the intended hosted provider. With gemini selected but the API key still at its placeholder, the provider logs a warning and falls back to the deterministic mock for that call rather than failing the analysis (build-contract section 15)."
  type        = string
  default     = "gemini"

  validation {
    condition     = contains(["mock", "gemini", "openai", "anthropic"], var.llm_provider)
    error_message = "llm_provider must be mock, gemini, openai or anthropic. `ollama` is a local-development-only provider: this stack provisions no Ollama service."
  }
}

variable "llm_model" {
  description = "LLM_MODEL — also recorded on pr_analyses.llm_model."
  type        = string
  default     = "gemini-2.0-flash"
}

variable "llm_base_url" {
  description = "LLM_BASE_URL — override the provider base URL (Azure OpenAI, a gateway, a proxy). Empty uses the provider default."
  type        = string
  default     = ""
}

variable "llm_max_tokens" {
  description = "LLM_MAX_TOKENS — the primary per-PR cost lever. Findings are short; do not raise it without measuring."
  type        = number
  default     = 2048
}

variable "llm_temperature" {
  description = "LLM_TEMPERATURE, as a string. Keep it low: findings must be reproducible, not creative."
  type        = string
  default     = "0.1"

  validation {
    condition     = can(tonumber(var.llm_temperature))
    error_message = "llm_temperature must be a numeric string, for example \"0.1\"."
  }
}

variable "llm_timeout_seconds" {
  description = "LLM_TIMEOUT_SECONDS. Tighter than local dev: a slow model must not hold a worker slot."
  type        = number
  default     = 45
}

variable "llm_cost_per_1k_input" {
  description = "LLM_COST_PER_1K_INPUT, as a string. Feeds pr_analyses.llm_cost_usd and the LLM_COST metric. The default is gemini-2.0-flash input pricing; update it when the model or tier changes."
  type        = string
  default     = "0.0000375"

  validation {
    condition     = can(tonumber(var.llm_cost_per_1k_input))
    error_message = "llm_cost_per_1k_input must be a numeric string."
  }
}

variable "llm_cost_per_1k_output" {
  description = "LLM_COST_PER_1K_OUTPUT, as a string. The default is gemini-2.0-flash output pricing."
  type        = string
  default     = "0.00015"

  validation {
    condition     = can(tonumber(var.llm_cost_per_1k_output))
    error_message = "llm_cost_per_1k_output must be a numeric string."
  }
}

variable "gemini_model" {
  description = "GEMINI_MODEL."
  type        = string
  default     = "gemini-2.0-flash"
}

variable "gemini_embedding_model" {
  description = "GEMINI_EMBEDDING_MODEL. text-embedding-004 emits 768 dimensions."
  type        = string
  default     = "text-embedding-004"
}

variable "gemini_base_url" {
  description = "GEMINI_BASE_URL. Override only for a proxy or a regional endpoint."
  type        = string
  default     = "https://generativelanguage.googleapis.com/v1beta"
}

variable "embedding_provider" {
  description = "EMBEDDING_PROVIDER: hash | sentence_transformer | gemini | openai. `hash` needs no network at all and keeps semantic search working with no key."
  type        = string
  default     = "gemini"

  validation {
    condition     = contains(["hash", "sentence_transformer", "gemini", "openai"], var.embedding_provider)
    error_message = "embedding_provider must be hash, sentence_transformer, gemini or openai (`ollama` is local-only here)."
  }
}

variable "embedding_model" {
  description = "EMBEDDING_MODEL."
  type        = string
  default     = "text-embedding-004"
}

variable "embedding_dimension" {
  description = "EMBEDDING_DIMENSION. MUST match the Qdrant collection's vector width, which Qdrant fixes at creation. gemini text-embedding-004 is 768; the local hashing embedder default is 384. QdrantStore.ensure_collection refuses to write on a mismatch instead of corrupting the index."
  type        = number
  default     = 768
}

variable "embedding_batch_size" {
  description = "EMBEDDING_BATCH_SIZE — chunks embedded per request during indexing."
  type        = number
  default     = 64
}

variable "clone_dir" {
  description = "CLONE_DIR. Defaults to the path the backend image actually creates and chowns to uid 10001 (see backend/Dockerfile). .env.production.example suggests /var/lib/codelens/repos, which the non-root container CANNOT create because /var/lib is root-owned; using that path needs a Dockerfile change, so it is not the default here."
  type        = string
  default     = "/tmp/codelens/repos"
}

variable "max_repo_size_mb" {
  description = "MAX_REPO_SIZE_MB — reject a clone once the working tree exceeds this."
  type        = number
  default     = 500
}

variable "max_file_size_kb" {
  description = "MAX_FILE_SIZE_KB — skip parsing any single file larger than this."
  type        = number
  default     = 1024
}

variable "max_files_per_repo" {
  description = "MAX_FILES_PER_REPO — upper bound on files indexed per repository version."
  type        = number
  default     = 20000
}

variable "analysis_timeout_seconds" {
  description = "ANALYSIS_TIMEOUT_SECONDS — the Celery soft time limit for one index or PR analysis."
  type        = number
  default     = 900
}

variable "clone_timeout_seconds" {
  description = "CLONE_TIMEOUT_SECONDS — timeout for the git clone/fetch subprocess."
  type        = number
  default     = 300
}

variable "static_analysis_timeout_seconds" {
  description = "STATIC_ANALYSIS_TIMEOUT_SECONDS — per-tool timeout for the sandboxed ruff/mypy/semgrep/eslint/audit subprocesses."
  type        = number
  default     = 120
}

variable "finding_confidence_threshold" {
  description = "FINDING_CONFIDENCE_THRESHOLD, as a string. Raised above the 0.7 local default: in production a wrong comment costs more trust than a missed one costs value."
  type        = string
  default     = "0.75"

  validation {
    condition     = can(tonumber(var.finding_confidence_threshold))
    error_message = "finding_confidence_threshold must be a numeric string between 0 and 1."
  }
}

variable "max_inline_comments" {
  description = "MAX_INLINE_COMMENTS — hard cap on inline review comments per PR, after dedupe and severity filtering."
  type        = number
  default     = 10
}

variable "min_severity_to_publish" {
  description = "MIN_SEVERITY_TO_PUBLISH — the lowest Severity that may become a PR comment."
  type        = string
  default     = "medium"

  validation {
    condition     = contains(["info", "low", "medium", "high", "critical"], var.min_severity_to_publish)
    error_message = "min_severity_to_publish must be one of info, low, medium, high, critical (app/models/enums.py::Severity)."
  }
}

variable "rate_limit_per_minute" {
  description = "RATE_LIMIT_PER_MINUTE — the Redis fixed-window request budget."
  type        = number
  default     = 60
}

variable "extra_cors_origins" {
  description = "Additional browser origins allowed by CORS_ORIGINS, on top of https://<domain_name>, which is always included. Exact origins only — never \"*\": the API is bearer-authenticated."
  type        = list(string)
  default     = []
}

variable "otel_exporter_otlp_endpoint" {
  description = "OTEL_EXPORTER_OTLP_ENDPOINT — a managed collector (Grafana Cloud, Honeycomb, Datadog OTLP). Empty leaves OTEL_ENABLED=false, which the telemetry layer no-ops cleanly."
  type        = string
  default     = ""
}

variable "log_level" {
  description = "LOG_LEVEL."
  type        = string
  default     = "INFO"

  validation {
    condition     = contains(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], var.log_level)
    error_message = "log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL."
  }
}

variable "vite_api_url" {
  description = "VITE_API_URL. Vite inlines it into the bundle at BUILD time, so setting it here only records intent — you must rebuild the web image for a change to take effect. /api/v1 is correct because the dashboard and the API share one origin behind this load balancer."
  type        = string
  default     = "/api/v1"
}

# ------------------------------------------------------------------------------
# Secrets handling
# ------------------------------------------------------------------------------

variable "secret_recovery_window_days" {
  description = "Secrets Manager recovery window on destroy. AWS blocks reusing a deleted secret's NAME until the window expires, so a destroy/apply cycle inside the window fails with `already scheduled for deletion`. 0 deletes immediately, with no recovery."
  type        = number
  default     = 7

  validation {
    condition     = var.secret_recovery_window_days == 0 || (var.secret_recovery_window_days >= 7 && var.secret_recovery_window_days <= 30)
    error_message = "secret_recovery_window_days must be 0, or between 7 and 30."
  }
}
