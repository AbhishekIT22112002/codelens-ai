variable "name" {
  description = "Service name suffix and container name: api, worker, beat, web or migrate."
  type        = string
}

variable "name_prefix" {
  description = "Stack-wide prefix, e.g. codelens-production."
  type        = string
}

variable "aws_region" {
  description = "Region, needed for the awslogs driver configuration."
  type        = string
}

variable "cluster_arn" {
  description = "ECS cluster ARN. Unused when create_service is false."
  type        = string
}

variable "cluster_name" {
  description = "ECS cluster name, used to build the Application Auto Scaling resource id."
  type        = string
}

variable "image" {
  description = "Container image reference."
  type        = string
}

variable "command" {
  description = "Container command. The image entrypoint is tini, so this is the argv it execs."
  type        = list(string)
}

variable "cpu" {
  description = "Task CPU units (256 = 0.25 vCPU)."
  type        = number
}

variable "memory" {
  description = "Task memory in MiB. Must be a valid pairing with cpu for Fargate."
  type        = number
}

variable "ephemeral_storage_gib" {
  description = "Task ephemeral storage in GiB (21-200), or null for the 20 GiB default."
  type        = number
  default     = null
}

variable "cpu_architecture" {
  description = "X86_64 or ARM64. Must match how the image was built."
  type        = string
  default     = "X86_64"
}

variable "execution_role_arn" {
  description = "Task execution role — pulls the image, reads secrets, writes logs."
  type        = string
}

variable "task_role_arn" {
  description = "Task role — the identity the application itself runs as."
  type        = string
}

variable "environment" {
  description = "Plain environment variables, keyed by name."
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = "Environment variables sourced from Secrets Manager, keyed by name, valued by secret ARN."
  type        = map(string)
  default     = {}
}

variable "container_port" {
  description = "Container port to publish, or null for a task that listens on nothing (worker, beat, migrate)."
  type        = number
  default     = null
}

variable "health_check_command" {
  description = "Container-level health check argv, or null. Independent of the ALB target-group health check."
  type        = list(string)
  default     = null
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for this service's log group."
  type        = number
  default     = 30
}

variable "subnet_ids" {
  description = "Private subnets the tasks run in."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups attached to the task ENI."
  type        = list(string)
}

variable "create_service" {
  description = "false registers only the task definition and log group — used by the one-shot migration task."
  type        = bool
  default     = true
}

variable "desired_count" {
  description = "Starting task count. Ignored on subsequent applies (see the lifecycle block in main.tf)."
  type        = number
  default     = 1
}

variable "target_group_arn" {
  description = "Target group to register into, or null for a service with no inbound traffic."
  type        = string
  default     = null
}

variable "health_check_grace_period_seconds" {
  description = "How long ECS ignores load-balancer health checks after a task starts."
  type        = number
  default     = 90
}

variable "deployment_minimum_healthy_percent" {
  description = "Lower bound on running capacity during a deployment. Set to 0 for a singleton that must never run twice."
  type        = number
  default     = 100
}

variable "deployment_maximum_percent" {
  description = "Upper bound on running capacity during a deployment. Set to 100 for a singleton that must never run twice."
  type        = number
  default     = 200
}

variable "stop_timeout_seconds" {
  description = "Grace period between SIGTERM and SIGKILL. Fargate caps this at 120s; the Celery worker wants as much of it as possible so an in-flight analysis can finish or requeue cleanly."
  type        = number
  default     = 30

  validation {
    condition     = var.stop_timeout_seconds >= 2 && var.stop_timeout_seconds <= 120
    error_message = "stop_timeout_seconds must be between 2 and 120 (the Fargate maximum)."
  }
}

variable "use_fargate_spot" {
  description = "Run on FARGATE_SPOT instead of FARGATE. Roughly 70 percent cheaper and interruptible with a 2-minute warning — acceptable for the worker, whose jobs are idempotent and re-queued by codelens.reap_stale_jobs, and wrong for the api."
  type        = bool
  default     = false
}

variable "enable_execute_command" {
  description = "Allow `aws ecs execute-command` into tasks of this service."
  type        = bool
  default     = false
}

variable "autoscaling" {
  description = "Target-tracking CPU autoscaling, or null to pin the task count."
  type = object({
    min_capacity       = number
    max_capacity       = number
    cpu_target         = number
    scale_in_cooldown  = number
    scale_out_cooldown = number
  })
  default = null
}

variable "tags" {
  description = "Tags applied to every resource in this module."
  type        = map(string)
  default     = {}
}
