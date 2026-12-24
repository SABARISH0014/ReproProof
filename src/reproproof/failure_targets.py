"""Bounded Python failure evidence and offline manifest attribution."""

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)

from reproproof.adapters.python import parse_requirement
from reproproof.classifier import (
    COMPILER_LOCATION,
    DETAIL_PREFIX,
    LEGACY_SUCCESS,
    MAX_PACKAGE,
    NO_DISTRIBUTIONS_RULE,
    TERMINAL_ERROR,
    VERSION_LIST,
    Confidence,
    FailureCategory,
    FailureClassification,
    _bounded_lines,
    redact,
)
from reproproof.dependency_graph import (
    AttributionStatus,
    DependencyGraph,
    GraphErrorReason,
    GraphInputError,
    ManifestRow,
)
from reproproof.search_control import CapacityExceeded
from reproproof.search_patch import DESTINATION, is_edit_allowlist
from reproproof.search_trace import Action, Reason, SearchTrace

MAX_REQUIREMENTS = 16
MAX_SPECIFIER = 256
MAX_NAME_SPELLINGS = 256

Precision = Literal["exact", "inferred", "unknown"]


class ToolingReason(StrEnum):
    WHEEL_BUILD = "wheel_build"
    SUBPROCESS = "build_subprocess"
    METADATA = "build_metadata"
    BUILD_REQUIREMENTS = "build_requirements"
    COMPILER_FAILED = "compiler_failed"
    MISSING_COMPILER = "missing_compiler"
    MISSING_HEADER = "missing_header"
    MISSING_LIBRARY = "missing_library"
    MISSING_BUILD_TOOL = "missing_build_tool"
    UNSUPPORTED_TAG = "unsupported_platform_tag"
    UNSUPPORTED_WHEEL = "unsupported_wheel"


SYSTEM_FAILURES = frozenset(
    {
        ToolingReason.COMPILER_FAILED,
        ToolingReason.MISSING_COMPILER,
        ToolingReason.MISSING_HEADER,
        ToolingReason.MISSING_LIBRARY,
        ToolingReason.MISSING_BUILD_TOOL,
    }
)


@dataclass(frozen=True, order=True)
class RequestedRequirement:
    package: str
    specifier: str = ""

    def __post_init__(self) -> None:
        if (
            len(self.package) > MAX_PACKAGE
            or len(self.specifier) > MAX_SPECIFIER
            or redact(self.package) != self.package
            or redact(self.specifier) != self.specifier
        ):
            raise ValueError("Unsafe or oversized failure requirement")
        object.__setattr__(
            self, "package", canonicalize_name(self.package, validate=True)
        )


@dataclass(frozen=True)
class FailureEvidence:
    category: FailureCategory
    requirements: tuple[RequestedRequirement, ...]
    confidence: Confidence
    precision: Precision
    tooling: ToolingReason | None = None
    # True only if every diagnostic that names a package was understood, and
    # each request can be the named package's own manifest line.
    fully_named: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.requirements, tuple)
            or len(self.requirements) > MAX_REQUIREMENTS
            or not all(
                isinstance(item, RequestedRequirement) for item in self.requirements
            )
        ):
            raise ValueError("Expected a bounded tuple of failure requirements")
        if self.precision not in ("exact", "inferred", "unknown"):
            raise ValueError("Invalid failure evidence precision")

    @property
    def packages(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.package for item in self.requirements))


class TargetStatus(StrEnum):
    TARGETS_FOUND = "targets_found"
    NOT_EDITABLE = "not_editable"
    UNKNOWN_PACKAGE = "unknown_package"
    NO_PACKAGE_IN_EVIDENCE = "no_package_in_evidence"
    INCOMPLETE_METADATA = "incomplete_metadata"


@dataclass(frozen=True)
class RepairTargets:
    status: TargetStatus
    rows: tuple[ManifestRow, ...]
    precision: Precision
    complete: bool


