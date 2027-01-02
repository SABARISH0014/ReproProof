"""Say what a failed npm install means, from the code that npm prints."""

import re
from typing import Literal, NamedTuple

from reproproof.classifier import (
    FailureCategory,
    FailureClassification,
    _excerpt,
    _sanitize,
)
from reproproof.npm_lockfile import valid_name

CODE = re.compile(rb"^npm (?:error|ERR!) code (\S{1,60})[ \t]*\r?$", re.MULTILINE)
# Nobody reached the registry, or it gave no usable answer. Nothing of this is about the
# project. 401 and 403 are here, because the public registry needs no sign-in.
NETWORK = re.compile(
    r"E5[0-9]{2}|E401|E403|E407|E408|E429|ECONN[A-Z]+|ETIMEDOUT|EIDLETIMEOUT|ENOTFOUND"
    r"|EAI_[A-Z]+|ENETUNREACH|ENETDOWN|ENETRESET|EHOSTUNREACH|EHOSTDOWN|EADDRNOTAVAIL"
    r"|EPIPE|EPROTO|ERESPONSETIMEOUT|ETRANSFERTIMEOUT|ERR_SOCKET_[A-Z_]+"
    r"|ERR_SSL_[A-Z0-9_]+|ERR_TLS_[A-Z0-9_]+|ERR_STREAM_PREMATURE_CLOSE|UND_ERR_[A-Z_]+"
    r"|CERT_[A-Z_]+|UNABLE_TO_[A-Z_]+|FETCH_ERROR|FETCH_ABORTED|SELF_SIGNED_CERT_IN_CHAIN"
    r"|DEPTH_ZERO_SELF_SIGNED_CERT"
)
# The container itself had no space, memory or rights.
CONTAINER = frozenset(
    {"ENOSPC", "ENOMEM", "EIO", "EROFS", "EACCES", "EPERM", "EMFILE", "ENFILE", "EBUSY"}
)


# Of these, what a smaller project would not have met.
TOO_LARGE = frozenset({"ENOSPC", "ENOMEM", "EMFILE", "ENFILE"})
# Why a run has no result. Only the first three are outages, which may be repeated. The
# others would come back, so they are a real result.
Cause = Literal[
    "network", "docker", "sleep", "time", "too-large", "no-lockfile", "other"
]
OUTAGES: frozenset[Cause] = frozenset({"network", "docker", "sleep"})


class _Known(NamedTuple):
    category: FailureCategory
    rule_id: str
    package: re.Pattern[str] | None = None


_SPEC = r"(?P<name>(?:@[^@/\s']+/)?[^@/\s']+)@"
KNOWN = {
    "EBADPLATFORM": _Known(
        "platform",
        "npm.bad-platform",
        re.compile(rf"Unsupported platform for {_SPEC}"),
    ),
    "EBADENGINE": _Known(
        "runtime", "npm.bad-engine", re.compile(rf"Not compatible with .* {_SPEC}")
    ),
    "ETARGET": _Known(
        "version",
        "npm.no-version",
        re.compile(rf"No matching version found for {_SPEC}"),
    ),
    "E404": _Known("version", "npm.no-package", re.compile(rf"'{_SPEC}[^']*'")),
    "ERESOLVE": _Known("conflict", "npm.conflict"),
}
REASONS = {
    "EALLOWGIT": "A package needs another package from Git",
    "EALLOWREMOTE": "A package needs another package from an address",
    "EUSAGE": "package.json and package-lock.json do not match",
    "EINTEGRITY": "A package does not have the hash of the lockfile",
}


def _lines(stderr: bytes) -> list[str]:
    return [
        line
        for row in stderr.splitlines()
        if (line := _sanitize(row[:2048])[0]).startswith(("npm error", "npm ERR!"))
    ]


def classify_install(stderr: bytes) -> FailureClassification:
    """Classify a failed install. A rule that starts with "execution." is an outage."""
    found = CODE.findall(stderr)
    if not found:
        # npm names a code for everything that it understands.
        return FailureClassification(
            "unknown",
            "low",
            "execution.environment",
            reason="npm stopped without an error code",
        )
    code = found[-1].decode("ascii", errors="replace")
    lines = _lines(stderr[stderr.rindex(b" code " + found[-1]) :])
    excerpt = _excerpt(f"npm error code {code}", *lines[:3])
    if NETWORK.fullmatch(code) or code in CONTAINER:
        return FailureClassification(
            "unknown",
            "low",
            "execution.environment",
            excerpt,
            reason="The package registry was unreachable"
            if code not in CONTAINER
            else "The container could not write or had no space or memory",
        )
    known = KNOWN.get(code)
    if known is None:
        return FailureClassification(
            "unknown",
            "low",
            "npm.other",
            excerpt,
            reason=REASONS.get(code, "npm reported a code without a rule"),
        )
    package = None
    if known.package is not None:
        names = {
            match["name"] for line in lines for match in known.package.finditer(line)
        }
        if len(names) == 1 and valid_name(name := names.pop()):
            package = name
    return FailureClassification(
        known.category,
        "high",
        known.rule_id,
        excerpt,
        package,
        reason="Matched the error code of npm",
    )


def install_cause(stderr: bytes) -> Cause:
    """Say why an install has no result, from the last code that npm printed."""
    found = CODE.findall(stderr)
    code = found[-1].decode("ascii", errors="replace") if found else ""
    if NETWORK.fullmatch(code):
        return "network"
    return "too-large" if code in TOO_LARGE else "other"
