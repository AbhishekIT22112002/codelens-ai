output "vpc_id" {
  description = "Id of the VPC."
  value       = aws_vpc.this.id
}

output "vpc_cidr" {
  description = "CIDR block of the VPC."
  value       = aws_vpc.this.cidr_block
}

output "public_subnet_ids" {
  description = "Public subnet ids — the load balancer only."
  value       = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  description = "Private subnet ids — Fargate tasks, RDS and ElastiCache."
  value       = aws_subnet.private[*].id
}

output "availability_zones" {
  description = "AZs the subnets were placed in."
  value       = local.azs
}

output "alb_security_group_id" {
  description = "Security group attached to the load balancer."
  value       = aws_security_group.alb.id
}

output "app_security_group_id" {
  description = "Security group attached to every Fargate task."
  value       = aws_security_group.app.id
}

output "database_security_group_id" {
  description = "Security group attached to the RDS instance."
  value       = aws_security_group.database.id
}

output "cache_security_group_id" {
  description = "Security group attached to the ElastiCache replication group."
  value       = aws_security_group.cache.id
}

output "nat_gateway_count" {
  description = "How many NAT gateways were created — the single biggest fixed line item in this stack."
  value       = local.nat_gateway_count
}
