variable "name_prefix" {
  description = "Replication group id and name prefix, e.g. codelens-production. Max 40 characters, lowercase, no consecutive hyphens."
  type        = string
}

variable "subnet_ids" {
  description = "Private subnet ids for the cache subnet group."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups to attach — the one that only admits the application tasks."
  type        = list(string)
}

variable "engine_version" {
  description = "Redis engine version. 6 or later is required for in-transit encryption combined with an AUTH token."
  type        = string
  default     = "7.1"
}

variable "node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.micro"
}

variable "num_cache_clusters" {
  description = "Nodes in the replication group. More than 1 turns on automatic failover and Multi-AZ."
  type        = number
  default     = 1
}

variable "port" {
  description = "Redis port."
  type        = number
  default     = 6379
}

variable "db_indexes" {
  description = "Logical database index for each of the three URLs the application reads."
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

variable "maintenance_window" {
  description = "Weekly maintenance window in UTC. Must not overlap snapshot_window."
  type        = string
  default     = "sun:06:00-sun:07:00"
}

variable "snapshot_retention_days" {
  description = "Daily snapshot retention. 0 disables snapshots."
  type        = number
  default     = 1
}

variable "snapshot_window" {
  description = "Daily snapshot window in UTC. Must not overlap maintenance_window."
  type        = string
  default     = "05:00-06:00"
}

variable "apply_immediately" {
  description = "Apply modifications immediately instead of during the maintenance window."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Tags applied to every resource in this module."
  type        = map(string)
  default     = {}
}
