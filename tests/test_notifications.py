"""
Wiring tests: raw SES emails (./notifications) in moto S3 -> processor ->
`email` module -> real parser -> moto S3 (parsed JSON), plus the Lambda handler
on top.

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
PARSED_BUCKET = "parsed-test"


def s3_record(key: str, bucket: str = BUCKET) -> dict:
    return {"s3": {"bucket": {"name": bucket}, "object": {"key": key}}}


@pytest.fixture
def aws():
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        for name in (BUCKET, PARSED_BUCKET):
            s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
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
        PARSED_BUCKET,
        logging.getLogger("tests"),
    )


def stored_objects(aws) -> dict:
    """Everything in the parsed bucket: {key: (decoded json, response)}."""
    resp = aws["s3"].list_objects_v2(Bucket=PARSED_BUCKET)
    out = {}
    for item in resp.get("Contents", []):
        obj = aws["s3"].get_object(Bucket=PARSED_BUCKET, Key=item["Key"])
        out[item["Key"]] = (json.loads(obj["Body"].read().decode("utf-8")), obj)
    return out


# --------------------------------------------------------------------------
# Plumbing: S3 key decoding, handler wiring
# --------------------------------------------------------------------------

def test_s3_keys_are_url_decoded(processor, aws):
    """S3 event notifications URL-encode keys (e.g. '@' becomes %40)."""
    path = fixture_path("10ntb0ob")
    aws["s3"].put_object(Bucket=BUCKET, Key="inbox/user@example.com/msg", Body=path.read_bytes())

    tx = processor.process_record(s3_record("inbox/user%40example.com/msg"))

    assert tx.id == "016323211842COR12347"


def test_handle_writes_one_json_object_per_record(processor, upload, aws):
    keys = [upload(fixture_path("10ntb0ob")), upload(fixture_path("1ck6re50"))]

    response = processor.handle({"Records": [s3_record(k) for k in keys]}, {})

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["recordsProcessed"] == 2
    assert sorted(stored_objects(aws)) == [
        "parsed/year=2026/month=11/016312255027CPM12348.json",
        "parsed/year=2026/month=11/016323211842COR12347.json",
    ]


def test_stored_document_for_funds_transfer(processor, upload, aws):
    key = upload(fixture_path("10ntb0ob"))

    processor.handle({"Records": [s3_record(key)]}, {})

    document, obj = stored_objects(aws)["parsed/year=2026/month=11/016323211842COR12347.json"]
    assert obj["ContentType"] == "application/json"
    assert document == {
        "schema_version": 1,
        "source": {"bucket": BUCKET, "key": key},
        "transaction": {
            "timestamp": "2026-11-19T11:18:42",
            "id": "016323211842COR12347",
            "amount": 1000.0,
            "source": "xxx-x-x0000-x",
            "recipient": {
                "bank": "BANK OF AYUDHYA",
                "account": "726-1-00000-0",
                "name": "EXAMPLE NAME",
            },
            "fee": 0.0,
            "balance": 1234.56,
            "reference": "",
        },
    }


def test_thai_text_is_stored_as_utf8_not_escaped(processor, upload, aws):
    key = upload(fixture_path("0f72lr2p"))  # merchant name is in Thai

    processor.handle({"Records": [s3_record(key)]}, {})

    obj = aws["s3"].get_object(
        Bucket=PARSED_BUCKET, Key="parsed/year=2026/month=11/016312194930DQR12345.json"
    )
    assert "บริษัท ตัวอย่าง ค้าขาย" in obj["Body"].read().decode("utf-8")


def test_reprocessing_the_same_email_overwrites_instead_of_duplicating(processor, upload, aws):
    key = upload(fixture_path("10ntb0ob"))

    processor.handle({"Records": [s3_record(key)]}, {})
    first = stored_objects(aws)
    processor.handle({"Records": [s3_record(key)]}, {})
    second = stored_objects(aws)

    assert list(first) == list(second)
    assert len(second) == 1
    assert first[next(iter(first))][0] == second[next(iter(second))][0]


def test_handler_end_to_end_from_sqs_event(upload, aws, monkeypatch):
    """SQS event -> (S3 event in body) -> S3 GET -> parse -> S3 PUT, for every real email."""
    monkeypatch.setenv("PARSED_TRANSACTIONS_BUCKET", PARSED_BUCKET)
    keys = [upload(p) for p in FIXTURES]
    sqs_event = {
        "Records": [
            {"messageId": f"m{i}", "body": json.dumps({"Records": [s3_record(k)]})}
            for i, k in enumerate(keys)
        ]
    }

    handler(sqs_event, {})

    stored = stored_objects(aws)
    assert len(stored) == len(FIXTURES)
    assert {doc["source"]["key"] for doc, _ in stored.values()} == set(keys)


def test_handler_without_bucket_env_returns_false_and_writes_nothing(aws, monkeypatch):
    monkeypatch.delenv("PARSED_TRANSACTIONS_BUCKET", raising=False)

    assert handler({"Records": []}, {}) is False
    assert stored_objects(aws) == {}


# --------------------------------------------------------------------------
# Failure paths
#
# NOTE: these pin down the *current* behaviour, where the processor catches
# every exception and returns a 500-shaped dict instead of raising. Because
# the handler ignores that return value, SQS would treat the message as
# handled (no retry, no DLQ). When that is fixed, update these to expect an
# exception instead.
# --------------------------------------------------------------------------

def test_missing_s3_object_writes_nothing(processor, aws):
    response = processor.handle({"Records": [s3_record("does-not-exist")]}, {})

    assert response["statusCode"] == 500
    assert stored_objects(aws) == {}


def test_unparseable_email_writes_nothing(processor, aws):
    aws["s3"].put_object(
        Bucket=BUCKET,
        Key="junk",
        Body=b"Subject: hello\n\nThis is not a bank notification.\n",
    )

    response = processor.handle({"Records": [s3_record("junk")]}, {})

    assert response["statusCode"] == 500
    assert stored_objects(aws) == {}


def test_one_bad_record_aborts_the_rest_of_the_batch(processor, upload, aws):
    """Current behaviour: records are handled in order and the first failure
    aborts the rest of the batch. The good record before it is still handled."""
    good = upload(fixture_path("10ntb0ob"))

    response = processor.handle(
        {"Records": [s3_record(good), s3_record("does-not-exist"), s3_record(good)]}, {}
    )

    assert response["statusCode"] == 500
    assert len(stored_objects(aws)) == 1
