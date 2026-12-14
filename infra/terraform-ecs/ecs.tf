resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# Service Connect gives the MCP servers stable private names (mcp-crm:8101, ...).
resource "aws_service_discovery_http_namespace" "main" {
  name = local.name
}

resource "aws_cloudwatch_log_group" "app" {
  for_each          = toset(concat(["api", "worker"], [for k, _ in local.mcp_servers : "mcp-${k}"]))
  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

locals {
  db_secret = aws_db_instance.main.master_user_secret[0].secret_arn

  common_env = [
    { name = "ENVIRONMENT", value = var.environment },
    { name = "DB_HOST", value = aws_db_instance.main.address },
    { name = "DB_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "DB_NAME", value = aws_db_instance.main.db_name },
    { name = "QUEUE_BACKEND", value = "sqs" },
    { name = "SQS_QUEUE_URL", value = aws_sqs_queue.jobs.url },
    { name = "AWS_REGION", value = var.region },
    { name = "JOB_MAX_ATTEMPTS", value = "3" },
  ]
  common_secrets = [
    { name = "DB_USER", valueFrom = "${local.db_secret}:username::" },
    { name = "DB_PASSWORD", valueFrom = "${local.db_secret}:password::" },
  ]
  # The agent reaches every system through its MCP server.
  agent_env = concat(local.common_env, [
    { name = "CRM_ADAPTER", value = "mcp" },
    { name = "ERP_ADAPTER", value = "mcp" },
    { name = "TICKETING_ADAPTER", value = "mcp" },
    { name = "EMAIL_ADAPTER", value = "mcp" },
    { name = "CRM_MCP_URL", value = "http://mcp-crm:8101/mcp" },
    { name = "ERP_MCP_URL", value = "http://mcp-erp:8102/mcp" },
    { name = "TICKETING_MCP_URL", value = "http://mcp-ticketing:8103/mcp" },
    { name = "LLM_PROVIDER", value = var.llm_provider },
    { name = "LLM_KEY_MODE", value = var.llm_key_mode },
    { name = "GROQ_MODEL", value = var.groq_model },
  ])
  agent_secrets = concat(local.common_secrets,
    [{ name = "API_KEYS", valueFrom = aws_secretsmanager_secret.api_keys.arn }],
    [for s in aws_secretsmanager_secret.groq : { name = "GROQ_API_KEY", valueFrom = s.arn }],
  )

  log_config = { for k, g in aws_cloudwatch_log_group.app : k => {
    logDriver = "awslogs"
    options = {
      "awslogs-group"         = g.name
      "awslogs-region"        = var.region
      "awslogs-stream-prefix" = k
    }
  } }
}

# ------------------------------------------------------------------------------------------------
# MCP servers (CRM, ERP, ticketing): private, reachable only through Service Connect
# ------------------------------------------------------------------------------------------------
resource "aws_ecs_task_definition" "mcp" {
  for_each                 = local.mcp_servers
  family                   = "${local.name}-mcp-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name         = "mcp-${each.key}"
    image        = local.image
    essential    = true
    command      = ["python", "-m", "app.mcp_servers", each.key, "--host", "0.0.0.0", "--port", tostring(each.value.port)]
    portMappings = [{ name = "mcp-${each.key}", containerPort = each.value.port, protocol = "tcp", appProtocol = "http" }]
    environment = concat(local.common_env, [
      { name = "${upper(each.key)}_BACKEND", value = "mock" },
      { name = "MCP_ALLOWED_HOSTS", value = "mcp-${each.key}:${each.value.port}" },
    ])
    secrets          = local.common_secrets
    logConfiguration = local.log_config["mcp-${each.key}"]
  }])
}

resource "aws_ecs_service" "mcp" {
  for_each        = local.mcp_servers
  name            = "mcp-${each.key}"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.mcp[each.key].arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.app.id]
  }
  service_connect_configuration {
    enabled   = true
    namespace = aws_service_discovery_http_namespace.main.arn
    service {
      port_name      = "mcp-${each.key}"
      discovery_name = "mcp-${each.key}"
      client_alias {
        port     = each.value.port
        dns_name = "mcp-${each.key}"
      }
    }
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
}

# ------------------------------------------------------------------------------------------------
# API (behind the ALB) and worker (SQS consumer)
# ------------------------------------------------------------------------------------------------
resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name             = "api"
    image            = local.image
    essential        = true
    portMappings     = [{ name = "api", containerPort = 8000, protocol = "tcp", appProtocol = "http" }]
    environment      = local.agent_env
    secrets          = local.agent_secrets
    logConfiguration = local.log_config["api"]
  }])
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.api.arn
  desired_count                     = var.api_desired_count
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  network_configuration {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.app.id]
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }
  service_connect_configuration {
    enabled   = true
    namespace = aws_service_discovery_http_namespace.main.arn
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  depends_on = [aws_lb_listener.http, aws_ecs_service.mcp]
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name             = "worker"
    image            = local.image
    essential        = true
    command          = ["python", "-m", "app.worker"]
    environment      = local.agent_env
    secrets          = local.agent_secrets
    logConfiguration = local.log_config["worker"]
  }])
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.app.id]
  }
  service_connect_configuration {
    enabled   = true
    namespace = aws_service_discovery_http_namespace.main.arn
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  lifecycle {
    ignore_changes = [desired_count] # owned by autoscaling
  }
  depends_on = [aws_ecs_service.mcp]
}

# Scale workers on queue depth.
resource "aws_appautoscaling_target" "worker" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.worker.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = var.worker_max_count
}

resource "aws_appautoscaling_policy" "worker_queue_depth" {
  name               = "${local.name}-worker-queue-depth"
  service_namespace  = aws_appautoscaling_target.worker.service_namespace
  resource_id        = aws_appautoscaling_target.worker.resource_id
  scalable_dimension = aws_appautoscaling_target.worker.scalable_dimension
  policy_type        = "TargetTrackingScaling"
  target_tracking_scaling_policy_configuration {
    target_value       = 10 # visible messages per running worker
    scale_in_cooldown  = 120
    scale_out_cooldown = 30
    customized_metric_specification {
      metrics {
        id          = "backlog"
        label       = "Messages visible"
        return_data = false
        metric_stat {
          metric {
            namespace   = "AWS/SQS"
            metric_name = "ApproximateNumberOfMessagesVisible"
            dimensions {
              name  = "QueueName"
              value = aws_sqs_queue.jobs.name
            }
          }
          stat = "Sum"
        }
      }
      metrics {
        id          = "workers"
        label       = "Running workers"
        return_data = false
        metric_stat {
          metric {
            namespace   = "ECS/ContainerInsights"
            metric_name = "RunningTaskCount"
            dimensions {
              name  = "ClusterName"
              value = aws_ecs_cluster.main.name
            }
            dimensions {
              name  = "ServiceName"
              value = aws_ecs_service.worker.name
            }
          }
          stat = "Average"
        }
      }
      metrics {
        id          = "per_worker"
        label       = "Backlog per worker"
        expression  = "backlog / IF(workers > 0, workers, 1)"
        return_data = true
      }
    }
  }
}
