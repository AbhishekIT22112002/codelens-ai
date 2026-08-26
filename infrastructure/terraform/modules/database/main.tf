# ==============================================================================
# modules/database — managed PostgreSQL 16 (Amazon RDS), TLS required.
#
# The application never learns it moved: it still receives one DATABASE_URL, in
# the same `postgresql+psycopg://` form docker-compose hands it, with
# `?sslmode=require` appended. Build-contract section 13.1 forbids stripping or
# rewriting that query string, and nothing here does — the DSN is assembled once,
# stored in Secrets Manager, and injected verbatim.
#
# TLS is enforced on the SERVER, not just requested by the client: the parameter
# group sets `rds.force_ssl = 1`, so a plaintext connection is refused even if
# some future caller forgets `sslmode`.
#
# The master password is generated here with `random_password`, which means it
# lives in Terraform state — hence the encrypted-remote-backend instructions in
# versions.tf. The alternative, `manage_master_user_password = true`, keeps the
# password entirely inside an RDS-managed Secrets Manager secret, but then this
# module has to read that secret back to assemble the DSN, which trades one
# exposure for a read-after-create dependency. State encryption is the simpler
# honest answer at this size.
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
  major_version    = split(".", var.engine_version)[0]
  parameter_family = "postgres${local.major_version}"
}

resource "random_password" "master" {
  length = 32

  # Alphanumeric only, deliberately: the password goes straight into a URL, and
  # an unescaped '@' or '/' would silently split the DSN. No percent-encoding
  # step means no percent-encoding bug.
  special = false
}

resource "random_id" "final_snapshot" {
  byte_length = 4
}

resource "aws_db_subnet_group" "this" {
  name        = var.name_prefix
  description = "CodeLens private subnets"
  subnet_ids  = var.subnet_ids

  tags = merge(var.tags, { Name = var.name_prefix })
}

resource "aws_db_parameter_group" "this" {
  name_prefix = "${var.name_prefix}-"
  family      = local.parameter_family
  description = "CodeLens PostgreSQL ${local.major_version}: TLS required, slow queries logged"

  # Static parameter: it needs a reboot to take effect, which for a fresh
  # instance means it is active from first boot.
  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot"
  }

  # The recursive-CTE graph traversals are the queries that will get slow first.
  parameter {
    name         = "log_min_duration_statement"
    value        = tostring(var.log_min_duration_ms)
    apply_method = "immediate"
  }

  tags = merge(var.tags, { Name = var.name_prefix })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_db_instance" "this" {
  identifier = var.name_prefix

  engine         = "postgres"
  engine_version = var.engine_version
  instance_class = var.instance_class

  allocated_storage     = var.allocated_storage_gb
  max_allocated_storage = var.max_allocated_storage_gb
  storage_type          = "gp3"
  storage_encrypted     = true

  db_name  = var.db_name
  username = var.username
  password = random_password.master.result
  port     = 5432

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = var.security_group_ids
  parameter_group_name   = aws_db_parameter_group.this.name
  publicly_accessible    = false
  ca_cert_identifier     = var.ca_cert_identifier

  multi_az                   = var.multi_az
  backup_retention_period    = var.backup_retention_days
  backup_window              = var.backup_window
  maintenance_window         = var.maintenance_window
  auto_minor_version_upgrade = true
  copy_tags_to_snapshot      = true

  performance_insights_enabled          = var.performance_insights
  performance_insights_retention_period = var.performance_insights ? 7 : null

  enabled_cloudwatch_logs_exports = ["postgresql", "upgrade"]

  deletion_protection       = var.deletion_protection
  skip_final_snapshot       = var.skip_final_snapshot
  final_snapshot_identifier = var.skip_final_snapshot ? null : "${var.name_prefix}-final-${random_id.final_snapshot.hex}"

  apply_immediately = var.apply_immediately

  tags = merge(var.tags, { Name = var.name_prefix })
}
