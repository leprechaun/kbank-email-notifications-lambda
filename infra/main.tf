terraform {
  backend "s3" {
    bucket               = "lmacguire-terraform"
    key                  = "terraform.tfstate"
    workspace_key_prefix = "kbank-notifications"
    region               = "ap-southeast-1"
  }
}

data "aws_caller_identity" "current" {}

locals {
    account_id = data.aws_caller_identity.current.account_id
}

provider "aws" {
  region = "eu-west-1"

  default_tags {
    tags = {
      Environment = "shared"
      ManagedBy   = "terraform"
      Repository  = "git@github.com:leprechaun/kbank-email-notifications-lambda.git"
      Project     = "kbank-email-notifications-lambda"
      Component   = "processor"
    }
  }
}

resource "aws_s3_bucket" "parsed_transactions" {
  bucket = "lmacguire-kbank-parsed-${terraform.workspace}"
}

resource "aws_s3_bucket_public_access_block" "parsed_transactions" {
  bucket = aws_s3_bucket.parsed_transactions.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "parsed_transactions" {
  bucket = aws_s3_bucket.parsed_transactions.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "parsed_transactions" {
  bucket = aws_s3_bucket.parsed_transactions.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_sqs_queue" "incoming_email_notification_queue" {
  name = "ses-incoming-notifications-${terraform.workspace}"
  receive_wait_time_seconds = 20
}

resource "aws_sqs_queue" "incoming_email_notification_queue_dlq" {
  name = "ses-incoming-notifications-dlq-${terraform.workspace}"
  receive_wait_time_seconds = 20
}


resource "aws_lambda_function" "email_notifications_lambda" {
  function_name = "kbank-email-notifications-${terraform.workspace}"
  handler       = "kbank_email_notifications_lambda.lambda.handler"
  role          = aws_iam_role.lambda_execution_role.arn
  runtime       = "python3.13"
  timeout       = 10

  filename         = "../artifact.zip"
  source_code_hash = filebase64sha256("../artifact.zip")

  environment {
    variables = {
      PARSED_TRANSACTIONS_BUCKET   = aws_s3_bucket.parsed_transactions.bucket
      LOG_LEVEL                    = "INFO"
      ENVIRONMENT                  = terraform.workspace
    }
  }
}

resource "aws_lambda_event_source_mapping" "sqs_lambda_trigger" {
  event_source_arn = aws_sqs_queue.incoming_email_notification_queue.arn
  function_name    = aws_lambda_function.email_notifications_lambda.arn
  batch_size       = 10
  maximum_batching_window_in_seconds = 300
}

resource "aws_iam_role" "lambda_execution_role" {
  name = "kbank-lambda-sqs-role-${terraform.workspace}"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_role_policy" "lambda_s3_write_parsed_policy" {
  name = "lambda-s3-write-parsed-policy-${terraform.workspace}"
  role = aws_iam_role.lambda_execution_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.parsed_transactions.arn}/*"
      }
    ]
  })
}

resource "aws_iam_role_policy" "lambda_s3_read_policy" {
  name = "lambda-s3-read-policy-${terraform.workspace}"
  role = aws_iam_role.lambda_execution_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:ListBucket"
        ]
        Resource = [
          "arn:aws:s3:::lmacguire-ses-incoming",
          "arn:aws:s3:::lmacguire-ses-incoming/*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_sqs_policy" {
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaSQSQueueExecutionRole"
  role       = aws_iam_role.lambda_execution_role.name
}


data "aws_iam_policy_document" "incoming_email_notification_queue_policy_document" {
  statement {
    sid       = "first"
    effect    = "Allow"
    resources = [aws_sqs_queue.incoming_email_notification_queue.arn]
    actions   = ["SQS:SendMessage"]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:s3:*:*:lmacguire-ses-incoming"]
    }

    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }
  }
}

resource "aws_sqs_queue_policy" "incoming_email_notification_queue_policy" {
  queue_url = aws_sqs_queue.incoming_email_notification_queue.id
  policy    = data.aws_iam_policy_document.incoming_email_notification_queue_policy_document.json
}
