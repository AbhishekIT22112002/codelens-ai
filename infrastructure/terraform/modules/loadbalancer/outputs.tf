output "arn" {
  description = "Load balancer ARN."
  value       = aws_lb.this.arn
}

output "dns_name" {
  description = "Load balancer DNS name. Point your CNAME here when create_dns_records is false."
  value       = aws_lb.this.dns_name
}

output "zone_id" {
  description = "Canonical hosted zone id of the load balancer, for an alias record created elsewhere."
  value       = aws_lb.this.zone_id
}

output "api_target_group_arn" {
  description = "Target group the api service registers into."
  value       = aws_lb_target_group.api.arn
}

output "web_target_group_arn" {
  description = "Target group the web service registers into."
  value       = aws_lb_target_group.web.arn
}

output "certificate_arn" {
  description = "Certificate served on the HTTPS listener, whether Terraform requested it or you supplied it."
  value       = local.certificate_arn
}

output "https_listener_arn" {
  description = "HTTPS listener ARN, for attaching further rules outside this module."
  value       = aws_lb_listener.https.arn
}

output "url" {
  description = "Public base URL of the deployment."
  value       = "https://${var.domain_name}"
}
