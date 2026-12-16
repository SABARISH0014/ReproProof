"""Shared signatures for credential material that must stay out of evidence."""

import json
import re

CREDENTIAL_PATTERNS = {
    "API key": (
        r"\b(?:AIza[0-9A-Za-z_-]{30,}|gsk_[0-9A-Za-z]{20,}|sk-or-v1-[\w-]{20,}"
        r"|sk-(?:ant|proj)-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}"
        r"|github_pat_[0-9A-Za-z_]{20,}|AKIA[0-9A-Z]{16}|xox[bp]-[0-9A-Za-z-]{10,})\b"
    ),
    "bearer token": r"\bbearer[ \t]+[A-Za-z0-9._~+/\-]+=*(?=\s|$|[^A-Za-z0-9._~+/\-=])",
}
SIGNATURES = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in CREDENTIAL_PATTERNS.values()
)


class CredentialRejected(ValueError):
    """The job envelope contains a credential signature."""


def contains_credentials(value: object) -> bool:
    if isinstance(value, str):
        return any(pattern.search(value) for pattern in SIGNATURES)
    if isinstance(value, dict):
        return any(
            contains_credentials(key) or contains_credentials(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_credentials(item) for item in value)
    return False


def wire_contains_credentials(data: bytes) -> bool:
    if contains_credentials(data.decode("latin-1")):
        return True
    try:
        return contains_credentials(json.loads(data))
    except ValueError:
        return False
