import logging
import boto3
import json

from kbank_email_notifications_parser.parser import Parser, TransactionFactory
from kbank_email_notifications_lambda.processor import TransactionNotificationEmailProcessor

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    aws_region = "eu-west-1"
    logger.info(event)

    if aws_region is None:
        logger.fatal("Event didn't include awsRegion")
        return False

    s3_client = boto3.client('s3', region_name=aws_region)

    parser = Parser(TransactionFactory())

    logger.info("region=" + aws_region)

    TNP = TransactionNotificationEmailProcessor(
        parser,
        s3_client,
        logger
    )

    logger.info("SQS Event has %s records" % str(len(event['Records'])))

    for record in event['Records']:
        body = json.loads(record['body'])
        TNP.handle(body, context)
