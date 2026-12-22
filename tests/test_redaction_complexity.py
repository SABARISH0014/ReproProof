import random
import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_jobs import CREDENTIAL_TEXT

from reproproof import classifier, output_safety

FIXTURES = Path(__file__).parent / "fixtures" / "classifier"
OLD_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^@\s/]+@", re.IGNORECASE)


def test_redaction_is_byte_identical_on_the_existing_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    randomizer = random.Random(23)
    fragments = ("1", ".", "-", "+", "x", "İ", "://", "u:p", "@", " ", "/")
    corpus = [
        *(
            path.read_bytes().decode("utf-8", errors="replace")
            for path in sorted(FIXTURES.iterdir())
            if path.is_file()
        ),
        *CREDENTIAL_TEXT,
        "--index-url https://user:synthetic-value@host.invalid/\n",
        "sample-wheel @ https://host.invalid/path/token=1.0.whl?token=synthetic-value",
        "sample-wheel @ https://host.invalid/path?format=wheel&password=synthetic-value",
        "Bearer synthetic-value",
        "0.-+https://u:p@host.invalid 17ssh://name@host.invalid",
        "x://x://user@host.invalid x://@host.invalid",
        *("".join(randomizer.choices(fragments, k=24)) for _ in range(300)),
    ]
    actual = [
        (
            classifier.redact(text).encode(),
            output_safety.credential_content(text.encode()),
        )
        for text in corpus
    ]
    monkeypatch.setattr(
        output_safety,
        "SECRETS",
        tuple(
            OLD_URL if pattern is output_safety.URL_CREDENTIALS else pattern
            for pattern in output_safety.SECRETS
        ),
    )
    expected = [
        (
            classifier.redact(text).encode(),
            output_safety.credential_content(text.encode()),
        )
        for text in corpus
    ]
    assert actual == expected


def test_redaction_and_detection_finish_for_long_failed_matches() -> None:
    # Isolate the timeout so a quadratic regression cannot stall the suite.
    source = """
from reproproof.classifier import redact
from reproproof.output_safety import credential_content
for fragment in ('x', '1', '.-', '@:', 'x://'):
    text = fragment * ((256 * 1024) // len(fragment))
    assert redact(text) == text
    assert not credential_content(text.encode())
"""
    try:
        subprocess.run([sys.executable, "-c", source], check=True, timeout=5)
    except subprocess.TimeoutExpired:
        pytest.fail("Redaction exceeded five seconds on bounded adversarial text")
