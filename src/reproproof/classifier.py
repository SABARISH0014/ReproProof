"""Deterministic classification of bounded execution evidence."""

import re
from dataclasses import dataclass, replace
from typing import Literal

from reproproof.contracts import Ecosystem, ExecutionResult, JobState
from reproproof.credential_patterns import contains_credentials
from reproproof.output_safety import (
    decode_log,
    redact_credentials,
    redact_split_assignments,
)

MAX_LOG_BYTES = 256 * 1024
MAX_LINE_BYTES = 2048
MAX_EXCERPT = 300
MAX_PACKAGE = 128

FailureCategory = Literal[
    "version", "platform", "runtime", "conflict", "build", "unknown"
]
Confidence = Literal["high", "medium", "low"]
RuleRole = Literal[
    "diagnostic", "resolver", "ignored", "wrapper", "metadata", "collecting"
]
NO_DISTRIBUTIONS_RULE = "evidence.no-distributions"

ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*+[ -/]*+[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x90\x9c\x9d]*+(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b[PX^_]|\x90)[^\x1b\x90\x9c\x9d]*+(?:\x1b\\|\x9c)"
    r"|\x1b[()][A-Za-z0-9]|(?:\x1b)[78=>]"
)
CONTROLS: dict[int, str | None] = dict.fromkeys((*range(32), *range(127, 160)))
CONTROLS[9] = " "
PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*+", re.ASCII)
SEPARATORS = re.compile(r"[-_.]++")
LOCAL_REDACTIONS = (
    re.compile(r"https?://[^@\s/]++@", re.IGNORECASE),
    re.compile(r"\b(?:glpat-[A-Za-z0-9_-]++|hf_[A-Za-z0-9]++)\b"),
)
COMPILER_LOCATION = r"(?:[a-z]:)?[^\s:\n]{1,160}:[0-9]{1,8}(?::[0-9]{1,8})?:\s*+"
ARCH_DIAGNOSTIC = (
    r"(?:wrong ELF class: ELFCLASS(?:32|64)|bad CPU type in executable|incompatible architecture"
    r"|architecture mismatch|wrong architecture|no compatible wheel for (?:this |the )?(?:architecture|CPU|ABI))\b"
)


