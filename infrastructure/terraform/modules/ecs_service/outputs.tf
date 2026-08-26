output "task_definition_arn" {
  description = "ARN of the registered task definition revision."
  value       = aws_ecs_task_definition.this.arn
}

output "task_definition_family" {
  description = "Task definition family — what you pass to `aws ecs run-task --task-definition`."
  value       = aws_ecs_task_definition.this.family
}

output "service_name" {
  description = "ECS service name, or null when create_service is false."
  value       = one(aws_ecs_service.this[*].name)
}

output "log_group_name" {
  description = "CloudWatch log group this service writes to."
  value       = aws_cloudwatch_log_group.this.name
}
