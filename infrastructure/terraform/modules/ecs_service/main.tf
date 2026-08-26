# ==============================================================================
# modules/ecs_service — one Fargate task definition, optionally a service.
#
# Instantiated five times from main.tf. api, worker, beat and migrate all run the
# SAME backend image and differ only by `command`, exactly as docker-compose does
# it; web runs the SPA image.
#
# `create_service = false` produces a task definition and log group with no
# service attached. That is how the Alembic migration runs: `aws ecs run-task`
# against a registered definition, once, before the new image rolls out. It is
# NOT folded into the api container's command the way compose does it, because on
# ECS the api runs 2+ tasks and they would race each other to `alembic upgrade
# head` on the same database.
# ==============================================================================

terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.70"
    }
  }
}

locals {
  container = merge(
    {
      name        = var.name
      image       = var.image
      essential   = true
      command     = var.command
      stopTimeout = var.stop_timeout_seconds

      # Sorted map iteration keeps these lists stable across plans, so an
      # unchanged configuration never shows a spurious task-definition revision.
      environment = [for key in sort(keys(var.environment)) : { name = key, value = var.environment[key] }]
      secrets     = [for key in sort(keys(var.secrets)) : { name = key, valueFrom = var.secrets[key] }]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.this.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = var.name
        }
      }
    },
    var.container_port == null ? {} : {
      portMappings = [{
        containerPort = var.container_port
        protocol      = "tcp"
      }]
    },
    var.health_check_command == null ? {} : {
      healthCheck = {
        command     = var.health_check_command
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 60
      }
    },
  )
}

resource "aws_cloudwatch_log_group" "this" {
  name              = "/ecs/${var.name_prefix}/${var.name}"
  retention_in_days = var.log_retention_days

  tags = merge(var.tags, { Name = "/ecs/${var.name_prefix}/${var.name}" })
}

resource "aws_ecs_task_definition" "this" {
  family                   = "${var.name_prefix}-${var.name}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }

  # Fargate's unconfigurable default is 20 GiB; anything larger must be declared.
  # The worker needs it for shallow clones of repositories up to max_repo_size_mb
  # plus their git objects.
  dynamic "ephemeral_storage" {
    for_each = var.ephemeral_storage_gib == null ? [] : [var.ephemeral_storage_gib]

    content {
      size_in_gib = ephemeral_storage.value
    }
  }

  container_definitions = jsonencode([local.container])

  tags = merge(var.tags, { Name = "${var.name_prefix}-${var.name}" })
}

resource "aws_ecs_service" "this" {
  count = var.create_service ? 1 : 0

  name            = "${var.name_prefix}-${var.name}"
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.this.arn
  desired_count   = var.desired_count

  capacity_provider_strategy {
    capacity_provider = var.use_fargate_spot ? "FARGATE_SPOT" : "FARGATE"
    weight            = 1
  }

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = var.security_group_ids
    assign_public_ip = false
  }

  dynamic "load_balancer" {
    for_each = var.target_group_arn == null ? [] : [var.target_group_arn]

    content {
      target_group_arn = load_balancer.value
      container_name   = var.name
      container_port   = var.container_port
    }
  }

  # Only meaningful with a load balancer attached; ECS rejects it otherwise.
  health_check_grace_period_seconds = var.target_group_arn == null ? null : var.health_check_grace_period_seconds

  deployment_minimum_healthy_percent = var.deployment_minimum_healthy_percent
  deployment_maximum_percent         = var.deployment_maximum_percent

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  enable_execute_command = var.enable_execute_command
  propagate_tags         = "SERVICE"
  tags                   = merge(var.tags, { Name = "${var.name_prefix}-${var.name}" })

  lifecycle {
    # Application Auto Scaling owns the task count once the service exists. Without
    # this, every apply would reset a scaled-out service back to desired_count and
    # drop capacity mid-load. The cost is that changing desired_count in tfvars has
    # no effect after the first apply: use `aws ecs update-service --desired-count`,
    # or adjust min_capacity, instead.
    ignore_changes = [desired_count]
  }
}

# ------------------------------------------------------------------------------
# Autoscaling (target tracking on CPU). Omitted entirely when var.autoscaling is
# null — which is how `beat` stays a singleton.
#
# CPU is a proxy, not the real signal: the honest scaling metric for the worker is
# Celery queue depth, which needs a custom CloudWatch metric published from Redis.
# That is a deliberate follow-up, not an oversight.
# ------------------------------------------------------------------------------

resource "aws_appautoscaling_target" "this" {
  count = var.create_service && var.autoscaling != null ? 1 : 0

  service_namespace  = "ecs"
  resource_id        = "service/${var.cluster_name}/${aws_ecs_service.this[0].name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = var.autoscaling.min_capacity
  max_capacity       = var.autoscaling.max_capacity
}

resource "aws_appautoscaling_policy" "cpu" {
  count = var.create_service && var.autoscaling != null ? 1 : 0

  name               = "${var.name_prefix}-${var.name}-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.this[0].service_namespace
  resource_id        = aws_appautoscaling_target.this[0].resource_id
  scalable_dimension = aws_appautoscaling_target.this[0].scalable_dimension

  target_tracking_scaling_policy_configuration {
    target_value = var.autoscaling.cpu_target

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }

    scale_in_cooldown  = var.autoscaling.scale_in_cooldown
    scale_out_cooldown = var.autoscaling.scale_out_cooldown
  }
}
