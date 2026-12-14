# Pay-as-you-go deployment: one Lambda function with a public Function URL, its image in ECR.
# No VPC, NAT, load balancer, queue or always-on database: it costs nothing while nobody uses it.
# Postgres is hosted outside AWS (Neon free tier works); visitors bring their own Groq key.
# For the always-on production layout (ECS Fargate, RDS, SQS, ALB) see ../terraform-ecs.

resource "aws_ecr_repository" "app" {
  name                 = local.name
  image_tag_mutability = "MUTABLE"
  force_delete         = true # demo: `terraform destroy` removes the images too
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 3 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 3 }
      action       = { type = "expire" }
    }]
  })
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${local.name}-lambda"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

# Logs only: the function needs no other AWS access.
resource "aws_iam_role_policy_attachment" "logs" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "app" {
  function_name = local.name
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  architectures = ["x86_64"]
  memory_size   = var.memory_mb
  timeout       = 120 # a complaint runs to the approval step inside its request (a few Groq calls)

  environment {
    variables = {
      ENVIRONMENT         = var.environment
      DATABASE_URL        = var.database_url
      API_KEYS            = var.api_keys_json
      CRM_ADAPTER         = "mcp_local" # the agent still talks MCP; the mock systems' servers run in-process
      ERP_ADAPTER         = "mcp_local"
      TICKETING_ADAPTER   = "mcp_local"
      EMAIL_ADAPTER       = "mcp_local"
      QUEUE_BACKEND       = "inline"
      RUN_JOBS_IN_REQUEST = "true" # Lambda freezes after the response, so no background tasks
      LLM_PROVIDER        = "groq"
      LLM_KEY_MODE        = "byok" # each caller sends X-Groq-Api-Key; nothing is stored
      GROQ_MODEL          = var.groq_model
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.app.name
  }

  depends_on = [aws_iam_role_policy_attachment.logs]
}

resource "aws_lambda_function_url" "app" {
  function_name      = aws_lambda_function.app.function_name
  authorization_type = "NONE" # the app does its own API-key auth
}
