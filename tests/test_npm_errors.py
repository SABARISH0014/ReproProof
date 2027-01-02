"""What the errors of npm mean. The files named real-*.log come from real containers."""

from pathlib import Path

import pytest

from reproproof.npm_errors import classify_install

LOGS = Path(__file__).parent / "fixtures" / "npm"
OUTAGE = "execution.environment"


@pytest.mark.parametrize(
    ("name", "category", "rule", "package"),
    [
        ("bad-platform", "platform", "npm.bad-platform", "fsevents"),
        ("no-version", "version", "npm.no-version", "is-number"),
        ("no-package", "version", "npm.no-package", "@reproproof-none/no-such-x1"),
        ("conflict", "conflict", "npm.conflict", None),
        ("lock-mismatch", "unknown", "npm.other", None),
        ("wrong-hash", "unknown", "npm.other", None),
        ("no-network", "unknown", OUTAGE, None),
    ],
)
def test_real_logs(name: str, category: str, rule: str, package: str | None) -> None:
    found = classify_install((LOGS / f"real-npm-{name}.log").read_bytes())
    assert (found.category, found.rule_id, found.package) == (category, rule, package)
    assert found.excerpt and found.reason


def test_every_recorded_log_is_used() -> None:
    assert len(list(LOGS.glob("real-npm-*.log"))) == 7


@pytest.mark.parametrize(
    "code",
    [
        "E500",
        "E503",
        "E401",
        "E403",
        "E408",
        "E429",
        "ECONNRESET",
        "ECONNREFUSED",
        "ETIMEDOUT",
        "ENOTFOUND",
        "EAI_AGAIN",
        "EHOSTDOWN",
        "ERR_SOCKET_TIMEOUT",
        "CERT_HAS_EXPIRED",
        "EIDLETIMEOUT",
        "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
        "ENOSPC",
        "ENOMEM",
        "EACCES",
    ],
)
def test_an_outage_is_never_a_failure_of_the_project(code: str) -> None:
    for prefix in ("npm error", "npm ERR!"):
        log = f"{prefix} code {code}\r\n{prefix} something\r\n".encode()
        assert classify_install(log).rule_id == OUTAGE


@pytest.mark.parametrize("log", [b"", b"Segmentation fault", b"x npm error code E404"])
def test_an_end_without_a_code_is_an_outage(log: bytes) -> None:
    assert classify_install(log).rule_id == OUTAGE


def test_the_last_code_counts_and_a_strange_name_is_left_out() -> None:
    log = (
        b"npm error code ENOTFOUND\nnpm error code EBADPLATFORM\n"
        b"npm error notsup Unsupported platform for ../../x@1.0.0: wanted {}\n"
    )
    found = classify_install(log)
    assert (found.rule_id, found.package) == ("npm.bad-platform", None)
    line = b"npm error notsup Unsupported platform for %s@1.0.0: wanted\n"
    assert classify_install(log + line % b"a").package == "a"
    assert classify_install(log + line % b"a" + line % b"b").package is None


def test_a_key_in_the_log_is_hidden() -> None:
    log = b"npm error code E404\nnpm error 404 token=abcdefghijklmnop\n"
    assert "abcdefghijklmnop" not in classify_install(log).excerpt
