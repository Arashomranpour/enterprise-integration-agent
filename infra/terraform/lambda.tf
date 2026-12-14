# Pay-per-use: one Lambda function runs the API, the in-request workflow jobs and the CRM / ERP /
# ticketing MCP servers (in-process, still over MCP). Nothing runs, and nothing is billed, while idle.

data "aws_rds_cluster" "db" {
  cluster_identifier = var.aurora_cluster_identifier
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

resource "aws_iam_role_policy_attachment" "logs" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM database authentication: the function signs a 15-minute token per connection. No password exists.
data "aws_iam_policy_document" "db_connect" {
  statement {
    actions   = ["rds-db:connect"]
    resources = ["arn:aws:rds-db:${var.region}:${data.aws_caller_identity.current.account_id}:dbuser:${data.aws_rds_cluster.db.cluster_resource_id}/${var.db_user}"]
  }
}

resource "aws_iam_role_policy" "db_connect" {
  name   = "db-connect"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.db_connect.json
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
  timeout       = 90 # a paused database takes ~15 s to resume; a run makes a few Groq calls

  environment {
    variables = {
      ENVIRONMENT         = var.environment
      DATABASE_URL        = "postgresql+psycopg://${var.db_user}@${data.aws_rds_cluster.db.endpoint}:5432/${var.db_name}?connect_timeout=60"
      DB_IAM_AUTH         = "true"
      API_KEYS            = var.api_keys_json
      CRM_ADAPTER         = "mcp_local"
      ERP_ADAPTER         = "mcp_local"
      TICKETING_ADAPTER   = "mcp_local"
      EMAIL_ADAPTER       = "mcp_local"
      QUEUE_BACKEND       = "inline"
      RUN_JOBS_IN_REQUEST = "true" # Lambda freezes after responding, so jobs finish inside the request
      LLM_PROVIDER        = "groq"
      LLM_KEY_MODE        = "byok" # each visitor sends their own key; the function holds none
      GROQ_MODEL          = var.groq_model
      AWS_LWA_ASYNC_INIT  = "true" # let start-up (database resume) continue past Lambda's 10 s init window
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
  authorization_type = "NONE" # the app checks its own API keys; CloudFront is the public entry point
}
