output "primary_endpoint" {
  description = "Primary endpoint hostname (cluster mode disabled)."
  value       = aws_elasticache_replication_group.this.primary_endpoint_address
}

output "reader_endpoint" {
  description = "Reader endpoint hostname. Unused by the application — Celery and the rate limiter both need the primary — but useful for read-only inspection."
  value       = aws_elasticache_replication_group.this.reader_endpoint_address
}

output "port" {
  description = "Redis port."
  value       = var.port
}

output "replication_group_id" {
  description = "ElastiCache replication group id."
  value       = aws_elasticache_replication_group.this.id
}

output "cache_url" {
  description = "REDIS_URL — general-purpose Redis: rate limiter, job locks, cached GitHub installation tokens."
  value       = "${local.url_prefix}/${var.db_indexes.cache}${local.url_suffix}"
  sensitive   = true
}

output "broker_url" {
  description = "CELERY_BROKER_URL."
  value       = "${local.url_prefix}/${var.db_indexes.broker}${local.url_suffix}"
  sensitive   = true
}

output "result_backend_url" {
  description = "CELERY_RESULT_BACKEND."
  value       = "${local.url_prefix}/${var.db_indexes.result_backend}${local.url_suffix}"
  sensitive   = true
}

output "auth_token" {
  description = "Generated AUTH token. Already embedded in the three URLs; exposed for redis-cli --tls -a from a bastion."
  value       = random_password.auth.result
  sensitive   = true
}