RESOLVER = re.compile(
    r"^(?:error: )?(?:no matching distribution found for|could not find a version "
    r"that satisfies the requirement) (?P<requirement>.+)$",
    re.IGNORECASE,
)
CONFLICT = re.compile(
    r"^(?:error: )?cannot install (?P<requirements>.+) "
    r"because these package versions have conflicting dependencies\.?$",
    re.IGNORECASE,
)
CONFLICT_SEPARATOR = re.compile(r",(?: and)? (?=[a-z0-9])| and ", re.IGNORECASE)
RESOLUTION = re.compile(r"^(?:error: )?resolutionimpossible\b", re.IGNORECASE)
CONFLICT_DETAIL = re.compile(
    r"^(?:the conflict is caused by:|to fix this you could try to:"
    r"|the user requested .+|[a-z0-9_.\[\]-]+(?: [^ ]+)? depends on .+"
    r"|\d{1,3}\. (?:loosen|remove)\b.*)$",
    re.IGNORECASE,
)
USER_REQUEST = re.compile(r"^the user requested (?P<requirement>.+)$", re.IGNORECASE)
PACKAGE_REQUEST = re.compile(
    r"^[a-z0-9_.\[\]-]+(?: [^ ]+)? depends on .+$", re.IGNORECASE
)
RUNTIME_PACKAGE = re.compile(
    r"""^(?:error: )?package ['"](?P<requirement>[^'"]+)['"] requires a different python\b""",
    re.IGNORECASE,
)
IGNORED = re.compile(
    r"^(?:error: )?ignored the following versions that require a different python version:",
    re.IGNORECASE,
)
WHEEL_BUILD = re.compile(
    r"^(?:(?:error:|×|Ã—)\s*+)?(?:failed building wheel for|could not build wheels for|"
    r"failed to build(?! installable wheels\b)) "
    r"(?P<requirement>.+?)(?:, which (?:is|are) required\b.*)?$",
    re.IGNORECASE,
)
WHEEL_SUMMARY_DETAIL = re.compile(r"^(?:╰─>|â•°â”€>) ")
INSTALLABLE_WHEEL = re.compile(
    r"^(?:(?:error:|×)\s*+)?failed to build installable wheels for some "
    r"pyproject\.toml based projects\b|^error: failed-wheel-build-for-install\b",
    re.IGNORECASE,
)
INSTALLABLE_NAMES = re.compile(r"\((?P<names>[^()]+)\)$")
INSTALLABLE_CODE = re.compile(
    r"^error: failed-wheel-build-for-install\b", re.IGNORECASE
)
WHEEL_PLATFORM = re.compile(
    r"^(?:error: )?(?:(?P<wheel>[a-z0-9_.+-]{1,240}\.whl) is not a supported wheel|"
    r"this wheel is not supported) on this platform\.?$",
    re.IGNORECASE,
)
COLLECTING = re.compile(r"^collecting (?P<requirement>.+)$", re.IGNORECASE)
REQUIREMENTS_ORIGIN = re.compile(r" \(from -r [^()\r\n]+ \(line [0-9]{1,9}\)\)$")
METADATA_STEP = re.compile(
    r"^preparing metadata \(pyproject\.toml\)(?::| \.\.\.)\s*+finished with status 'error'$",
    re.IGNORECASE,
)

