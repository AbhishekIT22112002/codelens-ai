# ==============================================================================
# CodeLens AI — production infrastructure (AWS).
#
# The claim this stack has to earn is build-contract section 13.1: moving from
# `docker compose up` to production is a CONFIGURATION change and nothing more.
# So every managed service below exists to feed exactly one environment variable
# that the application already reads:
#
#   compose service     this stack                          variable
#   ----------------    ---------------------------------   ----------------------
#   postgres            RDS PostgreSQL 16, rds.force_ssl    DATABASE_URL
#   redis               ElastiCache Redis, TLS + AUTH       REDIS_URL, CELERY_*
#   qdrant              Qdrant Cloud (your cluster)         QDRANT_URL/_API_KEY
#   ollama              Gemini                              LLM_PROVIDER + key
#   api/worker/beat     ECS Fargate services, one image     (all of the above)
#   web                 ECS Fargate service behind the ALB  VITE_API_URL
#   proxy (nginx)       Application Load Balancer + ACM     —
#   prometheus/grafana  not provisioned; OTLP export instead OTEL_*
#
# No Python or TypeScript changes. No new settings field. The whole swap is the
# contents of the environment.
# ==============================================================================

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = merge(
      {
        Project     = var.project
        Environment = var.environment
        ManagedBy   = "terraform"
        Component   = "codelens-ai"
      },
      var.tags,
    )
  }
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

