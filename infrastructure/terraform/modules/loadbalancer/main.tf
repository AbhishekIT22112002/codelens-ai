# ==============================================================================
# modules/loadbalancer — public ALB, ACM certificate, and the routing table that
# mirrors infrastructure/nginx/nginx.conf.
#
# Single origin, exactly as the local proxy profile does it:
#
#   /api, /api/*                 -> api  target group (8000)
#   /health, /health/*           -> api  (the ALB's own target health check too)
#   /docs, /redoc, /openapi.json -> api  (var.expose_api_docs)
#   /metrics                     -> 403 unless the source IP is allow-listed
#   everything else              -> web  target group (80), which serves the SPA
#                                        history fallback
#
# That is what makes `VITE_API_URL=/api/v1` and an exact-origin `CORS_ORIGINS`
# true in production, instead of only in the compose stack.
#
# The idle timeout matters more than it looks: GET /api/v1/jobs/{id}/events is a
# Server-Sent Events stream heartbeated at roughly 60s intervals. The ALB default
# of 60s would race the heartbeat and cut live progress streams, so the caller
# raises it and derives uvicorn's --timeout-keep-alive from the same number.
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
  create_certificate = var.acm_certificate_arn == ""
  certificate_arn    = local.create_certificate ? one(aws_acm_certificate_validation.this[*].certificate_arn) : var.acm_certificate_arn
  restrict_metrics   = length(var.metrics_allowed_cidrs) > 0
}

# ------------------------------------------------------------------------------
# Load balancer
# ------------------------------------------------------------------------------

resource "aws_lb" "this" {
  name               = var.name_prefix
  load_balancer_type = "application"
  internal           = false
  subnets            = var.subnet_ids
  security_groups    = var.security_group_ids

  idle_timeout               = var.idle_timeout_seconds
  enable_http2               = true
  enable_deletion_protection = var.enable_deletion_protection

  # Reject requests carrying headers the ALB cannot normalise, rather than
  # forwarding them; uvicorn runs with --forwarded-allow-ips='*' and trusts what
  # arrives, so the edge is the right place to be strict.
  drop_invalid_header_fields = true

  tags = merge(var.tags, { Name = var.name_prefix })
}

# ------------------------------------------------------------------------------
# Target groups
# ------------------------------------------------------------------------------

resource "aws_lb_target_group" "api" {
  name        = "${var.name_prefix}-api"
  port        = var.api_container_port
  protocol    = "HTTP"
  vpc_id      = var.vpc_id
  target_type = "ip"

  # Long enough for an in-flight analysis request or an SSE stream to finish, short
  # enough that a rolling deploy is not held hostage by one open connection.
  deregistration_delay = var.deregistration_delay_seconds

  health_check {
    enabled             = true
    path                = "/health"
    protocol            = "HTTP"
    port                = "traffic-port"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  # No create_before_destroy: the name is fixed, so a replacement would collide
  # with itself. Target-group replacement (a port or protocol change) therefore
  # needs the listener rule to be moved off it first.
  tags = merge(var.tags, { Name = "${var.name_prefix}-api" })
}

resource "aws_lb_target_group" "web" {
  name        = "${var.name_prefix}-web"
  port        = var.web_container_port
  protocol    = "HTTP"
  vpc_id      = var.vpc_id
  target_type = "ip"

  deregistration_delay = 30

  health_check {
    enabled             = true
    path                = "/healthz"
    protocol            = "HTTP"
    port                = "traffic-port"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-web" })
}

# ------------------------------------------------------------------------------
# TLS certificate
#
# Skipped entirely when you pass an existing acm_certificate_arn — for a zone
# hosted outside Route 53, request and validate the certificate yourself and hand
# the ARN in.
# ------------------------------------------------------------------------------

resource "aws_acm_certificate" "this" {
  count = local.create_certificate ? 1 : 0

  domain_name               = var.domain_name
  subject_alternative_names = var.subject_alternative_names
  validation_method         = "DNS"

  tags = merge(var.tags, { Name = var.domain_name })

  lifecycle {
    create_before_destroy = true

    # Checked here rather than on the listener because this resource is created
    # first: without a hosted zone there is nowhere to publish the DNS validation
    # records, and the apply would otherwise fail later with an opaque API error.
    precondition {
      condition     = var.route53_zone_id != ""
      error_message = "acm_certificate_arn is empty, so Terraform must request and DNS-validate a certificate — which needs route53_zone_id. Either set route53_zone_id, or request the certificate yourself and pass acm_certificate_arn."
    }
  }
}

resource "aws_route53_record" "certificate_validation" {
  # Splat rather than [0] inside a conditional: when no certificate is being
  # created the splat is an empty list, so this resource simply has no instances.
  for_each = {
    for option in flatten(aws_acm_certificate.this[*].domain_validation_options) :
    option.domain_name => {
      name  = option.resource_record_name
      type  = option.resource_record_type
      value = option.resource_record_value
    }
  }

  zone_id = var.route53_zone_id
  name    = each.value.name
  type    = each.value.type
  records = [each.value.value]
  ttl     = 60

  # ACM emits one identical record for a name that appears as both the subject and
  # a SAN; overwriting is correct rather than a conflict.
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "this" {
  count = local.create_certificate ? 1 : 0

  certificate_arn         = aws_acm_certificate.this[0].arn
  validation_record_fqdns = [for record in aws_route53_record.certificate_validation : record.fqdn]
}

# ------------------------------------------------------------------------------
# Listeners
# ------------------------------------------------------------------------------

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"

    redirect {
      protocol    = "HTTPS"
      port        = "443"
      status_code = "HTTP_301"
    }
  }

  tags = var.tags
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = var.ssl_policy
  certificate_arn   = local.certificate_arn

  # Default: the SPA. react-router owns every path the rules below do not claim.
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }

  tags = var.tags
}