COMPILER = (
    r"(?:[a-z0-9_.+-]{1,100}-)?(?:gcc|g\+\+|clang(?:\+\+)?|cc|c\+\+|cl(?:\.exe)?)"
)
BUILD_TOOL = r"(?:pkg-config|pg_config|cmake|rustc|cargo)"
TOOL_TOKEN = r"(?:[a-z]:)?[a-z0-9_./\\+-]{1,160}"
BUILD_TOOL_NAMES = frozenset(
    [
        "ar",
        "cargo",
        "cc",
        "cl",
        "clang",
        "clang++",
        "cmake",
        "gcc",
        "g++",
        "gfortran",
        "git",
        "icc",
        "ld",
        "link",
        "make",
        "ninja",
        "nm",
        "nvcc",
        "pkg-config",
        "pkgconf",
        "pg_config",
        "rustc",
        "swig",
        "zig",
    ]
)
CONFIG_SCRIPT = re.compile(r"(?:[a-z0-9_-]{1,100}_config|config-[a-z0-9_-]{1,100})\Z")
LANGUAGE = r"[a-z][a-z0-9+#-]{0,20}"
MSVC_LOCATION = r"(?:[a-z]:)?[^:\r\n]{1,160}"
MSVC_HEADER = (
    rf"^(?:{MSVC_LOCATION}\([0-9]{{1,8}}(?:,[0-9]{{1,8}})?\):\s*+)?fatal error C1083:"
)
LINKER_DIAGNOSTIC = (
    r"^(?:(?:[a-z]:)?[^\s:\n]{0,160}[/\\])?(?:ld(?:\.exe)?|ld\.lld):\s*+"
    r"""(?:error:\s*+)?(?:cannot find -l[a-z0-9_+.-]{1,80}|library not found"""
    r"""|unable to find library -l[a-z0-9_+.-]{1,80}|library ['"][^'"\r\n]{1,160}['"] not found)\b"""
    rf"|^(?:{MSVC_LOCATION}:\s*+)?fatal error LNK1181:"
)
COMPILER_DISCOVERY = (
    rf"^(?:configure: )?(?:error: )?(?:library [a-z0-9_.+-]{{1,100}} has {LANGUAGE} sources but )?"
    rf"no (?:acceptable )?{LANGUAGE} compiler found\b"
    rf"|^(?:{COMPILER_LOCATION})?(?:error: )?unknown compiler\b"
    r"|^xcrun: error: invalid active developer path\b"
    r"|^(?:error: )?unable to find vcvarsall\.bat\b"
)
PKG_CONFIG_DIAGNOSTIC = (
    r"""^Package ['"]?[a-z0-9_.+-]{1,100}['"]?(?: was not found in the pkg-config search path"""
    r"""|, required by ['"][^'"\r\n]{1,100}['"], not found)\b"""
)
SYSTEM_DIAGNOSTIC = re.compile(
    rf"^{COMPILER_LOCATION}fatal error:"
    rf"|^(?:{MSVC_LOCATION}:\s*+)?fatal error (?:C|LNK)[0-9]{{4}}\b"
    r"""|^error: command ['"][^'"\r\n]{1,160}['"] failed\b"""
    rf"""|^(?:error: )?linker [\x60'"]{TOOL_TOKEN}[\x60'"] not found\b""",
    re.IGNORECASE,
)
TOOL_LOOKUP = re.compile(
    rf"^(?:error: )?(?:{TOOL_TOKEN}: (?:[0-9]{{1,8}}: )?)?(?P<shell>{TOOL_TOKEN}): (?:command )?not found\b"
    rf"|^(?:OSError|FileNotFoundError): (?P<exception>{TOOL_TOKEN}) not found\b"
    rf"""|^(?:(?:error|OSError|FileNotFoundError): )?(?:\[Errno 2\] )?No such file or directory:\s*+['"](?P<errno>{TOOL_TOKEN})['"]""",
    re.IGNORECASE,
)


def _is_system_diagnostic(line: str) -> bool:
    if SYSTEM_DIAGNOSTIC.match(line):
        return True
    folded = line.casefold()
    if "not found" not in folded and "no such file or directory:" not in folded:
        return False
    lookup = TOOL_LOOKUP.match(line)
    if lookup is None:
        return False
    token = lookup["shell"] or lookup["exception"] or lookup["errno"]
    directory, separator, basename = token.lower().replace("\\", "/").rpartition("/")
    if (
        basename in BUILD_TOOL_NAMES
        or basename.endswith(".exe")
        or CONFIG_SCRIPT.fullmatch(basename)
    ):
        return True
    return "." not in basename and (
        directory.rsplit("/", 1)[-1] == "bin"
        or (not separator and lookup.lastgroup == "shell")
    )


