"""Shared credential detection for downloaded sources and published reports."""

import re

from reproproof.credential_patterns import SIGNATURES, wire_contains_credentials

PEM = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"(?:[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|[\s\S]*)",
    re.IGNORECASE,
)
ASSIGNMENT = re.compile(
    r"""(?<![^\W_]|/)(?:password|passwd|secret|token)["']?\s*+"""
    r"(?:=(?!=)|:)\s*+"
    r"""(?:"[^"\r\n]*"?|'[^'\r\n]*'?|[^\s,;}]+)""",
    re.IGNORECASE,
)
URL_CREDENTIALS = re.compile(
    r"(?<![a-z0-9+.-])(?P<prefix>[0-9+.-]*+)[a-z][a-z0-9+.-]*+://[^@\s/]++@",
    re.IGNORECASE,
)
SECRETS = (
    PEM,
    URL_CREDENTIALS,
    ASSIGNMENT,
    re.compile(
        r"\bauthorization[\"']?\s*:\s*[\"']?(?:basic|bearer)\s+[^\s\"',;}]+",
        re.IGNORECASE,
    ),
)
SENSITIVE_NAMES = frozenset(
    {"id_rsa", "id_ed25519", ".netrc", ".pypirc", ".npmrc", "credentials.json"}
)


def sensitive_path(path: str) -> bool:
    parent, _, name = path.casefold().rpartition("/")
    return (
        name in SENSITIVE_NAMES
        or name.endswith((".pem", ".key"))
        or (name == "credentials" and parent.rsplit("/", 1)[-1] == ".aws")
    )


def redact_credentials(text: str) -> str:
    for pattern in (*SECRETS, *SIGNATURES):
        # Try a scheme once per character run, preserving any leading nonletters.
        replacement = (
            r"\g<prefix>[redacted]" if pattern is URL_CREDENTIALS else "[redacted]"
        )
        text = pattern.sub(replacement, text)
    return text


def redact_split_assignments(data: bytes) -> bytes:
    """Keep line boundaries when masking an assignment that spans log lines."""
    if not re.search(rb"[\r\n][ \t]*[=:]|[=:][ \t]*[\r\n]", data):
        return data

    def redact_split(match: re.Match[str]) -> str:
        text = match[0]
        breaks = re.findall(r"[\r\n]", text)
        return "[redacted]" + "".join(breaks) if breaks else text

    return ASSIGNMENT.sub(
        redact_split, data.decode("utf-8", errors="surrogateescape")
    ).encode("utf-8", errors="surrogateescape")


def decode_log(data: bytes) -> str:
    """Recognize UTF-16 log text before secret matching and line selection."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    sample = data[:256]
    if len(sample) >= 8:
        for offset, encoding in ((1, "utf-16-le"), (0, "utf-16-be")):
            high, low = sample[offset::2], sample[1 - offset :: 2]
            if high.count(0) * 4 >= 3 * len(high) and 4 * low.count(0) < len(low):
                return data.decode(encoding, errors="replace")
    return data.decode("utf-8", errors="replace")


def credential_content(data: bytes) -> bool:
    decoded = data.decode("utf-8", errors="replace")
    if wire_contains_credentials(data) or any(rule.search(decoded) for rule in SECRETS):
        return True
    if b"\0" in data or data.startswith((b"\xff\xfe", b"\xfe\xff")):
        for encoding in ("utf-16-le", "utf-16-be"):
            text = data.decode(encoding, errors="replace").lstrip("\ufeff")
            if any(
                match.search(text) for match in SECRETS
            ) or wire_contains_credentials(text.encode("utf-8")):
                return True
    return False