# ------------------------------------------------------------------------------
# Rules. Lower priority number wins, so the /metrics rules are evaluated before
# the broad /api match.
# ------------------------------------------------------------------------------

resource "aws_lb_listener_rule" "metrics_allowed" {
  count = local.restrict_metrics ? 1 : 0

  listener_arn = aws_lb_listener.https.arn
  priority     = 10

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }

  condition {
    path_pattern {
      values = ["/metrics"]
    }
  }

  # ALB evaluates the real client address here, not X-Forwarded-For, so a
  # spoofed header cannot get past this.
  condition {
    source_ip {
      values = var.metrics_allowed_cidrs
    }
  }

  tags = var.tags
}

resource "aws_lb_listener_rule" "metrics_denied" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 11

  action {
    type = "fixed-response"

    fixed_response {
      content_type = "text/plain"
      status_code  = "403"
      message_body = "metrics are not exposed publicly"
    }
  }

  condition {
    path_pattern {
      values = ["/metrics"]
    }
  }

  tags = var.tags
}

resource "aws_lb_listener_rule" "api" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 20

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }

  # The router is mounted at both /api/v1 and /api (build-contract section 5), and
  # /health plus /health/ready sit at the root.
  condition {
    path_pattern {
      values = ["/api", "/api/*", "/health", "/health/*"]
    }
  }

  tags = var.tags
}

resource "aws_lb_listener_rule" "api_docs" {
  count = var.expose_api_docs ? 1 : 0

  listener_arn = aws_lb_listener.https.arn
  priority     = 21

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }

  condition {
    path_pattern {
      values = ["/docs", "/docs/*", "/redoc", "/openapi.json"]
    }
  }

  tags = var.tags
}

# ------------------------------------------------------------------------------
# DNS
#
# An A alias only. The ALB is IPv4-only here, so publishing an AAAA record would
# advertise an address nothing answers on; dualstack needs the load balancer's
# ip_address_type changed and IPv6 CIDRs on the subnets.
# ------------------------------------------------------------------------------

resource "aws_route53_record" "alias" {
  count = var.create_dns_records && var.route53_zone_id != "" ? 1 : 0

  zone_id = var.route53_zone_id
  name    = var.domain_name
  type    = "A"

  alias {
    name                   = aws_lb.this.dns_name
    zone_id                = aws_lb.this.zone_id
    evaluate_target_health = true
  }
}