TOOLING_PATTERNS = tuple(
    (reason, re.compile(pattern, re.IGNORECASE))
    for reason, pattern in (
        (
            ToolingReason.MISSING_HEADER,
            (
                rf"^(?:{COMPILER_LOCATION}|error:\s*+)?fatal error: "
                r"""(?:[^\r\n:]{1,180}: (?:no such file or directory|file not found)"""
                r"""|['"][^'"\r\n]{1,180}['"] file not found)\b"""
                rf"|{MSVC_HEADER}"
            ),
        ),
        (
            ToolingReason.MISSING_LIBRARY,
            LINKER_DIAGNOSTIC,
        ),
        (
            ToolingReason.MISSING_COMPILER,
            (
                rf"""^(?:error: )?(?:(?:command |unable to execute )['"]{COMPILER}['"]"""
                rf""":?\s*+(?:not found|no such file or directory)"""
                rf"""|(?:[^:\r\n]{{1,100}}:\s*+){{0,2}}{COMPILER}: (?:command )?not found"""
                r"|Microsoft Visual C\+\+ [0-9.]{1,16}(?: or greater)? is required"
                rf"""|can't find (?:the )?Rust compiler|linker [\x60'"]{COMPILER}[\x60'"] not found)\b"""
                rf"|{COMPILER_DISCOVERY}"
            ),
        ),
        (
            ToolingReason.MISSING_BUILD_TOOL,
            (
                rf"""^(?:error: )?(?:could not (?:find|locate) (?:the )?{BUILD_TOOL}|"""
                rf"""(?:['"]{BUILD_TOOL}['"]|{BUILD_TOOL})(?::)? (?:executable )?(?:was |is )?not found|"""
                rf"""[^\r\n:]{{1,100}}: (?:[0-9]+: )?{BUILD_TOOL}: (?:command )?not found|"""
                rf"""{TOOL_TOKEN}(?:,? [^\r\n]{{1,100}}?)? is not installed or is not on PATH|"""
                r"CMake must be installed to build this project)\b"
                r"|^CMake Error: CMake was unable to find a build program\b"
                rf"|{PKG_CONFIG_DIAGNOSTIC}"
            ),
        ),
        (
            ToolingReason.COMPILER_FAILED,
            rf"""^error: command ['"](?:[^'"]{{0,160}}[/\\])?{COMPILER}['"] failed\b""",
        ),
        (
            ToolingReason.BUILD_REQUIREMENTS,
            r"^(?:(?:error:|×)\s*+)?getting requirements to build wheel did not run successfully\b",
        ),
        (ToolingReason.METADATA, r"^error: metadata-generation-failed\b"),
        (ToolingReason.SUBPROCESS, r"^error: subprocess-exited-with-error\b"),
        (
            ToolingReason.UNSUPPORTED_TAG,
            r"^(?:error: )?(?:unsupported platform tag\b|platform tag [a-z0-9_.-]{1,100} is not supported\b)",
        ),
    )
)


def _requirement(text: str) -> RequestedRequirement | None:
    # Reject credential shapes before normalisation can change their spelling.
    if redact(text) != text:
        return None
    dependency = parse_requirement(text, "runtime")
    if dependency is None:
        return None
    # The adapter returns the canonical name. Also bound the original token.
    raw_name = re.match(r"[a-zA-Z0-9._-]+", text.lstrip())
    if raw_name is None or len(raw_name[0]) > MAX_PACKAGE:
        return None
    try:
        requirement = Requirement(
            dependency.name
            + ("" if dependency.constraint == "*" else dependency.constraint)
        )
    except InvalidRequirement:
        return None
    specifier = str(requirement.specifier)
    if len(specifier) > MAX_SPECIFIER or redact(specifier) != specifier:
        return None
    return RequestedRequirement(dependency.name, specifier)


def _wheel_requirement(filename: str | None) -> RequestedRequirement | None:
    if filename is None or redact(filename) != filename:
        return None
    try:
        name, version, _, _ = parse_wheel_filename(filename)
    except InvalidWheelFilename:
        return None
    specifier = f"=={version}"
    if (
        len(name) > MAX_PACKAGE
        or len(specifier) > MAX_SPECIFIER
        or redact(name) != name
        or redact(specifier) != specifier
    ):
        return None
    return RequestedRequirement(name, specifier)


