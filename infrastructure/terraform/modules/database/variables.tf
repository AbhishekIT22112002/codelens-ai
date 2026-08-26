variable "name_prefix" {
  description = "Identifier and name prefix, e.g. codelens-production."
  type        = string
}

variable "subnet_ids" {
  description = "Private subnet ids for the DB subnet group (at least two AZs)."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups to attach — the one that only admits the application tasks."
  type        = list(string)
}

variable "engine_version" {
  description = "PostgreSQL engine version, 16 or 16.x."
  type        = string
  default     = "16"
}

variable "instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.micro"
}

variable "allocated_storage_gb" {
  description = "Initial gp3 storage in GB."
  type        = number
  default     = 20
}

variable "max_allocated_storage_gb" {
  description = "Ceiling for RDS storage autoscaling."
  type        = number
  default     = 100
}

variable "db_name" {
  description = "Database created inside the instance."
  type        = string
  default     = "codelens"
}

variable "username" {
  description = "Master username."
  type        = string
  default     = "codelens"
}

variable "multi_az" {
  description = "Run a synchronous standby in a second AZ."
  type        = bool
  default     = false
}

variable "backup_retention_days" {
  description = "Automated backup retention in days; 0 disables backups and PITR."
  type        = number
  default     = 7
}

variable "backup_window" {
  description = "Daily backup window in UTC. Must not overlap maintenance_window."
  type        = string
  default     = "03:00-04:00"
}

variable "maintenance_window" {
  description = "Weekly maintenance window in UTC. Must not overlap backup_window."
  type        = string
  default     = "sun:04:30-sun:05:30"
}

variable "performance_insights" {
  description = "Enable Performance Insights (7-day retention, free tier)."
  type        = bool
  default     = false
}

variable "ca_cert_identifier" {
  description = "RDS server CA identifier, or null for the RDS default."
  type        = string
  default     = null
}

variable "log_min_duration_ms" {
  description = "Log statements slower than this many milliseconds. -1 disables."
  type        = number
  default     = 1000
}

variable "deletion_protection" {
  description = "Block deletion until this is turned off and applied."
  type        = bool
  default     = false
}

variable "skip_final_snapshot" {
  description = "Skip the final snapshot on destroy. false (the default) keeps a snapshot named <prefix>-final-<random>, which is what you want the first time you destroy something by accident."
  type        = bool
  default     = false
}

variable "apply_immediately" {
  description = "Apply modifications immediately instead of during the maintenance window. Immediate changes can cause a reboot and a short outage."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Tags applied to every resource in this module."
  type        = map(string)
  default     = {}
}
