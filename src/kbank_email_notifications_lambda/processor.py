import email
import json
from dataclasses import asdict
from datetime import datetime
from urllib.parse import quote, unquote

SCHEMA_VERSION = 1

class TransactionNotificationEmailProcessor:
    def __init__(self, parser, s3_client, parsed_bucket, logger):
        self.parser = parser
        self.s3_client = s3_client
        self.parsed_bucket = parsed_bucket
        self.logger = logger

    def handle(self, event, context):
        try:
            # Log the entire incoming event for debugging
            self.logger.info(f"Received event: {json.dumps(event)}")
            print(context)

            # Process SQS records
            for record in event.get('Records', []):
                transaction = self.process_record(record)
                bucket, key = self.source_location(record)
                self.store_transaction(transaction, bucket, key)

            return {
                'statusCode': 200,
                'body': json.dumps({
                    'message': 'Successfully processed S3 notification from SQS',
                    'recordsProcessed': len(event.get('Records', []))
                })
            }

        except Exception as e:
            self.logger.error(f"Error processing event: {str(e)}")
            return {
                'statusCode': 500,
                'body': json.dumps({
                    'error': 'Failed to process S3 notification',
                    'details': str(e)
                })
            }


    @staticmethod
    def source_location(record):
        bucket = record['s3']['bucket']['name']
        key = unquote(record['s3']['object']['key'])
        return bucket, key

    def process_record(self, record):
        bucket, key = self.source_location(record)

        self.logger.info("Going to get: %s/%s" % (bucket, key))

        object_contents = self.get_object(bucket, key)
        message = email.message_from_string(object_contents)

        self.logger.debug("from: %s" % message['from'])
        self.logger.debug("subject: %s" % message['subject'])

        body = message.get_payload()

        transaction = self.parser.parse(body)

        return transaction

    def get_object(self, bucket: str, key: str):
        self.logger.info("Going to GET %s/%s" % (bucket, key))

        response = self.s3_client.get_object(Bucket=bucket, Key=key)

        return response['Body'].read().decode("utf-8")

    @staticmethod
    def parsed_key(transaction):
        """Deterministic key: the same transaction always maps to the same object,
        so reprocessing an email overwrites instead of duplicating."""
        ts = transaction.timestamp
        return "parsed/year=%04d/month=%02d/%s.json" % (
            ts.year, ts.month, quote(transaction.id, safe="")
        )

    @staticmethod
    def parsed_document(transaction, source_bucket, source_key):
        return {
            "schema_version": SCHEMA_VERSION,
            "source": {"bucket": source_bucket, "key": source_key},
            "transaction": asdict(transaction),
        }

    def store_transaction(self, transaction, source_bucket, source_key):
        key = self.parsed_key(transaction)
        document = self.parsed_document(transaction, source_bucket, source_key)
        body = json.dumps(
            document,
            default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o),
            ensure_ascii=False,
        )

        self.logger.info("Writing parsed transaction to s3://%s/%s" % (self.parsed_bucket, key))
        self.s3_client.put_object(
            Bucket=self.parsed_bucket,
            Key=key,
            Body=body.encode("utf-8"),
            ContentType="application/json",
        )
        return key
