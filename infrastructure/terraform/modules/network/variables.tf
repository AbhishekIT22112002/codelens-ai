variable "name_prefix" {
  description = "Prefix for every resource name, e.g. codelens-production."
  type        = string
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
}

variable "availability_zone_count" {
  description = "Number of AZs to spread public and private subnets across."
  type        = number
}

variable "single_nat_gateway" {
  description = "Route all private egress through one NAT gateway instead of one per AZ."
  type        = bool
}

variable "create_vpc_interface_endpoints" {
  description = "Create interface endpoints for ECR, Secrets Manager and CloudWatch Logs."
  type        = bool
}

variable "ingress_cidrs" {
  description = "CIDR blocks allowed to reach the load balancer on 80 and 443."
  type        = list(string)
}

variable "api_container_port" {
  description = "Port uvicorn listens on inside the api container."
  type        = number
  default     = 8000
}

variable "web_container_port" {
  description = "Port nginx listens on inside the web container."
  type        = number
  default     = 80
}

variable "tags" {
  description = "Tags applied to every resource in this module."
  type        = map(string)
  default     = {}
}
