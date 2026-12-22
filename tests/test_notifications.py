"""
Wiring tests: raw SES emails (./notifications) in moto S3 -> processor ->
`email` module -> real parser, plus the Lambda handler on top.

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
from kbank_email_notifications_parser.parser import Parser, TransactionFactory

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
        yield {"s3": s3}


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
        aws["s3"],
        logging.getLogger("tests"),
    )


# --------------------------------------------------------------------------
# Plumbing: S3 key decoding, handler wiring
# --------------------------------------------------------------------------

def test_s3_keys_are_url_decoded(processor, aws):
    """S3 event notifications URL-encode keys (e.g. '@' becomes %40)."""
    path = fixture_path("10ntb0ob")
    aws["s3"].put_object(Bucket=BUCKET, Key="inbox/user@example.com/msg", Body=path.read_bytes())

    tx = processor.process_record(s3_record("inbox/user%40example.com/msg"))

    assert tx.id == "016323211842COR12347"


def test_handle_processes_each_record(processor, upload, caplog):
    keys = [upload(fixture_path("10ntb0ob")), upload(fixture_path("1ck6re50"))]

    with caplog.at_level(logging.INFO, logger="tests"):
        response = processor.handle({"Records": [s3_record(k) for k in keys]}, {})

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["recordsProcessed"] == 2
    logged = caplog.text
    assert "016323211842COR12347" in logged
    assert "016312255027CPM12348" in logged


def test_handler_end_to_end_from_sqs_event(upload, caplog):
    """SQS event -> (S3 event in body) -> S3 GET -> parse, for every real email."""
    keys = [upload(p) for p in FIXTURES]
    sqs_event = {
        "Records": [
            {"messageId": f"m{i}", "body": json.dumps({"Records": [s3_record(k)]})}
            for i, k in enumerate(keys)
        ]
    }

    with caplog.at_level(logging.INFO):
        handler(sqs_event, {})

    assert caplog.text.count("Parsed transaction") == len(FIXTURES)
    assert "Error processing event" not in caplog.text


# --------------------------------------------------------------------------
# Failure paths
#
# NOTE: these pin down the *current* behaviour, where the processor catches
# every exception and returns a 500-shaped dict instead of raising. Because
# the handler ignores that return value, SQS would treat the message as
# handled (no retry, no DLQ). When that is fixed, update these to expect an
# exception instead.
# --------------------------------------------------------------------------

def test_missing_s3_object_is_reported_as_a_failure(processor, caplog):
    with caplog.at_level(logging.INFO, logger="tests"):
        response = processor.handle({"Records": [s3_record("does-not-exist")]}, {})

    assert response["statusCode"] == 500
    assert "Parsed transaction" not in caplog.text


def test_unparseable_email_is_reported_as_a_failure(processor, aws, caplog):
    aws["s3"].put_object(
        Bucket=BUCKET,
        Key="junk",
        Body=b"Subject: hello\n\nThis is not a bank notification.\n",
    )

    with caplog.at_level(logging.INFO, logger="tests"):
        response = processor.handle({"Records": [s3_record("junk")]}, {})

    assert response["statusCode"] == 500
    assert "Parsed transaction" not in caplog.text


def test_one_bad_record_aborts_the_rest_of_the_batch(processor, upload, caplog):
    """Current behaviour: records are handled in order and the first failure
    aborts the rest of the batch. The good record before it is still handled."""
    good = upload(fixture_path("10ntb0ob"))

    with caplog.at_level(logging.INFO, logger="tests"):
        response = processor.handle(
            {"Records": [s3_record(good), s3_record("does-not-exist"), s3_record(good)]}, {}
        )

    assert response["statusCode"] == 500
    assert caplog.text.count("Parsed transaction") == 1
