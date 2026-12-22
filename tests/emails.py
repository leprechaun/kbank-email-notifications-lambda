"""Helpers for loading the anonymised raw emails in ./notifications."""
import email
from pathlib import Path

NOTIFICATIONS_DIR = Path(__file__).parent.parent / "notifications"

FIXTURES = sorted(
    p for p in NOTIFICATIONS_DIR.iterdir() if p.is_file() and not p.name.startswith(".")
)
assert FIXTURES, f"no fixture emails found in {NOTIFICATIONS_DIR}"


def fixture_path(prefix: str) -> Path:
    """Look a fixture up by (unique) filename prefix."""
    matches = [p for p in FIXTURES if p.name.startswith(prefix)]
    assert len(matches) == 1, f"{prefix!r} matched {len(matches)} fixtures"
    return matches[0]


def body_of(path: Path) -> str:
    """The email body exactly as the processor hands it to the parser."""
    return str(email.message_from_string(path.read_text()).get_payload())
