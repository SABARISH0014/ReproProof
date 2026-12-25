"""Decide when the older single-pass method may replace the search.

This is a temporary gap in the search: it cannot edit some lines, and refuses
a whole file if any line is unreadable for it.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from urllib.parse import unquote

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet

from reproproof.adapters.python import (
    READ_LIMIT,
    RequirementSource,
    parse_requirement,
    requirement_rows,
)
from reproproof.classifier import redact
from reproproof.output_safety import credential_content
from reproproof.python_candidates import LINE_PIN
from reproproof.requirements_files import (
    INCLUDE_DEPTH,
    OTHER_LINE_ENDS,
    VARIABLE_REFERENCE,
    decode_as_pip,
    included_path,
    joined_lines,
    pip_decodes_differently,
    unsafe_include,
)
from reproproof.search_loop import LogEvidence, SearchOutcome
from reproproof.search_patch import DESTINATION
from reproproof.search_structures import Termination
from reproproof.source_tree import SourceMismatch, read_regular_file

BYTE_ORDER_MARK = "\ufeff"
INCLUDED_FILES = 64
PRINTABLE = re.compile(r"[\t\x20-\x7e]*")
# Narrower than pip's own rule, which also cuts at other kinds of space.
PLAIN_COMMENT = re.compile(r"(^|[ \t])#.*")
INDEX_OPTIONS = (
    "--index-url",
    "--extra-index-url",
    "--no-index",
    "--find-links",
    "--trusted-host",
)


FLAGS = ("--pre", "--prefer-binary", "--no-index", "--require-hashes")
SHORT_OPTIONS = {
    "-r": "--requirement",
    "-c": "--constraint",
    "-e": "--editable",
    "-i": "--index-url",
    "-f": "--find-links",
}
VALUE_OPTIONS = (
    *INDEX_OPTIONS,
    *SHORT_OPTIONS.values(),
    "--no-binary",
    "--only-binary",
    "--use-feature",
)
# An option by its long name, and its value.
Options = list[tuple[str, str]]


class FallbackReason(StrEnum):
    """What the search cannot edit and the single-pass method can keep."""

    EXTRAS = "extras"
    MARKER = "marker"
    COMMENT = "comment"
    BYTE_ORDER_MARK = "byte order mark"
    UNREADABLE_LINE = "unrelated unreadable line"


class LineKind(StrEnum):
    INCLUDE = "included file"
    PACKAGE_INDEX = "package index"
    EDITABLE = "editable install"
    OPTION = "option"
    DIRECT_URL = "direct url"
    REQUIREMENT_OPTIONS = "requirement with options"
    OTHER = "other"


@dataclass(frozen=True)
class UnreadableLine:
    """A line's place and type. Its text could hold a password."""

    line: int | None
    kind: LineKind


@dataclass(frozen=True)
class Fallback:
    reasons: tuple[FallbackReason, ...]
    unreadable_lines: tuple[UnreadableLine, ...] = ()
    unchecked_includes: tuple[int, ...] = ()

    def record(self) -> dict[str, object]:
        """Return JSON-ready values for a report."""
        return {
            "reasons": [reason.value for reason in self.reasons],
            "unreadable_lines": [
                {"line": item.line, "kind": item.kind.value}
                for item in self.unreadable_lines
            ],
            "unchecked_includes": list(self.unchecked_includes),
        }


def _name(requirement: str | None) -> str | None:
    """Return the package of a line the search can read."""
    parsed = parse_requirement(requirement, "runtime") if requirement else None
    if parsed is None:
        return None
    constraint = "" if parsed.constraint == "*" else parsed.constraint
    try:
        Requirement(parsed.name + constraint)
    except InvalidRequirement:
        return None
    return parsed.name


def _mentions(text: str, package: str) -> bool:
    """Tell whether an unreadable line may name the package, also in a URL."""
    plain = re.sub(r"[-_.]+", "-", unquote(text)).lower()
    return (
        re.search(rf"(?<![a-z0-9-]){re.escape(package)}(?![a-z0-9])", plain) is not None
    )


