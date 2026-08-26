# ==============================================================================
# Outputs.
#
# The contract for this file: every environment variable in
# .env.production.example is accounted for exactly once, either as a value
# (`app_environment`, and the sensitive connection strings) or as the name of the
# Secrets Manager secret that holds it (`secret_names`). `production_env_file`
# renders the whole thing in the same order as the template, so you can diff the
# two and see that nothing was dropped.
#
# The running tasks do NOT read that rendered file — ECS injects `environment` and
# `secrets` from the task definition. It exists so the mapping is auditable, and
# so you can run the same configuration locally against the managed services.
# ==============================================================================

locals {
  # Same order as .env.production.example, so a diff between the two is readable.
  env_file_order = [
    "APP_NAME",
    "ENVIRONMENT",
    "DEBUG",
    "SECRET_KEY",
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "ALGORITHM",
    "DATABASE_URL",
    "DATABASE_POOL_SIZE",
    "DATABASE_MAX_OVERFLOW",
    "REDIS_URL",
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "QDRANT_URL",
    "QDRANT_API_KEY",
    "QDRANT_COLLECTION",
    "GITHUB_APP_ID",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_PATH",
    "GITHUB_WEBHOOK_SECRET",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "GITHUB_API_URL",
    "GITHUB_OAUTH_REDIRECT_URI",
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MAX_TOKENS",
    "LLM_TEMPERATURE",
    "LLM_TIMEOUT_SECONDS",
    "LLM_COST_PER_1K_INPUT",
    "LLM_COST_PER_1K_OUTPUT",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "GEMINI_EMBEDDING_MODEL",
    "GEMINI_BASE_URL",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_DIMENSION",
    "EMBEDDING_BATCH_SIZE",
    "CLONE_DIR",
    "MAX_REPO_SIZE_MB",
    "MAX_FILE_SIZE_KB",
    "MAX_FILES_PER_REPO",
    "ANALYSIS_TIMEOUT_SECONDS",
    "CLONE_TIMEOUT_SECONDS",
    "STATIC_ANALYSIS_TIMEOUT_SECONDS",
    "FINDING_CONFIDENCE_THRESHOLD",
    "MAX_INLINE_COMMENTS",
    "MIN_SEVERITY_TO_PUBLISH",
    "RATE_LIMIT_PER_MINUTE",
    "CORS_ORIGINS",
    "FRONTEND_URL",
    "OTEL_ENABLED",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "PROMETHEUS_ENABLED",
    "LOG_LEVEL",
    "LOG_JSON",
    "VITE_API_URL",
  ]

  env_file_values = merge(
    local.app_environment,
    local.derived_secret_values,
    # Build-time only: Vite inlines it, so it never reaches a running container.
    { VITE_API_URL = var.vite_api_url },
    # Third-party credentials are not in Terraform state; point at the secret instead.
    {
      for env_var, secret_name in module.secrets.placeholder_secret_names :
      env_var => "<read from AWS Secrets Manager: ${secret_name}>"
    },
  )

  rendered_env_file = join("\n", [
    for key in local.env_file_order : "${key}=${lookup(local.env_file_values, key, "")}"
  ])
}

# ------------------------------------------------------------------------------
# Where things are
# ------------------------------------------------------------------------------

output "public_url" {
  description = "Public base URL. The dashboard, the API and the OAuth callback all live behind it."
  value       = module.loadbalancer.url
}

output "alb_dns_name" {
  description = "Load balancer hostname. CNAME your domain here when create_dns_records = false."
  value       = module.loadbalancer.dns_name
}

output "certificate_arn" {
  description = "ACM certificate on the HTTPS listener."
  value       = module.loadbalancer.certificate_arn
}

output "vpc_id" {
  description = "VPC id."
  value       = module.network.vpc_id
}

output "private_subnet_ids" {
  description = "Private subnets — pass these to `aws ecs run-task`."
  value       = module.network.private_subnet_ids
}

output "app_security_group_id" {
  description = "Security group for application tasks — pass this to `aws ecs run-task`."
  value       = module.network.app_security_group_id
}

output "ecs_cluster_name" {
  description = "ECS cluster name."
  value       = aws_ecs_cluster.this.name
}

