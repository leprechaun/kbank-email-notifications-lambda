"""
Wiring tests: raw SES emails (./notifications) in moto S3 -> processor ->
`email` module -> real parser -> moto SQS, plus the Lambda handler on top.

These deliberately stay few. Parser behaviour (field extraction, fallbacks,
failure modes) is covered without AWS in test_parser.py.
"""
import json
import logging
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from kbank_email_notifications_lambda.handler import handler
from kbank_email_notifications_lambda.processor import TransactionNotificationEmailProcessor
from kbank_email_notifications_parser.parser import Parser, Transaction, TransactionFactory

from .emails import FIXTURES, fixture_path

REGION = "eu-west-1"
BUCKET = "ses-incoming-test"


def s3_record(key: str, bucket: str = BUCKET) -> dict:
    return {"s3": {"bucket": {"name": bucket}, "object": {"key": key}}}


@pytest.fixture
def aws():
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        sqs = boto3.client("sqs", region_name=REGION)
        queue_url = sqs.create_queue(QueueName="parsed-test")["QueueUrl"]
        yield {"s3": s3, "sqs": sqs, "queue_url": queue_url}


@pytest.fixture
def upload(aws):
    def _upload(path: Path) -> str:
        aws["s3"].put_object(Bucket=BUCKET, Key=path.name, Body=path.read_bytes())
        return path.name

    return _upload


@pytest.fixture
def processor(aws):
    return TransactionNotificationEmailProcessor(
        Parser(TransactionFactory()),
        aws["sqs"],
        aws["queue_url"],
        aws["s3"],
        logging.getLogger("tests"),
    )


def queued_messages(aws) -> list[dict]:
    """Drain the destination queue and return the decoded message bodies."""
    out = []
    while True:
        resp = aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10)
        messages = resp.get("Messages", [])
        if not messages:
            return out
        for m in messages:
            out.append(json.loads(m["Body"]))
            aws["sqs"].delete_message(QueueUrl=aws["queue_url"], ReceiptHandle=m["ReceiptHandle"])


# --------------------------------------------------------------------------
# Plumbing: S3 key decoding, SQS output, handler wiring
# --------------------------------------------------------------------------

def test_s3_keys_are_url_decoded(processor, aws):
    """S3 event notifications URL-encode keys (e.g. '@' becomes %40)."""
    path = fixture_path("10ntb0ob")
    aws["s3"].put_object(Bucket=BUCKET, Key="inbox/user@example.com/msg", Body=path.read_bytes())

    tx = processor.process_record(s3_record("inbox/user%40example.com/msg"))

    assert tx.id == "016323211842COR12347"


def test_handle_publishes_json_for_each_record(processor, upload, aws):
    keys = [upload(fixture_path("10ntb0ob")), upload(fixture_path("1ck6re50"))]

    response = processor.handle({"Records": [s3_record(k) for k in keys]}, {})

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["recordsProcessed"] == 2

    messages = queued_messages(aws)
    assert {m["id"] for m in messages} == {"016323211842COR12347", "016312255027CPM12348"}

    transfer = next(m for m in messages if m["id"] == "016323211842COR12347")
    assert transfer == {
        "timestamp": "2026-11-19 11:18:42",
        "id": "016323211842COR12347",
        "amount": 1000.0,
        "source": "xxx-x-x0000-x",
        "recipient": {"bank": "BANK OF AYUDHYA", "account": "726-1-00000-0", "name": "EXAMPLE NAME"},
        "fee": 0.0,
        "balance": 1234.56,
        "reference": "",
    }


def test_handler_end_to_end_from_sqs_event(upload, aws, monkeypatch):
    """SQS event -> (S3 event in body) -> S3 GET -> parse -> SQS publish."""
    monkeypatch.setenv("PARSED_TRANSACTION_QUEUE_URL", aws["queue_url"])
    keys = [upload(p) for p in FIXTURES]
    sqs_event = {
        "Records": [
            {"messageId": f"m{i}", "body": json.dumps({"Records": [s3_record(k)]})}
            for i, k in enumerate(keys)
        ]
    }

    handler(sqs_event, {})

    messages = queued_messages(aws)
    assert len(messages) == len(FIXTURES)
    assert len({m["id"] for m in messages}) == len(FIXTURES)


def test_handler_without_queue_env_returns_false_and_sends_nothing(aws, monkeypatch):
    monkeypatch.delenv("PARSED_TRANSACTION_QUEUE_URL", raising=False)

    assert handler({"Records": []}, {}) is False
    assert queued_messages(aws) == []


# --------------------------------------------------------------------------
# Failure paths
#
# NOTE: these pin down the *current* behaviour, where the processor catches
# every exception and returns a 500-shaped dict instead of raising. Because
# the handler ignores that return value, SQS would treat the message as
# handled (no retry, no DLQ). When that is fixed, update these to expect an
# exception instead.
# --------------------------------------------------------------------------

def test_missing_s3_object_publishes_nothing(processor, aws):
    response = processor.handle({"Records": [s3_record("does-not-exist")]}, {})

    assert response["statusCode"] == 500
    assert queued_messages(aws) == []


def test_unparseable_email_publishes_nothing(processor, aws):
    aws["s3"].put_object(
        Bucket=BUCKET,
        Key="junk",
        Body=b"Subject: hello\n\nThis is not a bank notification.\n",
    )

    response = processor.handle({"Records": [s3_record("junk")]}, {})

    assert response["statusCode"] == 500
    assert queued_messages(aws) == []


def test_one_bad_record_does_not_block_a_good_one_before_it(processor, upload, aws):
    """Current behaviour: records are handled in order and the first failure
    aborts the rest of the batch. The good record before it is still sent."""
    good = upload(fixture_path("10ntb0ob"))

    response = processor.handle(
        {"Records": [s3_record(good), s3_record("does-not-exist"), s3_record(good)]}, {}
    )

    assert response["statusCode"] == 500
    assert len(queued_messages(aws)) == 1
