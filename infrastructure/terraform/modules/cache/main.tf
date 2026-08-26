# ==============================================================================
# modules/cache — managed Redis (Amazon ElastiCache), TLS + AUTH token.
#
# What the application gets is three `rediss://` URLs. The double-s scheme is the
# whole point: build-contract section 13.1 requires the code to accept
# `rediss://…?ssl_cert_reqs=required` unchanged, and this module emits exactly
# that shape — query string included, nothing rebuilt downstream.
#
# Cluster mode is DISABLED (the module sets `num_cache_clusters`, not
# `num_node_groups`), which keeps Redis's default 16 logical databases available.
# That is what lets the hosted deployment keep the local separation of
# cache = db 0, Celery broker = db 1, Celery results = db 2, so a FLUSHDB on the
# rate limiter cannot drop queued analysis work. Providers that expose a single
# logical database work too: set all three indexes to 0.
#
# `maxmemory-policy = noeviction` mirrors docker-compose and is not cosmetic. The
# default `volatile-lru` would let Redis silently evict queued Celery messages
# under memory pressure, which looks exactly like jobs vanishing.
# ==============================================================================

terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.70"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.6"
    }
  }
}

locals {
  parameter_family = "redis${split(".", var.engine_version)[0]}"
  ha_enabled       = var.num_cache_clusters > 1

  # ElastiCache AUTH is password-only (no ACL username), hence the empty user
  # part. `ssl_cert_reqs=required` tells redis-py and kombu to verify the server
  # certificate; ElastiCache presents a publicly trusted chain, so no custom CA
  # bundle is needed.
  url_prefix = "rediss://:${random_password.auth.result}@${aws_elasticache_replication_group.this.primary_endpoint_address}:${var.port}"
  url_suffix = "?ssl_cert_reqs=required"
}

resource "random_password" "auth" {
  length = 64

  # ElastiCache rejects an AUTH token containing '/', '"' or '@', and the token
  # is embedded in a URL. Alphanumeric satisfies both constraints with no
  # escaping step to get wrong.
  special = false
}

resource "aws_elasticache_subnet_group" "this" {
  name        = var.name_prefix
  description = "CodeLens private subnets"
  subnet_ids  = var.subnet_ids

  tags = merge(var.tags, { Name = var.name_prefix })
}

resource "aws_elasticache_parameter_group" "this" {
  name        = "${var.name_prefix}-redis"
  family      = local.parameter_family
  description = "CodeLens Redis: never evict queued Celery messages"

  parameter {
    name  = "maxmemory-policy"
    value = "noeviction"
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-redis" })
}

resource "aws_elasticache_replication_group" "this" {
  replication_group_id = var.name_prefix
  description          = "CodeLens cache, job locks, rate limiter and Celery broker"

  engine               = "redis"
  engine_version       = var.engine_version
  node_type            = var.node_type
  num_cache_clusters   = var.num_cache_clusters
  parameter_group_name = aws_elasticache_parameter_group.this.name
  port                 = var.port

  subnet_group_name  = aws_elasticache_subnet_group.this.name
  security_group_ids = var.security_group_ids

  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
  auth_token                 = random_password.auth.result
  auth_token_update_strategy = "ROTATE"

  automatic_failover_enabled = local.ha_enabled
  multi_az_enabled           = local.ha_enabled

  auto_minor_version_upgrade = true
  maintenance_window         = var.maintenance_window
  snapshot_retention_limit   = var.snapshot_retention_days
  snapshot_window            = var.snapshot_window
  apply_immediately          = var.apply_immediately

  tags = merge(var.tags, { Name = var.name_prefix })
}
