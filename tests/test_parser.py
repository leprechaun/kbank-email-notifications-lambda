"""
Parser tests. These start from the already-extracted email body, so there is
no AWS, no moto and no MIME handling here: just body text -> Transaction.

Bodies come from two places:
  * the real anonymised emails in ./notifications
  * small synthetic bodies (see `make_body`) for variants we have no real
    sample of yet (PromptPay, fees, references, ...)
"""
import logging
from datetime import datetime

import pytest

from kbank_email_notifications_parser.parser import Parser, Recipient, Transaction, TransactionFactory

from .emails import FIXTURES, body_of, fixture_path


@pytest.fixture
def parser():
    return Parser(TransactionFactory())


# --------------------------------------------------------------------------
# Synthetic bodies
# --------------------------------------------------------------------------

BASE_FIELDS = {
    "Transaction Date": "19/11/2026  11:18:42",
    "Transaction Number": "TX-1",
    "From Account": "xxx-x-x0000-x",
    "To Bank": "SOME BANK",
    "To Account": "111-1-11111-1",
    "Account Name": "SOME NAME",
    "Amount (THB)": "10.00",
    "Fee (THB)": "0.00",
    "Available Balance (THB)": "100.00",
}


def make_body(**overrides) -> str:
    """Build a body in the real layout: a Thai preamble, then tab-indented
    `Key: Value` lines. Pass `Key=None` (via dict unpacking) to drop a key."""
    return make_body_from({**BASE_FIELDS, **overrides})


def make_body_from(fields: dict) -> str:
    lines = [f"\t{k}: {v}" for k, v in fields.items() if v is not None]
    return (
        "เรียน ลูกค้า\n\nรายละเอียด\n\n"
        + "\n".join(lines)
        + "\n\nสอบถามข้อมูลเพิ่มเติมได้ที่:\n\t- Email: info@example.com\n"
    )


# --------------------------------------------------------------------------
# Real emails
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name[:8])
def test_every_real_email_parses_into_a_sane_transaction(parser, path):
    tx = parser.parse(body_of(path))

    assert isinstance(tx, Transaction)
    assert isinstance(tx.timestamp, datetime)
    assert tx.id
    assert tx.amount > 0
    assert tx.fee >= 0
    assert tx.balance >= 0
    assert tx.source
    assert tx.recipient.name


def test_transaction_ids_are_unique_across_real_emails(parser):
    """Matters if the transaction id becomes the durable storage key."""
    ids = [parser.parse(body_of(p)).id for p in FIXTURES]

    assert len(ids) == len(set(ids))


def test_funds_transfer(parser):
    tx = parser.parse(body_of(fixture_path("10ntb0ob")))

    assert tx == Transaction(
        timestamp=datetime(2026, 11, 19, 11, 18, 42),
        id="016323211842COR12347",
        amount=1000.0,
        source="xxx-x-x0000-x",
        recipient=Recipient(bank="BANK OF AYUDHYA", account="726-1-00000-0", name="EXAMPLE NAME"),
        fee=0.0,
        balance=1234.56,
        reference="",
    )


def test_bill_payment_to_merchant_with_account(parser):
    tx = parser.parse(body_of(fixture_path("0f72lr2p")))

    assert tx.timestamp == datetime(2026, 11, 24, 19, 49, 30)
    assert tx.id == "016312194930DQR12345"
    assert tx.amount == 70.0
    assert tx.recipient.bank is None
    assert tx.recipient.account == "KB000000000747  202611243496874"
    # The name itself contains a colon: only the first one splits key/value.
    assert "(A/C Name: EXAMPLE COMMERCE CO.,LTD.)" in tx.recipient.name


def test_bill_payment_without_recipient_account(parser):
    """Some merchant emails only carry a MERCHANTNO./REF# line, which the
    parser does not map to an account."""
    tx = parser.parse(body_of(fixture_path("1ck6re50")))

    assert tx.id == "016312255027CPM12348"
    assert tx.amount == 5.0
    assert tx.recipient == Recipient(
        bank=None, account=None, name="EXAMPLE GROUP CO.,LTD.(BRANCH 00001)"
    )