def _terminal_block(lines: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Retain the last contiguous error block, including bare pip diagnostics."""
    start = len(lines)
    resolving_conflict = False
    while start:
        line, unsafe = lines[start - 1]
        resolving_conflict |= not unsafe and bool(RESOLUTION.match(line))
        if unsafe or not (
            TERMINAL_ERROR.match(line)
            or RESOLVER.match(line)
            or CONFLICT.match(line)
            or RESOLUTION.match(line)
            or RUNTIME_PACKAGE.match(line)
            or IGNORED.match(line)
            or WHEEL_BUILD.match(line)
            or WHEEL_PLATFORM.match(line)
            or INSTALLABLE_WHEEL.match(line)
            or _is_system_diagnostic(line)
            or WHEEL_SUMMARY_DETAIL.match(line)
            or (resolving_conflict and CONFLICT_DETAIL.match(line))
            or any(pattern.match(line) for _, pattern in TOOLING_PATTERNS)
        ):
            break
        start -= 1
    return lines[start:] or lines[-1:]


def _resolver_requirements(
    lines: list[tuple[str, bool]], failure: FailureClassification
) -> tuple[RequestedRequirement, ...]:
    requirements: set[RequestedRequirement] = set()
    for line, unsafe in lines:
        if unsafe:
            continue
        if failure.category == "conflict":
            hit = CONFLICT.match(line)
            if hit is None or redact(line) != line:
                continue
            texts = CONFLICT_SEPARATOR.split(
                hit["requirements"], maxsplit=MAX_REQUIREMENTS
            )
            if len(texts) > MAX_REQUIREMENTS:
                return ()
            parsed = [_requirement(text) for text in texts]
            if any(item is None for item in parsed):
                continue
            requirements.update(item for item in parsed if item is not None)
        elif failure.rule_id == "pip.python-incompatible":
            if (hit := RUNTIME_PACKAGE.match(line)) and (
                item := _requirement(hit["requirement"])
            ):
                requirements.add(item)
        elif hit := RESOLVER.match(line):
            text = VERSION_LIST.sub("", hit["requirement"]).rstrip()
            if redact(line) == line and (item := _requirement(text)):
                requirements.add(item)
        if len(requirements) > MAX_REQUIREMENTS:
            return ()
    return tuple(sorted(requirements))


def _fully_named(
    lines: list[tuple[str, bool]], requirements: tuple[RequestedRequirement, ...]
) -> bool:
    """Check every naming diagnostic in the log against the extracted requirements.

    Extraction may leave out a line it cannot read. That is safe when the whole
    graph is known, but not when the rows rest on the names alone.
    """
    packages = {item.package for item in requirements}
    read: dict[str, RequestedRequirement | None] = {}
    summary = coded = False
    conflict = package_request = False
    for line, unsafe in lines:
        versioned = False
        texts: list[str]
        conflict |= bool(CONFLICT.match(line) or RESOLUTION.match(line))
        if summary and not INSTALLABLE_WHEEL.match(line):
            # pip names the packages straight after its summary, with a plain
            # line instead of the arrow when the output is not Unicode.
            summary = False
            texts = re.split(r"[,\s]+", line.removeprefix(DETAIL_PREFIX).strip())
        elif hit := CONFLICT.match(line):
            texts = CONFLICT_SEPARATOR.split(hit["requirements"])
        elif hit := RUNTIME_PACKAGE.match(line):
            texts = [hit["requirement"]]
        elif hit := RESOLVER.match(line) or USER_REQUEST.match(line):
            # A pinned line always requests a version.
            versioned = True
            texts = [VERSION_LIST.sub("", hit["requirement"]).rstrip()]
        elif PACKAGE_REQUEST.match(line):
            package_request = True
            continue
        elif hit := WHEEL_BUILD.match(line):
            texts = re.split(r"[,\s]+", hit["requirement"].strip())
        elif INSTALLABLE_WHEEL.match(line):
            names = INSTALLABLE_NAMES.search(line)
            code = bool(INSTALLABLE_CODE.match(line))
            if summary and (code or not coded or names is not None):
                # A new summary began before the last one named its packages.
                return False
            coded = code
            if names is None:
                summary = True
                continue
            texts = re.split(r"[,\s]+", names["names"].strip())
        elif hit := WHEEL_PLATFORM.match(line):
            wheel = _wheel_requirement(hit["wheel"])
            if unsafe or wheel not in requirements:
                return False
            continue
        else:
            continue
        if unsafe or redact(line) != line:
            return False
        for text in texts:
            if text not in read:
                if len(read) >= MAX_NAME_SPELLINGS:
                    return False
                read[text] = _requirement(text)
            item = read[text]
            if item is None or item.package not in packages:
                return False
            if item.specifier:
                if item not in requirements:
                    return False
            elif versioned:
                return False
    # Build output can also say that something "depends on" something else.
    return not (summary or (conflict and package_request))


def _tooling_reason(
    lines: list[tuple[str, bool]],
    terminal: list[tuple[str, bool]],
    category: FailureCategory,
) -> ToolingReason | None:
    safe_terminal = [line for line, unsafe in terminal if not unsafe]
    if category in ("unknown", "platform"):
        if any(WHEEL_PLATFORM.match(line) for line in safe_terminal):
            return ToolingReason.UNSUPPORTED_WHEEL
        tag = TOOLING_PATTERNS[-1][1]
        if any(tag.match(line) for line in safe_terminal):
            return ToolingReason.UNSUPPORTED_TAG
    if category not in ("unknown", "build"):
        return None
    build_terminal = any(
        WHEEL_BUILD.match(line)
        or INSTALLABLE_WHEEL.match(line)
        or any(
            reason is not ToolingReason.UNSUPPORTED_TAG and pattern.match(line)
            for reason, pattern in TOOLING_PATTERNS
        )
        for line in safe_terminal
    )
    if not build_terminal and category != "build":
        return None
    recovered = max(
        (index for index, (line, _) in enumerate(lines) if LEGACY_SUCCESS.match(line)),
        default=-1,
    )
    body = [line for line, unsafe in lines[recovered + 1 :] if not unsafe]
    for reason, pattern in TOOLING_PATTERNS:
        if reason in SYSTEM_FAILURES and any(pattern.match(line) for line in body):
            return reason
    if any(_is_system_diagnostic(line) for line in body):
        return ToolingReason.COMPILER_FAILED
    for reason, pattern in TOOLING_PATTERNS:
        if (
            reason not in SYSTEM_FAILURES
            and reason is not ToolingReason.UNSUPPORTED_TAG
            and any(pattern.match(line) for line in safe_terminal)
        ):
            return reason
    if any(WHEEL_BUILD.match(line) or INSTALLABLE_WHEEL.match(line) for line in body):
        return ToolingReason.WHEEL_BUILD
    return None


def _tooling_requirements(
    lines: list[tuple[str, bool]],
    terminal: list[tuple[str, bool]],
    reason: ToolingReason,
    failure: FailureClassification,
) -> tuple[tuple[RequestedRequirement, ...], Precision]:
    requirements: set[RequestedRequirement] = set()
    for line, unsafe in terminal:
        if unsafe or redact(line) != line:
            continue
        if reason is ToolingReason.UNSUPPORTED_WHEEL:
            hit = WHEEL_PLATFORM.match(line)
            requirement = _wheel_requirement(hit["wheel"]) if hit else None
        elif reason is not ToolingReason.UNSUPPORTED_TAG:
            hit = WHEEL_BUILD.match(line)
            requirement = _requirement(hit["requirement"]) if hit else None
        else:
            requirement = None
        if requirement:
            requirements.add(requirement)
        if len(requirements) > MAX_REQUIREMENTS:
            return (), "unknown"
    if requirements:
        return tuple(sorted(requirements)), "exact"
    if failure.rule_id == "pip.metadata-generation-failed" and failure.package:
        collecting = inferred = None
        for line, unsafe in lines:
            if hit := COLLECTING.match(line):
                collecting = (
                    _requirement(REQUIREMENTS_ORIGIN.sub("", hit["requirement"]))
                    if not unsafe and redact(line) == line
                    else None
                )
                inferred = None
            elif METADATA_STEP.match(line):
                inferred = collecting if not unsafe else None
        if inferred is not None and inferred.package == failure.package:
            return (inferred,), "inferred"
    return (), "unknown"


def extract_failure_evidence(
    failure: FailureClassification, log: str | bytes
) -> FailureEvidence:
    """Extract requirements only from diagnostic shapes consistent with the failure."""
    if (
        failure.rule_id.startswith(("execution.", "validation."))
        or failure.rule_id == "evidence.ambiguous"
    ):
        return FailureEvidence(failure.category, (), failure.confidence, "unknown")
    detailed, _ = _bounded_lines(log, reject_long_lines=True, keep_details=True)
    lines = [item for item in detailed if not item[0].startswith(DETAIL_PREFIX)]
    terminal = _terminal_block(lines)
    if (
        failure.category in ("version", "runtime", "conflict")
        or failure.rule_id == NO_DISTRIBUTIONS_RULE
    ):
        requirements = _resolver_requirements(terminal, failure)
        return FailureEvidence(
            failure.category,
            requirements,
            failure.confidence,
            "exact" if requirements else "unknown",
            fully_named=bool(requirements) and _fully_named(detailed, requirements),
        )
    reason = _tooling_reason(lines, terminal, failure.category)
    if reason is None:
        return FailureEvidence(failure.category, (), failure.confidence, "unknown")
    requirements, precision = _tooling_requirements(lines, terminal, reason, failure)
    category: FailureCategory = (
        "platform"
        if reason in (ToolingReason.UNSUPPORTED_TAG, ToolingReason.UNSUPPORTED_WHEEL)
        else "build"
    )
    return FailureEvidence(
        category,
        requirements,
        failure.confidence,
        precision,
        reason,
        fully_named=precision == "exact" and _fully_named(detailed, requirements),
    )


def repair_targets(
    evidence: FailureEvidence,
    graph: DependencyGraph,
    allowed_edits: Collection[str],
    *,
    trace: SearchTrace | None = None,
) -> RepairTargets:
    if not is_edit_allowlist(allowed_edits):
        raise GraphInputError(GraphErrorReason.INVALID_ALLOWLIST)
    status, rows = _targets(evidence, graph, allowed_edits)
    result = RepairTargets(status, rows, evidence.precision, graph.complete)
    if trace is not None:
        detail = (
            f"failure attribution {status.value}, {len(rows)} rows, "
            f"precision={result.precision}, complete={str(result.complete).lower()}"
        )
        if status is TargetStatus.TARGETS_FOUND:
            trace.append(Action.SELECTED, Reason.CONSTRAINT, detail)
        else:
            trace.append(Action.SKIPPED, Reason.NOT_ALLOWED, detail)
    return result


def _named_rows(
    evidence: FailureEvidence, graph: DependencyGraph
) -> tuple[ManifestRow, ...]:
    """Return the rows the error names outright, or nothing if any is in doubt."""
    if evidence.precision != "exact" or not evidence.fully_named:
        return ()
    editable = {row.name: row for row in graph.manifest_rows if row.editable}
    rows = {}
    for item in evidence.requirements:
        row = editable.get(item.package)
        # Another package may have requested a version that differs from the pin.
        if row is None or (
            item.specifier
            and SpecifierSet(item.specifier) != SpecifierSet(row.specifier)
        ):
            return ()
        rows[row.name] = row
    return tuple(rows[name] for name in sorted(rows))


def _targets(
    evidence: FailureEvidence, graph: DependencyGraph, allowed_edits: Collection[str]
) -> tuple[TargetStatus, tuple[ManifestRow, ...]]:
    if evidence.tooling in SYSTEM_FAILURES:
        return TargetStatus.NOT_EDITABLE, ()
    if evidence.precision == "unknown" or not evidence.packages:
        return TargetStatus.NO_PACKAGE_IN_EVIDENCE, ()
    if not graph.complete:
        named = _named_rows(evidence, graph) if DESTINATION in allowed_edits else ()
        if named:
            return TargetStatus.TARGETS_FOUND, named
        return TargetStatus.INCOMPLETE_METADATA, ()
    rows: set[ManifestRow] = set()
    for package in evidence.packages:
        try:
            attribution = graph.attribute(package)
        except (GraphInputError, CapacityExceeded):
            return TargetStatus.UNKNOWN_PACKAGE, ()
        if attribution.status is AttributionStatus.UNKNOWN_PACKAGE:
            return TargetStatus.UNKNOWN_PACKAGE, ()
        rows.update(attribution.rows)
    if DESTINATION not in allowed_edits or not rows:
        return TargetStatus.NOT_EDITABLE, ()
    return TargetStatus.TARGETS_FOUND, tuple(sorted(rows, key=lambda row: row.name))