def _options(line: str) -> Options | None:
    """Read an option line, or return None if it could mean something else to pip.

    Quotes, backslashes, shortened options and options whose value looks like an
    option are refused. No guess is made about them.
    """
    if re.search(r"""["'\\]""", line):
        return None
    found: Options = []
    words = iter(line.split())
    for word in words:
        if word in FLAGS:
            found.append((word, ""))
            continue
        name, separator, value = word.partition("=")
        if word in VALUE_OPTIONS or word in SHORT_OPTIONS:
            name, value = SHORT_OPTIONS.get(word, word), next(words, "")
        elif word[:2] in SHORT_OPTIONS:
            name, value = SHORT_OPTIONS[word[:2]], word[2:]
        elif not separator or name not in VALUE_OPTIONS:
            return None
        if not value or value.startswith("-"):
            return None
        found.append((name, value))
    return found


def _strict(text: str) -> bool:
    """Tell whether a file is simple enough to know how pip reads it.

    Only comments may hold other characters than printable ASCII and tabs.
    Variables and lines that end in a backslash are refused.
    """
    if OTHER_LINE_ENDS.search(text):
        return False
    for line in text.replace("\r\n", "\n").split("\n"):
        code = PLAIN_COMMENT.sub("", line)
        if (
            line.endswith("\\")
            or VARIABLE_REFERENCE in code
            or not PRINTABLE.fullmatch(code)
        ):
            return False
    return True


def _plain(line: str) -> bool:
    """Tell whether an unreadable line can mean only one thing to pip."""
    # pip reads any other line as one requirement, never as an include.
    return not line.startswith("-") or _options(line) is not None


def _included(line: str) -> str | None:
    """Return the one file that pip reads for a plain line, if there is one."""
    options = _options(line) if line.startswith("-") else None
    if not options or any(name == "--editable" for name, _ in options):
        return None
    for wanted in ("--requirement", "--constraint"):
        for name, value in options:
            if name == wanted:
                return value
    return None


def _kind(line: str) -> LineKind:
    if _included(line) is not None:
        return LineKind.INCLUDE
    if line.startswith("-"):
        names = {name for name, _ in _options(line) or ()}
        if "--editable" in names:
            return LineKind.EDITABLE
        return LineKind.PACKAGE_INDEX if names & {*INDEX_OPTIONS} else LineKind.OPTION
    if "://" in line:
        return LineKind.DIRECT_URL
    return LineKind.REQUIREMENT_OPTIONS if " --" in line else LineKind.OTHER


def _names(line: str, package: str) -> bool:
    """Tell whether one line, as pip reads it, is or may be about the package."""
    name = _name(line)
    return _mentions(line, package) if name is None else name == package


def _spaced(line: str) -> str:
    """Ignore the indentation of continued lines, but no other kind of space."""
    return re.sub(r"[ \t]+", " ", line).strip(" ")


def _secret(text: str) -> bool:
    """Tell whether the text may hold a credential, also one split over lines."""
    lines = list(joined_lines(text))
    joined = (text, "\n".join(lines))
    return any(
        credential_content(form.encode()) or redact(form) != form for form in joined
    ) or any(
        # A URL query often holds a token under a name nobody can list.
        "?" in word.partition("://")[2]
        for line in lines
        for word in line.split()
    )


@dataclass
class _Includes:
    """The files that lines include. Each one is read once."""

    project: Path
    package: str
    expired: Callable[[], bool]
    # Bytes left for all included files together.
    room: int = field(default_factory=lambda: READ_LIMIT)
    # A file's own finding, and the files it includes. None means unchecked.
    files: dict[Path, tuple[bool | None, tuple[Path | None, ...]]] = field(
        default_factory=dict
    )

    def paths(self, file: Path, lines: Iterable[str]) -> tuple[Path | None, ...]:
        values = dict.fromkeys(map(_included, lines))
        return tuple(
            None if unsafe_include(value) else included_path(self.project, file, value)
            for value in values
            if value is not None
        )

    def read(self, path: Path) -> tuple[bool | None, tuple[Path | None, ...]]:
        if path in self.files:
            return self.files[path]
        if len(self.files) >= INCLUDED_FILES or self.expired():
            return None, ()
        try:
            content = read_regular_file(path, READ_LIMIT)
        except (OSError, SourceMismatch):
            content = None
        found: tuple[bool | None, tuple[Path | None, ...]] = (None, ())
        if content is not None:
            self.room -= len(content)
            if self.room >= 0:
                found = self.check(path, content)
        self.files[path] = found
        return found

    def check(
        self, path: Path, content: bytes
    ) -> tuple[bool | None, tuple[Path | None, ...]]:
        text = decode_as_pip(content)
        if text is None:
            # Nobody can tell what such a file says, or where its lines end.
            return True, ()
        lines = [line for line in joined_lines(text) if line]
        if (
            not _strict(text)
            or _secret(text)
            or any(
                _names(line, self.package) or (_name(line) is None and not _plain(line))
                for line in lines
            )
        ):
            return True, ()
        return False, self.paths(path, lines)

    def named(self, line: str) -> bool | None:
        """Tell whether the files a line includes name the package or are unsafe.

        A credential, or a line that pip could read in another way, is unsafe.

        None means that nothing was found, but some file could not be checked.
        """
        result: bool | None = False
        level = self.paths(self.project / DESTINATION, (line,))
        seen: set[Path] = set()
        for _ in range(INCLUDE_DEPTH):
            following: list[Path | None] = []
            for path in level:
                if path in seen:
                    continue
                if path is None:
                    result = None
                    continue
                seen.add(path)
                found, nested = self.read(path)
                if found:
                    return True
                if found is None:
                    result = None
                following.extend(nested)
            level = tuple(following)
        return None if any(path not in seen for path in level) else result