# --------------------------------------------------------------------------
# Body -> databag
# --------------------------------------------------------------------------

def test_databag_for_real_funds_transfer(parser):
    databag = parser.process_body(body_of(fixture_path("10ntb0ob")))

    assert databag == {
        "Transaction Date": "19/11/2026  11:18:42",
        "Transaction Number": "016323211842COR12347",
        "From Account": "xxx-x-x0000-x",
        "To Bank": "BANK OF AYUDHYA",
        "To Account": "726-1-00000-0",
        "Account Name": "EXAMPLE NAME",
        "Amount (THB)": "1,000.00",
        "Fee (THB)": "0.00",
        "Available Balance (THB)": "1,234.56",
    }


def test_relevant_lines_skip_thai_bullets_and_untabbed_text(parser):
    body = "\n".join(
        [
            "Untabbed English line: ignored",
            "\tKept: yes",
            "\t- Bullet: ignored",
            "\tไทย: ignored",
            "    Spaces not tab: ignored",
            "\tAlso Kept: yes",
        ]
    )

    assert parser.get_relevant_lines(body) == ["Kept: yes", "Also Kept: yes"]


def test_databag_splits_on_first_colon_only_and_strips(parser):
    databag = parser.process_body("\t  Key  :  a: b: c  \n")

    assert databag == {"Key": "a: b: c"}


def test_later_duplicate_keys_win(parser):
    """The real emails repeat each field in Thai then English. Only ASCII keys
    survive, but if a key does repeat, the last value wins."""
    databag = parser.process_body("\tKey: first\n\tKey: second\n")

    assert databag == {"Key": "second"}


# --------------------------------------------------------------------------
# Field extraction (synthetic)
# --------------------------------------------------------------------------

def test_baseline_synthetic_body_parses(parser):
    assert parser.parse(make_body()) == Transaction(
        timestamp=datetime(2026, 11, 19, 11, 18, 42),
        id="TX-1",
        amount=10.0,
        source="xxx-x-x0000-x",
        recipient=Recipient(bank="SOME BANK", account="111-1-11111-1", name="SOME NAME"),
        fee=0.0,
        balance=100.0,
        reference="",
    )


def test_thousands_separators_are_removed_from_amount_and_balance(parser):
    tx = parser.parse(
        make_body(**{"Amount (THB)": "1,234,567.89", "Available Balance (THB)": "9,876,543.21"})
    )

    assert tx.amount == 1_234_567.89
    assert tx.balance == 9_876_543.21


def test_non_zero_fee(parser):
    tx = parser.parse(make_body(**{"Fee (THB)": "25.00"}))

    assert tx.fee == 25.0


def test_reference_comes_from_transaction_no(parser):
    tx = parser.parse(make_body(**{"Transaction No.": "REF-123"}))

    assert tx.reference == "REF-123"
    assert tx.id == "TX-1"


def test_source_falls_back_to_paid_from_account(parser):
    tx = parser.parse(make_body(**{"From Account": None, "Paid From Account": "paid-from"}))

    assert tx.source == "paid-from"


def test_source_prefers_from_account_when_both_present(parser):
    tx = parser.parse(make_body(**{"Paid From Account": "paid-from"}))

    assert tx.source == "xxx-x-x0000-x"


@pytest.mark.parametrize(
    "account_fields, expected",
    [
        ({"To Account": "acc"}, "acc"),
        ({"To Account": None, "To PromptPay ID": "081-234-5678"}, "081-234-5678"),
        ({"To Account": None, "MerchantID": "KB0001"}, "KB0001"),
        ({"To Account": "acc", "To PromptPay ID": "pp", "MerchantID": "m"}, "acc"),
        ({"To Account": None}, None),
    ],
    ids=["account", "promptpay", "merchant-id", "account-wins", "none-available"],
)
def test_recipient_account_fallbacks(parser, account_fields, expected):
    tx = parser.parse(make_body(**account_fields))

    assert tx.recipient.account == expected