locals {
  name_prefix = "${var.project}-${var.environment}"
  public_url  = "https://${var.domain_name}"

  api_image = var.api_image != "" ? var.api_image : "${aws_ecr_repository.this["backend"].repository_url}:${var.image_tag}"
  web_image = var.web_image != "" ? var.web_image : "${aws_ecr_repository.this["web"].repository_url}:${var.image_tag}"

  # uvicorn must outlive the load balancer's idle timeout. If the target closes an
  # idle keep-alive connection the ALB still believes is usable, the next request
  # on it surfaces to the user as a 502.
  uvicorn_keepalive_seconds = var.alb_idle_timeout_seconds + 5

  # --------------------------------------------------------------------------
  # Plain environment variables. Keys are the EXACT names from
  # .env.production.example, so this map is the one-to-one mapping the contract
  # asks for; the secret half follows in local.secret_env.
  # --------------------------------------------------------------------------
  app_environment = {
    APP_NAME    = var.app_name
    ENVIRONMENT = var.environment

    # Never true here: DEBUG leaks tracebacks and echoes SQL.
    DEBUG                       = "false"
    ACCESS_TOKEN_EXPIRE_MINUTES = tostring(var.access_token_expire_minutes)
    ALGORITHM                   = var.jwt_algorithm

    DATABASE_POOL_SIZE    = tostring(var.database_pool_size)
    DATABASE_MAX_OVERFLOW = tostring(var.database_max_overflow)

    QDRANT_URL        = var.qdrant_url
    QDRANT_COLLECTION = var.qdrant_collection

    GITHUB_APP_ID = var.github_app_id

    # Fargate cannot mount a Secrets Manager secret as a FILE, so the PEM arrives
    # as GITHUB_APP_PRIVATE_KEY instead and this stays empty.
    # Settings.github_private_key_pem accepts either source (build-contract
    # section 4), which is exactly why this deployment needs no code change.
    GITHUB_APP_PRIVATE_KEY_PATH = ""
    GITHUB_CLIENT_ID            = var.github_client_id
    GITHUB_API_URL              = var.github_api_url
    GITHUB_OAUTH_REDIRECT_URI   = "${local.public_url}/api/v1/github/callback"

    LLM_PROVIDER           = var.llm_provider
    LLM_MODEL              = var.llm_model
    LLM_BASE_URL           = var.llm_base_url
    LLM_MAX_TOKENS         = tostring(var.llm_max_tokens)
    LLM_TEMPERATURE        = var.llm_temperature
    LLM_TIMEOUT_SECONDS    = tostring(var.llm_timeout_seconds)
    LLM_COST_PER_1K_INPUT  = var.llm_cost_per_1k_input
    LLM_COST_PER_1K_OUTPUT = var.llm_cost_per_1k_output

    GEMINI_MODEL           = var.gemini_model
    GEMINI_EMBEDDING_MODEL = var.gemini_embedding_model
    GEMINI_BASE_URL        = var.gemini_base_url

    EMBEDDING_PROVIDER   = var.embedding_provider
    EMBEDDING_MODEL      = var.embedding_model
    EMBEDDING_DIMENSION  = tostring(var.embedding_dimension)
    EMBEDDING_BATCH_SIZE = tostring(var.embedding_batch_size)

    CLONE_DIR                       = var.clone_dir
    MAX_REPO_SIZE_MB                = tostring(var.max_repo_size_mb)
    MAX_FILE_SIZE_KB                = tostring(var.max_file_size_kb)
    MAX_FILES_PER_REPO              = tostring(var.max_files_per_repo)
    ANALYSIS_TIMEOUT_SECONDS        = tostring(var.analysis_timeout_seconds)
    CLONE_TIMEOUT_SECONDS           = tostring(var.clone_timeout_seconds)
    STATIC_ANALYSIS_TIMEOUT_SECONDS = tostring(var.static_analysis_timeout_seconds)

    FINDING_CONFIDENCE_THRESHOLD = var.finding_confidence_threshold
    MAX_INLINE_COMMENTS          = tostring(var.max_inline_comments)
    MIN_SEVERITY_TO_PUBLISH      = var.min_severity_to_publish

    RATE_LIMIT_PER_MINUTE = tostring(var.rate_limit_per_minute)

    # Exact origins, JSON-encoded because pydantic parses complex types as JSON.
    # The dashboard's own origin is always present; never "*".
    CORS_ORIGINS = jsonencode(distinct(concat([local.public_url], var.extra_cors_origins)))
    FRONTEND_URL = local.public_url

    OTEL_ENABLED                = var.otel_exporter_otlp_endpoint == "" ? "false" : "true"
    OTEL_EXPORTER_OTLP_ENDPOINT = var.otel_exporter_otlp_endpoint

    # /metrics stays served; the load balancer, not the app, decides who reaches it.
    PROMETHEUS_ENABLED = "true"
    LOG_LEVEL          = var.log_level
    LOG_JSON           = "true"
  }

  # --------------------------------------------------------------------------
  # Secret environment variables. Terraform knows the first five because it
  # created what they point at; the rest you fill in (see modules/secrets).
  # --------------------------------------------------------------------------
  # Non-sensitive: just the names, in one place, so the module's for_each has
  # something safe to iterate and the set cannot drift from the values below.
  derived_secret_names_and_docs = {
    SECRET_KEY            = "JWT signing key and Fernet key material"
    DATABASE_URL          = "psycopg 3 DSN with sslmode=require"
    REDIS_URL             = "rediss:// cache, job locks, rate limiter"
    CELERY_BROKER_URL     = "rediss:// Celery broker"
    CELERY_RESULT_BACKEND = "rediss:// Celery result backend"
  }

  derived_secret_values = {
    SECRET_KEY            = random_password.secret_key.result
    DATABASE_URL          = module.database.sqlalchemy_url
    REDIS_URL             = module.cache.cache_url
    CELERY_BROKER_URL     = module.cache.broker_url
    CELERY_RESULT_BACKEND = module.cache.result_backend_url
  }

  placeholder_secret_descriptions = {
    GITHUB_APP_PRIVATE_KEY = "GitHub App private key, PEM contents. Until set: /github/* answers 503 github_not_configured."
    GITHUB_WEBHOOK_SECRET  = "GitHub App webhook secret. Until set: every delivery is rejected 401 (verification fails closed)."
    GITHUB_CLIENT_SECRET   = "GitHub App OAuth client secret. Until set: the GitHub login flow cannot complete."
    LLM_API_KEY            = "API key for the openai/anthropic providers. Unused when LLM_PROVIDER=gemini."
    GEMINI_API_KEY         = "Google AI Studio key. Until set: the LLM call logs a warning and falls back to MockLLMProvider."
    QDRANT_API_KEY         = "Qdrant Cloud API key. Until set: vector search returns nothing and retrieval degrades to keyword search."
  }

  secret_env = module.secrets.arns_by_env_var
}

# ==============================================================================
# Container registry
#
# Repositories are named per PROJECT, not per environment: the same image is built
# once and promoted, so staging and production share it. That also means a
# `terraform destroy` of one environment would delete a repository the other still
# uses — hence ecr_force_delete defaults to false.
# ==============================================================================

resource "aws_ecr_repository" "this" {
  for_each = toset(["backend", "web"])

  name                 = "${var.project}/${each.value}"
  image_tag_mutability = var.ecr_image_tag_mutability
  force_delete         = var.ecr_force_delete

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = { Name = "${var.project}/${each.value}" }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each = aws_ecr_repository.this

  repository = each.value.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the ${var.ecr_keep_last_images} most recent images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = var.ecr_keep_last_images
      }
      action = { type = "expire" }
    }]
  })
}