@dataclass(frozen=True)
class FailureClassification:
    category: FailureCategory
    confidence: Confidence
    rule_id: str
    excerpt: str = ""
    package: str | None = None
    other_candidates: tuple[FailureCategory, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class _Rule:
    rule_id: str
    category: FailureCategory
    specificity: int
    pattern: re.Pattern[str]
    role: RuleRole = "diagnostic"


def _rule(
    rule_id: str,
    category: FailureCategory,
    specificity: int,
    pattern: str,
    *,
    role: RuleRole = "diagnostic",
) -> _Rule:
    return _Rule(
        rule_id,
        category,
        specificity,
        re.compile(pattern, re.IGNORECASE),
        role,
    )


def _ignored_pin(ignored: str, version: str) -> bool:
    entries = ignored.lower().partition("python version:")[2].split(";")
    return any(
        entry.split(maxsplit=2)[:2] == [version.lower(), "requires-python"]
        for entry in entries
    )


RULES: dict[Ecosystem, tuple[_Rule, ...]] = {
    "python": (
        _rule(
            "pip.python-incompatible",
            "runtime",
            3,
            r"^(?:error: )?(?:package ['\"](?P<package>[^'\"]{1,140})['\"] )?requires a different python\b",
        ),
        _rule(
            "pip.python-constraint",
            "runtime",
            3,
            r"^(?:error: )?(?:requires-python|python_requires)\s{0,12}[:=].{0,180}\b(?:not compatible|not satisfied|too old|too new)\b"
            r"|^(?:error: )?(?:the )?python (?:interpreter |runtime |version )?is too (?:old|new)\b",
        ),
        _rule(
            "pip.ignored-python-versions",
            "runtime",
            2,
            r"^(?:error: )?ignored the following versions that require a different python version:",
            role="ignored",
        ),
        _rule(
            "pip.unsupported-wheel",
            "platform",
            3,
            r"^(?:(?:error|warning): )?(?:(?=(?P<package>[a-z0-9][a-z0-9._]{0,127})-))?"
            r"\S{1,240}\.whl is not a supported wheel on this platform\b",
        ),
        _rule(
            "pip.architecture-mismatch",
            "platform",
            3,
            rf"^(?:(?:error|importerror|oserror):\s*+(?:[^\n]{{1,160}}:\s*+)?"
            rf"|cannot execute binary file:\s*+(?:exec format error:\s*+)?){ARCH_DIAGNOSTIC}",
        ),
        _rule(
            "pip.resolution-impossible",
            "conflict",
            3,
            r"^(?:error: )?resolutionimpossible\b",
        ),
        _rule(
            "pip.conflicting-dependencies",
            "conflict",
            3,
            r"^(?:error: )?(?:cannot install [^\n]{1,240} because these package versions have )?conflicting dependencies\b",
        ),
        _rule(
            "pip.compiler-fatal",
            "build",
            3,
            rf"^(?:{COMPILER_LOCATION}|error:\s*+)?fatal error:",
        ),
        _rule(
            "pip.linker-error",
            "build",
            3,
            r"^(?:(?:[a-z]:)?[^\s:\n]{0,160}[/\\])?(?:ld(?:\.exe)?|ld\.lld):\s*+"
            r"(?:cannot find -l[a-z0-9_+.-]{1,80}|library not found|(?:[^\n]{1,160}: )?undefined reference to)\b"
            r"|^clang(?:\+\+)?: error: linker command failed\b|^undefined symbols for architecture\b",
        ),
        _rule(
            "pip.compiler-command",
            "build",
            3,
            r"""^error: command ['"](?:[^'"]{0,160}[/\\])?(?:gcc|g\+\+|clang(?:\+\+)?|cc|c\+\+|cl(?:\.exe)?|ld(?:\.exe)?)['"] failed\b""",
        ),
        _rule(
            "pip.compiler-source-error",
            "build",
            3,
            rf"^{COMPILER_LOCATION}error:",
        ),
        _rule(
            "pip.wheel-build-failed",
            "build",
            2,
            r"^(?:error: )?failed building wheel for (?P<package>.*)$",
        ),
        _rule(
            "pip.installable-wheels-failed",
            "build",
            2,
            r"^(?:(?:error:|×)\s*+)?failed to build installable wheels for some pyproject\.toml based projects\b"
            r"|^error: failed-wheel-build-for-install\b",
        ),
        _rule(
            "pip.collecting-pin",
            "build",
            0,
            r"^collecting (?P<package>[^ \t]{1,260}==[^ \t]{1,128})(?:\s|$)",
            role="collecting",
        ),
        _rule(
            "pip.metadata-generation-failed",
            "build",
            2,
            r"^preparing metadata \(pyproject\.toml\)(?::| \.\.\.)\s*finished with status 'error'$",
            role="metadata",
        ),
        _rule(
            "pip.metadata-failure-wrapper",
            "build",
            0,
            r"^error: metadata-generation-failed\b",
            role="wrapper",
        ),
        _rule(
            "pip.subprocess-failure",
            "build",
            0,
            r"^error: subprocess-exited-with-error\b",
            role="wrapper",
        ),
        _rule(
            "pip.no-distribution",
            "version",
            1,
            r"^(?:error: )?no matching distribution found for (?P<package>.*)$",
            role="resolver",
        ),
        _rule(
            "pip.no-version",
            "version",
            1,
            r"^(?:error: )?could not find a version that satisfies the requirement (?P<package>.*)$",
            role="resolver",
        ),
    ),
}

INFRASTRUCTURE = (
    (
        "execution.timeout",
        re.compile(
            r"\b(?:timed out|timeoutexpired|readtimeouterror|connection timeout|context deadline exceeded)\b"
            r"|^(?:error: )?timeout\b",
            re.IGNORECASE,
        ),
    ),
    (
        "execution.oom",
        re.compile(
            r"\b(?:oomkilled|oom[ -]kill(?:ed)?|out of memory|memory cgroup out of memory)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "execution.environment",
        re.compile(
            r"^(?:docker(?:\.exe)?:|error response from daemon:|cannot connect to the docker daemon|qemu(?:-[a-z0-9_]+)?:)"
            r"|\b(?:binfmt(?:_misc)?|unregistered emulator)\b[^\n]{0,100}\b(?:not registered|exec format error|unavailable)\b"
            r"|\b(?:exec format error|illegal instruction)\b[^\n]{0,100}\b(?:unregistered emulator|binfmt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "execution.interrupted",
        re.compile(
            r"^(?:killed(?:\s+\(core dumped\))?|terminated|keyboardinterrupt|(?:fatal python error: )?segmentation fault(?:\s+\(core dumped\))?)\s*$"
            r"|\b(?:got signal SIGKILL|uncaught target signal)\b",
            re.IGNORECASE,
        ),
    ),
)
AMBIGUOUS_EXECUTION = re.compile(
    r"\b(?:exec format error|illegal instruction)\b", re.IGNORECASE
)
INFRASTRUCTURE_CLASSES = {
    "dockererror": "execution.environment",
    "infrastructureerror": "execution.environment",
    "killed": "execution.interrupted",
    "oomkilled": "execution.oom",
    "outofmemory": "execution.oom",
    "timeout": "execution.timeout",
    "timeouterror": "execution.timeout",
    "timeoutexpired": "execution.timeout",
}


def _sanitize(raw: bytes) -> tuple[str, bool]:
    original = raw.decode("utf-8", errors="replace")
    without_ansi = ANSI.sub("", original).replace("\t", " ")
    clean = without_ansi.translate(CONTROLS)
    if not clean.isascii():
        clean = "".join(char for char in clean if char.isprintable())
    return clean.strip(), without_ansi != clean or "\ufffd" in original


def _package(value: str | None, unsafe: bool) -> str | None:
    if value is None or unsafe:
        return None
    match = PACKAGE.match(value.lstrip())
    if match is None:
        return None
    name = match[0]
    tail = match.string[match.end() :].lstrip()
    if (
        len(name) > MAX_PACKAGE
        or not name[-1].isalnum()
        or (tail and tail[0] not in "([<>=!~;")
        or contains_credentials(name)
        or redact(name) != name
    ):
        return None
    return SEPARATORS.sub("-", name).lower()


def redact(text: str) -> str:
    text = redact_credentials(text)
    for signature in LOCAL_REDACTIONS:
        text = signature.sub("[redacted]", text)
    return text


def _excerpt(*lines: str) -> str:
    return redact("\n".join(lines))[:MAX_EXCERPT]


def sanitized_log(log: bytes, *additional_streams: bytes) -> str:
    """Bound and sanitize log evidence before persistence."""
    decoded = "\n".join(
        decode_log(stream[-MAX_LOG_BYTES:]) for stream in (log, *additional_streams)
    )
    safe = redact_credentials(ANSI.sub("", decoded))
    lines, _ = _bounded_lines(safe.encode("utf-8"))
    return _excerpt(*(line for line, _ in lines[-4:]))


@dataclass(frozen=True)
class _Match:
    rule: _Rule
    line: str
    package: str | None
    index: int
    requirement: str | None


VERSION_LIST = re.compile(
    r"\(from versions: (?P<versions>[^)]{1,1800})\)$", re.IGNORECASE
)
VERSION_TOKEN = re.compile(r"[a-z0-9][a-z0-9.!_+-]{0,127}\Z", re.IGNORECASE)
TERMINAL_ERROR = re.compile(
    r"^(?:error:|× failed to build|× encountered error while generating package metadata\.|╰─> see above for output\.)",
    re.IGNORECASE,
)
LEGACY_SUCCESS = re.compile(
    r"^running setup\.py install for .{1,160}\bdone$", re.IGNORECASE
)


def _pin(match: _Match) -> tuple[str, str] | None:
    if match.package is None or match.requirement is None:
        return None
    name, operator, rest = match.requirement.partition("==")
    token = rest.split(maxsplit=1)
    if (
        operator
        and PACKAGE.fullmatch(name.strip())
        and token
        and VERSION_TOKEN.fullmatch(token[0])
    ):
        return match.package, token[0]
    return None


def _available_versions(match: _Match) -> bool:
    suffix = VERSION_LIST.search(match.line)
    if suffix is None:
        return False
    versions = suffix["versions"].split(",")
    return all(
        version.strip().lower() != "none" and VERSION_TOKEN.fullmatch(version.strip())
        for version in versions
    )


def _corroborated_runtime(terminal: list[_Match]) -> list[_Match]:
    searches = [match for match in terminal if match.rule.rule_id == "pip.no-version"]
    misses = [
        match for match in terminal if match.rule.rule_id == "pip.no-distribution"
    ]
    if len(searches) != 1 or len(misses) != 1:
        return []
    search, miss = searches[0], misses[0]
    pin = _pin(search)
    if pin is None or _pin(miss) != pin or search.index + 1 != miss.index:
        return []
    return [
        replace(match, package=pin[0])
        for match in terminal
        if match.rule.role == "ignored"
        and match.index + 1 == search.index
        and _ignored_pin(match.line, pin[1])
    ]


def _corroborated_metadata(
    matches: list[_Match], terminal: list[_Match]
) -> _Match | None:
    if not any(match.rule.role == "wrapper" for match in terminal):
        return None
    collecting = None
    failed = None
    for match in matches:
        if match.rule.role == "collecting":
            collecting = _pin(match)
            failed = None
        elif match.rule.role == "metadata":
            failed = replace(match, package=collecting[0] if collecting else None)
    return failed


# pip prints the context of an error on a line that starts with this.
DETAIL_PREFIX = "╰─>"


def _bounded_lines(
    log: str | bytes, *, reject_long_lines: bool = False, keep_details: bool = False
) -> tuple[list[tuple[str, bool]], bool]:
    raw = log[-MAX_LOG_BYTES - 1 :]
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="replace")
    truncated = len(log) > MAX_LOG_BYTES or len(raw) > MAX_LOG_BYTES
    if len(raw) > MAX_LOG_BYTES:
        previous, raw = raw[-MAX_LOG_BYTES - 1], raw[-MAX_LOG_BYTES:]
        if previous not in b"\r\n":
            boundary = re.search(rb"[\r\n]", raw)
            raw = raw[boundary.end() :] if boundary is not None else b""
    lines: list[tuple[str, bool]] = []
    for row in redact_split_assignments(raw).splitlines():
        if len(row) < 6 and row.isalpha():
            # Preserve a boundary without storing each short progress record.
            if not lines or lines[-1][0] != "?":
                lines.append(("?", False))
            continue
        if len(row) > MAX_LINE_BYTES:
            truncated = True
            if reject_long_lines:
                # Keep the boundary so an omitted row cannot join two blocks.
                lines.append(("?", True))
                continue
            row = row[:MAX_LINE_BYTES]
            # Discard a partial final token before exposing text from a clipped line.
            if not row[-1:].isspace():
                parts = row.rsplit(None, 1)
                row = parts[0] if len(parts) == 2 else b""
        line, unsafe = _sanitize(row)
        if (
            line
            and not line.lower().startswith(
                ("warning:", "deprecation:", "[notice]", "note:", "hint:")
            )
            and (keep_details or not line.startswith(DETAIL_PREFIX))
        ):
            lines.append((line, unsafe))
    return lines, truncated


def _terminal_start(lines: list[tuple[str, bool]]) -> int:
    start = len(lines) - 1
    if start >= 0 and TERMINAL_ERROR.match(lines[start][0]):
        while start > 0 and TERMINAL_ERROR.match(lines[start - 1][0]):
            start -= 1
    return start


def _unknown(
    rule_id: str,
    reason: str,
    *,
    excerpt: str = "",
    candidates: tuple[FailureCategory, ...] = (),
    package: str | None = None,
) -> FailureClassification:
    return FailureClassification(
        "unknown",
        "low",
        rule_id,
        excerpt,
        package if rule_id == NO_DISTRIBUTIONS_RULE else None,
        other_candidates=candidates,
        reason=reason,
    )


def classify(
    result_or_log: ExecutionResult | str | bytes, ecosystem: Ecosystem
) -> FailureClassification:
    """Classify a failed result or an unstructured log without side effects."""
    if isinstance(result_or_log, ExecutionResult):
        code = result_or_log.exit_code
        if code == 0:
            raise ValueError("Exit code zero is not a failure")
        if result_or_log.state == JobState.UNAVAILABLE:
            return _unknown(
                "execution.environment", "The execution environment was unavailable"
            )
        if (
            code is None
            or code < 0
            or 128 < code <= 192
            or 0xC0000000 <= code <= 0xFFFFFFFF
            or result_or_log.state == JobState.CANCELLED
        ):
            return _unknown(
                "execution.interrupted",
                "Execution was interrupted or had no observed exit code",
            )
        infrastructure_class = INFRASTRUCTURE_CLASSES.get(
            (result_or_log.failure_class or "").casefold()
        )
        if infrastructure_class is not None:
            return _unknown(
                infrastructure_class,
                "Execution was interrupted or the environment failed",
            )
        log: str | bytes = result_or_log.logs
    else:
        log = result_or_log

    lines, truncated = _bounded_lines(log)
    result = _classify_lines(lines, ecosystem)
    if truncated:
        result = replace(
            result,
            confidence="medium" if result.confidence == "high" else result.confidence,
            reason=f"{result.reason}. Log or line truncated",
        )
    return result


def _classify_lines(
    lines: list[tuple[str, bool]], ecosystem: Ecosystem
) -> FailureClassification:
    rules = RULES.get(ecosystem, ())
    matches: list[_Match] = []
    infrastructure: tuple[str, str] | None = None
    ambiguous_execution = ""
    recovered = -1
    terminal_start = _terminal_start(lines)
    for index, (line, unsafe) in enumerate(lines):
        if len(line) < 6:
            continue
        if LEGACY_SUCCESS.match(line):
            recovered = index
        if infrastructure is None:
            for rule_id, pattern in INFRASTRUCTURE:
                if pattern.search(line):
                    infrastructure = (rule_id, line)
                    break
        if not ambiguous_execution and AMBIGUOUS_EXECUTION.search(line):
            ambiguous_execution = line
        for rule in rules:
            if hit := rule.pattern.search(line):
                requirement = hit.groupdict().get("package")
                matches.append(
                    _Match(
                        rule, line, _package(requirement, unsafe), index, requirement
                    )
                )

    terminal = [match for match in matches if match.index >= terminal_start]
    last_resolver = max(
        (match.index for match in terminal if match.rule.role == "resolver"),
        default=-1,
    )
    eligible = [
        match
        for match in terminal
        if (
            match.rule.role == "diagnostic"
            and (
                match.rule.category != "build"
                or match.index > max(recovered, last_resolver)
            )
        )
        or (match.rule.role == "resolver" and _available_versions(match))
    ]
    eligible.extend(_corroborated_runtime(terminal))
    if last_resolver < 0 and (metadata := _corroborated_metadata(matches, terminal)):
        eligible.append(metadata)
    terminals = {match.rule.category for match in eligible}
    if (
        last_resolver < 0
        and not terminals - {"build"}
        and any(match.rule.role == "wrapper" for match in terminal)
    ):
        terminals.add("build")
    eligible.extend(
        match
        for match in matches
        if match.index < terminal_start
        and match.rule.role == "diagnostic"
        and match.rule.category in terminals
        and (match.rule.category != "build" or match.index > recovered)
    )
    ranked = sorted(
        eligible,
        key=lambda match: (-match.rule.specificity, match.rule.rule_id, -match.index),
    )
    observed_categories = [match.rule.category for match in ranked]
    observed_categories.extend(
        match.rule.category
        for match in matches
        if match.rule.role in ("diagnostic", "resolver")
    )
    unresolved = [
        match
        for match in terminal
        if match.rule.role == "resolver" and not _available_versions(match)
    ]
    if unresolved and "version" not in terminals:
        observed_categories.extend(("version", "platform"))
    candidates = tuple(dict.fromkeys(observed_categories))
    if infrastructure is not None:
        rule_id, line = infrastructure
        return _unknown(
            rule_id,
            "Execution was interrupted or the environment failed",
            excerpt=_excerpt(line),
            candidates=candidates,
        )
    if ambiguous_execution and "platform" not in terminals:
        return _unknown(
            "execution.ambiguous-architecture",
            "Execution failed without evidence distinguishing architecture from the environment",
            excerpt=_excerpt(ambiguous_execution),
            candidates=candidates,
        )
    if not ranked:
        if unresolved:
            names = {match.package for match in unresolved}
            return _unknown(
                NO_DISTRIBUTIONS_RULE,
                "The resolver miss supplied no available versions",
                excerpt=_excerpt(unresolved[-1].line),
                candidates=candidates,
                package=unresolved[-1].package if len(names) == 1 else None,
            )
        weak = [match for match in matches if match.rule.role == "diagnostic"]
        return _unknown(
            "evidence.insufficient",
            "No terminal diagnostic corroborated the failure",
            excerpt=_excerpt(weak[-1].line) if weak else "",
            candidates=candidates,
        )

    winner = ranked[0]
    peers = {
        match.rule.category
        for match in ranked
        if match.rule.specificity == winner.rule.specificity
    }
    if len(peers) > 1:
        evidence: dict[FailureCategory, str] = {}
        for match in ranked:
            if (
                match.rule.category in peers
                and match.rule.specificity == winner.rule.specificity
            ):
                evidence.setdefault(match.rule.category, match.line)
        return _unknown(
            "evidence.ambiguous",
            "Different categories matched at equal specificity",
            excerpt=_excerpt(*evidence.values()),
            candidates=candidates,
        )
    return FailureClassification(
        winner.rule.category,
        "high" if winner.rule.specificity == 3 else "medium",
        winner.rule.rule_id,
        _excerpt(winner.line),
        winner.package,
        tuple(category for category in candidates if category != winner.rule.category),
        "Matched a specific diagnostic"
        if winner.rule.specificity == 3
        else "Matched a general diagnostic",
    )