@pytest.mark.parametrize(
    "name_fields, expected",
    [
        ({"Account Name": "acct-name"}, "acct-name"),
        ({"Account Name": None, "Received Name": "received"}, "received"),
        ({"Account Name": None, "Company Name": "company"}, "company"),
        ({"Account Name": "acct-name", "Received Name": "r", "Company Name": "c"}, "acct-name"),
    ],
    ids=["account-name", "received-name", "company-name", "account-name-wins"],
)
def test_recipient_name_fallbacks(parser, name_fields, expected):
    tx = parser.parse(make_body(**name_fields))

    assert tx.recipient.name == expected


def test_to_bank_is_optional(parser):
    tx = parser.parse(make_body(**{"To Bank": None}))

    assert tx.recipient.bank is None


def test_promptpay_style_transfer(parser):
    tx = parser.parse(
        make_body(
            **{
                "To Bank": None,
                "To Account": None,
                "Account Name": None,
                "To PromptPay ID": "081-234-5678",
                "Received Name": "SOMEONE",
            }
        )
    )

    assert tx.recipient == Recipient(bank=None, account="081-234-5678", name="SOMEONE")


def test_values_are_typed_not_strings(parser):
    tx = parser.parse(make_body())

    assert isinstance(tx.timestamp, datetime)
    assert isinstance(tx.amount, float)
    assert isinstance(tx.fee, float)
    assert isinstance(tx.balance, float)


# --------------------------------------------------------------------------
# Failure modes
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "missing, error, match",
    [
        ("Transaction Number", KeyError, "Transaction Number"),
        ("Fee (THB)", KeyError, "Fee"),
        ("Available Balance (THB)", KeyError, "Available Balance"),
        ("Transaction Date", Exception, "Could not extract: timestamp"),
        # get_amount is (mis)labelled "timestamp" in the library's message.
        ("Amount (THB)", Exception, "Could not extract"),
        ("From Account", Exception, "Could not extract: source"),
        ("Account Name", Exception, "Could not extract: to_name"),
    ],
)
def test_missing_required_field_raises(parser, missing, error, match):
    with pytest.raises(error, match=match):
        parser.parse(make_body(**{missing: None}))


@pytest.mark.parametrize(
    "field, bad_value",
    [
        ("Transaction Date", "2026-11-19 11:18:42"),
        ("Amount (THB)", "ten"),
        ("Fee (THB)", "free"),
        ("Available Balance (THB)", "n/a"),
    ],
)
def test_malformed_values_raise(parser, field, bad_value):
    with pytest.raises(Exception):
        parser.parse(make_body(**{field: bad_value}))


def test_body_with_no_fields_raises(parser):
    # The timestamp is the first field extracted, so that is what is reported.
    with pytest.raises(Exception, match="Could not extract: timestamp"):
        parser.parse("Just some text.\nNo fields here.\n")


def test_empty_body_raises(parser):
    with pytest.raises(Exception, match="Could not extract: timestamp"):
        parser.parse("")


def test_failed_parse_logs_a_warning_with_the_databag(parser, caplog):
    with caplog.at_level(logging.WARNING, logger="Parser"):
        with pytest.raises(KeyError):
            parser.parse(make_body(**{"Fee (THB)": None}))

    assert any("Failed to parse" in r.getMessage() for r in caplog.records)
    assert any("Transaction Number" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------
# Quirks worth knowing about. These pin down CURRENT behaviour of the
# dependency; if the parser is made more tolerant, update or remove them.
# --------------------------------------------------------------------------

def test_tab_indented_ascii_line_without_a_colon_crashes_parsing(parser):
    with pytest.raises(ValueError):
        parser.parse(make_body() + "\tNot a key value pair\n")


def test_blank_tab_only_line_crashes_parsing(parser):
    with pytest.raises(IndexError):
        parser.parse(make_body() + "\t\n")