def _pinned(source: RequirementSource, wanted: str) -> Iterator[FallbackReason] | None:
    """Return why this line cannot be edited by the search, if it pins `wanted`."""
    match = LINE_PIN.match(source.text)
    if match is None or (
        # Another package may have requested a version that differs from the pin.
        wanted and SpecifierSet(wanted) != SpecifierSet(f"=={match['version']}")
    ):
        return None
    before, after = source.text[: match.start("version")], source.text[match.end() :]
    found = {
        FallbackReason.EXTRAS: "[" in before,
        FallbackReason.MARKER: after.startswith(";"),
        FallbackReason.COMMENT: "#" in after,
    }
    return iter([reason for reason, present in found.items() if present])


def find_fallback(
    project: Path,
    manifest: str,
    log: LogEvidence,
    outcome: SearchOutcome,
    expired: Callable[[], bool] = lambda: False,
) -> Fallback | None:
    """Return why the single-pass method may run, or None if it may not.

    It never runs after the search tried or asked for a candidate. The log must
    be complete and blame exactly one package, by its own pinned line.
    """
    failure = log.failure
    if (
        outcome.result.status is not Termination.UNSUPPORTED
        or outcome.runs
        or outcome.generated
        or outcome.result.expanded
        or log.capped
        or failure.category == "conflict"
        or failure.precision != "exact"
        or not failure.fully_named
        or len(failure.requirements) != 1
        or OTHER_LINE_ENDS.search(manifest)
        or _secret(manifest)
    ):
        return None
    (wanted,) = failure.requirements
    text = manifest.removeprefix(BYTE_ORDER_MARK)
    rows = list(requirement_rows(text))
    # Both readers must agree on every line. pip splits, joins and cuts lines by
    # its own rules, so a difference could hide a package or an included file.
    if pip_decodes_differently(manifest) or [
        _spaced(requirement or "") for _, requirement, _ in rows
    ] != [_spaced(line) for line in joined_lines(text) if line]:
        return None
    pins: list[RequirementSource] = []
    unreadable: list[UnreadableLine] = []
    unchecked: list[int] = []
    includes = _Includes(project.absolute(), wanted.package, expired)
    for source, requirement, _ in rows:
        name = _name(requirement)
        if name is not None:
            if name == wanted.package:
                pins.append(source)
            continue
        line = requirement or ""
        if not _plain(line) or _mentions(line, wanted.package):
            return None
        kind = _kind(line)
        unreadable.append(UnreadableLine(source.line_number, kind))
        if kind is not LineKind.INCLUDE:
            continue
        named = includes.named(line)
        if named:
            return None
        if named is None and source.line_number is not None:
            unchecked.append(source.line_number)
    if expired():
        return None
    reasons = _pinned(pins[0], wanted.specifier) if len(pins) == 1 else None
    if reasons is None:
        return None
    found = list(reasons)
    if unreadable:
        if found or not _strict(text):
            # Only a plain line may be edited next to lines nobody could read.
            return None
        found.append(FallbackReason.UNREADABLE_LINE)
    if text != manifest:
        found.append(FallbackReason.BYTE_ORDER_MARK)
    return (
        Fallback(tuple(found), tuple(unreadable), tuple(unchecked)) if found else None
    )