# ==============================================================================
# Network
# ==============================================================================

module "network" {
  source = "./modules/network"

  name_prefix                    = local.name_prefix
  vpc_cidr                       = var.vpc_cidr
  availability_zone_count        = var.availability_zone_count
  single_nat_gateway             = var.single_nat_gateway
  create_vpc_interface_endpoints = var.create_vpc_interface_endpoints
  ingress_cidrs                  = var.ingress_cidrs
}

# ==============================================================================
# Managed data services
# ==============================================================================

module "database" {
  source = "./modules/database"

  name_prefix              = local.name_prefix
  subnet_ids               = module.network.private_subnet_ids
  security_group_ids       = [module.network.database_security_group_id]
  engine_version           = var.postgres_engine_version
  instance_class           = var.db_instance_class
  allocated_storage_gb     = var.db_allocated_storage_gb
  max_allocated_storage_gb = var.db_max_allocated_storage_gb
  db_name                  = var.db_name
  username                 = var.db_username
  multi_az                 = var.db_multi_az
  backup_retention_days    = var.db_backup_retention_days
  performance_insights     = var.db_performance_insights
  ca_cert_identifier       = var.db_ca_cert_identifier
  deletion_protection      = var.enable_deletion_protection
  skip_final_snapshot      = var.db_skip_final_snapshot
}

module "cache" {
  source = "./modules/cache"

  name_prefix             = local.name_prefix
  subnet_ids              = module.network.private_subnet_ids
  security_group_ids      = [module.network.cache_security_group_id]
  engine_version          = var.redis_engine_version
  node_type               = var.redis_node_type
  num_cache_clusters      = var.redis_num_cache_clusters
  snapshot_retention_days = var.redis_snapshot_retention_days
  db_indexes              = var.redis_db_indexes
}

# ==============================================================================
# Secrets
#
# SECRET_KEY signs every JWT and derives the Fernet key used for encrypted
# columns. Generating it here means it is a real, usable value on the first apply
# instead of a placeholder — and that it lives in Terraform state, which is why
# versions.tf insists on an encrypted remote backend. Rotating it invalidates all
# sessions and makes previously encrypted secrets unreadable.
# ==============================================================================

resource "random_password" "secret_key" {
  length  = 64
  special = false
}

module "secrets" {
  source = "./modules/secrets"

  name_prefix = local.name_prefix

  # Names and values travel separately: `for_each` inside the module iterates the
  # names, which must not be sensitive, while the values are marked sensitive.
  derived_secret_names  = keys(local.derived_secret_names_and_docs)
  derived_secret_values = local.derived_secret_values

  placeholder_secrets     = local.placeholder_secret_descriptions
  recovery_window_in_days = var.secret_recovery_window_days
}

# ==============================================================================
# Edge: load balancer, TLS, routing
# ==============================================================================

module "loadbalancer" {
  source = "./modules/loadbalancer"

  name_prefix                = local.name_prefix
  vpc_id                     = module.network.vpc_id
  subnet_ids                 = module.network.public_subnet_ids
  security_group_ids         = [module.network.alb_security_group_id]
  domain_name                = var.domain_name
  subject_alternative_names  = var.subject_alternative_names
  acm_certificate_arn        = var.acm_certificate_arn
  route53_zone_id            = var.route53_zone_id
  create_dns_records         = var.create_dns_records
  ssl_policy                 = var.ssl_policy
  idle_timeout_seconds       = var.alb_idle_timeout_seconds
  enable_deletion_protection = var.enable_deletion_protection
  expose_api_docs            = var.expose_api_docs
  metrics_allowed_cidrs      = var.metrics_allowed_cidrs
}

