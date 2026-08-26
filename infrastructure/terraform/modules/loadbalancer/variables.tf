variable "name_prefix" {
  description = "Name for the load balancer and prefix for its target groups. ALB and target-group names are capped at 32 characters, and this module appends -api / -web."
  type        = string

  validation {
    condition     = length(var.name_prefix) <= 26
    error_message = "name_prefix must be 26 characters or fewer so that <name_prefix>-api stays inside the 32-character ELB name limit."
  }
}

variable "vpc_id" {
  description = "VPC the target groups live in."
  type        = string
}

variable "subnet_ids" {
  description = "Public subnet ids for the load balancer (at least two AZs)."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups for the load balancer."
  type        = list(string)
}

variable "domain_name" {
  description = "Public hostname served on the HTTPS listener."
  type        = string
}

variable "subject_alternative_names" {
  description = "Extra names on the certificate Terraform requests."
  type        = list(string)
  default     = []
}

variable "acm_certificate_arn" {
  description = "Existing validated certificate. Empty means request and DNS-validate a new one."
  type        = string
  default     = ""
}

variable "route53_zone_id" {
  description = "Hosted zone for certificate validation and the alias record."
  type        = string
  default     = ""
}

variable "create_dns_records" {
  description = "Create the A alias record for domain_name."
  type        = bool
  default     = true
}

variable "ssl_policy" {
  description = "ALB predefined TLS policy."
  type        = string
  default     = "ELBSecurityPolicy-TLS13-1-2-2021-06"
}

variable "idle_timeout_seconds" {
  description = "ALB idle timeout. Must exceed the SSE heartbeat interval."
  type        = number
  default     = 120
}

variable "deregistration_delay_seconds" {
  description = "How long the ALB drains connections from a task being replaced."
  type        = number
  default     = 60
}

variable "enable_deletion_protection" {
  description = "Block deletion of the load balancer."
  type        = bool
  default     = false
}

variable "api_container_port" {
  description = "Port uvicorn listens on."
  type        = number
  default     = 8000
}

variable "web_container_port" {
  description = "Port the SPA nginx listens on."
  type        = number
  default     = 80
}

variable "expose_api_docs" {
  description = "Route /docs, /redoc and /openapi.json to the API."
  type        = bool
  default     = true
}

variable "metrics_allowed_cidrs" {
  description = "Source CIDRs allowed to reach /metrics. Empty means nobody, enforced with a fixed 403 at the load balancer."
  type        = list(string)
  default     = []
}

variable "tags" {
  description = "Tags applied to every resource in this module."
  type        = map(string)
  default     = {}
}
