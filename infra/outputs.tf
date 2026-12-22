output "parsed_transactions_bucket" {
  description = "Name of the bucket holding parsed transaction JSON"
  value       = aws_s3_bucket.parsed_transactions.bucket
}

output "lambda_function_arn" {
  description = "ARN of the Lambda function"
  value       = aws_lambda_function.email_notifications_lambda.arn
}