# ==============================================================================
# IAM
# ==============================================================================

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    sid     = "AllowEcsTasksToAssume"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    # Confused-deputy guard: only this account's tasks may assume these roles.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "task_execution" {
  name               = "${local.name_prefix}-task-execution"
  description        = "Pulls images from ECR, reads Secrets Manager, writes CloudWatch Logs"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "task_execution_managed" {
  role       = aws_iam_role.task_execution.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "read_secrets" {
  statement {
    sid       = "ReadCodeLensSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = module.secrets.all_arns
  }
}

resource "aws_iam_role_policy" "task_execution_secrets" {
  name   = "read-secrets"
  role   = aws_iam_role.task_execution.id
  policy = data.aws_iam_policy_document.read_secrets.json
}

# The identity the application itself runs as. CodeLens talks to PostgreSQL,
# Redis, GitHub, the LLM provider and Qdrant — none of which are AWS APIs — so
# this role deliberately grants nothing beyond optional ECS Exec.
resource "aws_iam_role" "task" {
  name               = "${local.name_prefix}-task"
  description        = "Runtime identity for the CodeLens containers"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "execute_command" {
  count = var.enable_execute_command ? 1 : 0

  statement {
    sid = "AllowEcsExec"

    actions = [
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]

    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "task_execute_command" {
  count = var.enable_execute_command ? 1 : 0

  name   = "ecs-exec"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.execute_command[0].json
}

# ==============================================================================
# ECS cluster
# ==============================================================================

resource "aws_ecs_cluster" "this" {
  name = local.name_prefix

  setting {
    name  = "containerInsights"
    value = var.container_insights
  }
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

# ==============================================================================
# Services
#
# api, worker, beat and migrate run the SAME image and differ only by command —
# the same arrangement docker-compose.yml uses. ECS does NOT monitor a Docker
# HEALTHCHECK baked into an image, only the one declared in the container
# definition, so worker/beat need no equivalent of compose's
# `healthcheck: disable: true`; they simply declare none.
# ==============================================================================

module "api" {
  source = "./modules/ecs_service"

  name         = "api"
  name_prefix  = local.name_prefix
  aws_region   = var.aws_region
  cluster_arn  = aws_ecs_cluster.this.arn
  cluster_name = aws_ecs_cluster.this.name

  image = local.api_image

  command = [
    "uvicorn", "app.main:app",
    "--host", "0.0.0.0",
    "--port", "8000",
    "--proxy-headers",
    "--forwarded-allow-ips", "*",
    "--timeout-keep-alive", tostring(local.uvicorn_keepalive_seconds),
  ]

  cpu              = var.api.cpu
  memory           = var.api.memory
  cpu_architecture = var.cpu_architecture

  execution_role_arn = aws_iam_role.task_execution.arn
  task_role_arn      = aws_iam_role.task.arn

  environment = local.app_environment
  secrets     = local.secret_env

  container_port = 8000

  # curl is installed in the runtime stage of backend/Dockerfile for exactly this.
  health_check_command = ["CMD-SHELL", "curl -fsS http://127.0.0.1:8000/health || exit 1"]

  log_retention_days = var.log_retention_days
  subnet_ids         = module.network.private_subnet_ids
  security_group_ids = [module.network.app_security_group_id]

  desired_count    = var.api.desired_count
  target_group_arn = module.loadbalancer.api_target_group_arn

  autoscaling = {
    min_capacity       = var.api.min_capacity
    max_capacity       = var.api.max_capacity
    cpu_target         = var.api.cpu_target
    scale_in_cooldown  = 300
    scale_out_cooldown = 60
  }

  enable_execute_command = var.enable_execute_command

  # Two orderings the resource graph cannot infer on its own: an ECS service
  # cannot register into a target group that is not yet attached to a listener,
  # and it cannot use a capacity provider not yet associated with the cluster.
  depends_on = [module.loadbalancer, aws_ecs_cluster_capacity_providers.this]
}

module "worker" {
  source = "./modules/ecs_service"

  name         = "worker"
  name_prefix  = local.name_prefix
  aws_region   = var.aws_region
  cluster_arn  = aws_ecs_cluster.this.arn
  cluster_name = aws_ecs_cluster.this.name

  image = local.api_image

  command = [
    "celery", "-A", "app.core.celery_app.celery_app", "worker",
    "-Q", var.worker_queues,
    "--concurrency=${var.worker.concurrency}",
    "-l", "info",
  ]

  cpu                   = var.worker.cpu
  memory                = var.worker.memory
  ephemeral_storage_gib = var.worker.ephemeral_storage_gib
  cpu_architecture      = var.cpu_architecture

  execution_role_arn = aws_iam_role.task_execution.arn
  task_role_arn      = aws_iam_role.task.arn

  environment = local.app_environment
  secrets     = local.secret_env

  log_retention_days = var.log_retention_days
  subnet_ids         = module.network.private_subnet_ids
  security_group_ids = [module.network.app_security_group_id]

  desired_count = var.worker.desired_count

  # The Fargate maximum. A worker draining a long analysis needs every second of
  # it; anything it cannot finish is re-queued by codelens.reap_stale_jobs once
  # the Redis job lock expires.
  stop_timeout_seconds = 120

  use_fargate_spot = var.worker.use_fargate_spot

  autoscaling = {
    min_capacity       = var.worker.min_capacity
    max_capacity       = var.worker.max_capacity
    cpu_target         = var.worker.cpu_target
    scale_in_cooldown  = 600
    scale_out_cooldown = 120
  }

  enable_execute_command = var.enable_execute_command

  depends_on = [aws_ecs_cluster_capacity_providers.this]
}

module "beat" {
  source = "./modules/ecs_service"

  name         = "beat"
  name_prefix  = local.name_prefix
  aws_region   = var.aws_region
  cluster_arn  = aws_ecs_cluster.this.arn
  cluster_name = aws_ecs_cluster.this.name

  image   = local.api_image
  command = ["celery", "-A", "app.core.celery_app.celery_app", "beat", "-l", "info"]

  cpu              = var.beat.cpu
  memory           = var.beat.memory
  cpu_architecture = var.cpu_architecture

  execution_role_arn = aws_iam_role.task_execution.arn
  task_role_arn      = aws_iam_role.task.arn

  environment = local.app_environment
  secrets     = local.secret_env

  log_retention_days = var.log_retention_days
  subnet_ids         = module.network.private_subnet_ids
  security_group_ids = [module.network.app_security_group_id]

  desired_count = 1

  # Singleton. 0/100 makes ECS stop the old task BEFORE starting the new one, so a
  # deployment can never briefly run two schedulers and double-fire
  # codelens.reap_stale_jobs and codelens.cleanup_clones. The price is a gap of a
  # few seconds with no scheduler, which is harmless: beat only enqueues, and both
  # periodic tasks are idempotent.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  # No autoscaling, ever: see above.
  autoscaling = null

  enable_execute_command = var.enable_execute_command

  depends_on = [aws_ecs_cluster_capacity_providers.this]
}

module "web" {
  source = "./modules/ecs_service"

  name         = "web"
  name_prefix  = local.name_prefix
  aws_region   = var.aws_region
  cluster_arn  = aws_ecs_cluster.this.arn
  cluster_name = aws_ecs_cluster.this.name

  image = local.web_image

  # nginx as baked into frontend/Dockerfile's runtime stage.
  command = ["nginx", "-g", "daemon off;"]

  cpu              = var.web.cpu
  memory           = var.web.memory
  cpu_architecture = var.cpu_architecture

  execution_role_arn = aws_iam_role.task_execution.arn
  task_role_arn      = aws_iam_role.task.arn

  # Deliberately empty. The SPA is static files; VITE_API_URL was inlined at build
  # time. Handing this container the application's secrets would widen the blast
  # radius of a compromise for no benefit.
  environment = {}
  secrets     = {}

  container_port       = 80
  health_check_command = ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1/healthz || exit 1"]

  log_retention_days = var.log_retention_days
  subnet_ids         = module.network.private_subnet_ids
  security_group_ids = [module.network.app_security_group_id]

  desired_count    = var.web.desired_count
  target_group_arn = module.loadbalancer.web_target_group_arn

  autoscaling = null

  enable_execute_command = var.enable_execute_command

  depends_on = [module.loadbalancer, aws_ecs_cluster_capacity_providers.this]
}

# ------------------------------------------------------------------------------
# One-shot Alembic migration task.
#
# Registered, never run by Terraform. Run it yourself before each deploy:
#
#   aws ecs run-task \
#     --cluster <ecs_cluster_name> \
#     --task-definition <migrate_task_definition_family> \
#     --launch-type FARGATE \
#     --network-configuration "awsvpcConfiguration={subnets=[<private subnets>],\
# securityGroups=[<app sg>],assignPublicIp=DISABLED}"
#
# The outputs print this command filled in. Compose gets away with
# `alembic upgrade head && uvicorn ...` in the api command because it runs one
# api container; here the api runs two or more, and they would race.
# ------------------------------------------------------------------------------
module "migrate" {
  source = "./modules/ecs_service"

  name         = "migrate"
  name_prefix  = local.name_prefix
  aws_region   = var.aws_region
  cluster_arn  = aws_ecs_cluster.this.arn
  cluster_name = aws_ecs_cluster.this.name

  image   = local.api_image
  command = ["alembic", "upgrade", "head"]

  # WORKDIR in the image is /app/backend, so alembic.ini resolves with no -c flag.
  cpu              = 512
  memory           = 1024
  cpu_architecture = var.cpu_architecture

  execution_role_arn = aws_iam_role.task_execution.arn
  task_role_arn      = aws_iam_role.task.arn

  environment = local.app_environment
  secrets     = local.secret_env

  log_retention_days = var.log_retention_days
  subnet_ids         = module.network.private_subnet_ids
  security_group_ids = [module.network.app_security_group_id]

  create_service = false
}