output "ecr_repository_urls" {
  description = "Push targets for the two images. backend is built from the REPOSITORY ROOT with -f backend/Dockerfile; web is built from ./frontend."
  value       = { for key, repo in aws_ecr_repository.this : key => repo.repository_url }
}

output "service_names" {
  description = "ECS service names, for `aws ecs update-service --force-new-deployment`."
  value = {
    api    = module.api.service_name
    worker = module.worker.service_name
    beat   = module.beat.service_name
    web    = module.web.service_name
  }
}

output "log_groups" {
  description = "CloudWatch log group per service. `aws logs tail <group> --follow` is the production equivalent of `make logs`."
  value = {
    api     = module.api.log_group_name
    worker  = module.worker.log_group_name
    beat    = module.beat.log_group_name
    web     = module.web.log_group_name
    migrate = module.migrate.log_group_name
  }
}

output "migrate_task_definition_family" {
  description = "Task definition family for the one-shot `alembic upgrade head` run."
  value       = module.migrate.task_definition_family
}

output "run_migrations_command" {
  description = "Copy-paste command that applies the Alembic migrations. Run it after every deploy that adds a revision, BEFORE rolling the api service."
  value = join(" ", [
    "aws ecs run-task",
    "--cluster ${aws_ecs_cluster.this.name}",
    "--task-definition ${module.migrate.task_definition_family}",
    "--launch-type FARGATE",
    "--region ${var.aws_region}",
    "--network-configuration 'awsvpcConfiguration={subnets=[${join(",", module.network.private_subnet_ids)}],securityGroups=[${module.network.app_security_group_id}],assignPublicIp=DISABLED}'",
  ])
}

# ------------------------------------------------------------------------------
# Data services
# ------------------------------------------------------------------------------

output "database_endpoint" {
  description = "RDS hostname. Not publicly reachable: the security group admits only the application tasks."
  value       = module.database.address
}

output "redis_primary_endpoint" {
  description = "ElastiCache primary endpoint. Not publicly reachable."
  value       = module.cache.primary_endpoint
}

output "qdrant_url" {
  description = "Qdrant endpoint this deployment was pointed at. Terraform did not create the cluster (see the README)."
  value       = var.qdrant_url
}

# ------------------------------------------------------------------------------
# The environment, mapped 1:1 onto .env.production.example
# ------------------------------------------------------------------------------

output "app_environment" {
  description = "Every NON-secret environment variable injected into the api, worker, beat and migrate containers, keyed exactly as in .env.production.example."
  value       = local.app_environment
}

output "secret_names" {
  description = "Environment variable name to Secrets Manager secret NAME. This is the --secret-id for `aws secretsmanager put-secret-value` and `get-secret-value`."
  value       = module.secrets.names_by_env_var
}

output "secret_arns" {
  description = "Environment variable name to Secrets Manager ARN, exactly as the ECS container definitions consume it."
  value       = module.secrets.arns_by_env_var
}

output "secrets_awaiting_a_real_value" {
  description = "Secrets Terraform created holding the literal string REPLACE_ME. Each one degrades a specific feature until you fill it in — the README's table says which. Terraform will never overwrite your value once you set it."
  value       = module.secrets.placeholder_secret_names
}

output "database_url" {
  description = "DATABASE_URL. psycopg 3 driver, TLS required, query string handed to the driver intact."
  value       = module.database.sqlalchemy_url
  sensitive   = true
}

output "redis_url" {
  description = "REDIS_URL — rediss:// with ssl_cert_reqs=required preserved."
  value       = module.cache.cache_url
  sensitive   = true
}

output "celery_broker_url" {
  description = "CELERY_BROKER_URL."
  value       = module.cache.broker_url
  sensitive   = true
}

output "celery_result_backend" {
  description = "CELERY_RESULT_BACKEND."
  value       = module.cache.result_backend_url
  sensitive   = true
}

output "secret_key" {
  description = "SECRET_KEY. Signs every JWT and derives the Fernet key for encrypted columns; rotating it invalidates all sessions."
  value       = random_password.secret_key.result
  sensitive   = true
}

output "production_env_file" {
  description = "The whole environment rendered in .env.production.example order, for auditing the mapping or for running the same configuration from a laptop against the managed services. Read it with: terraform output -raw production_env_file"
  value       = local.rendered_env_file
  sensitive   = true
}
