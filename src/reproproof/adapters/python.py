"""Offline Python dependency parsing and bounded manifest edits."""

import hashlib
import io
import os
import re
import stat
import tomllib
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from pydantic import ValidationError

from reproproof.contracts import (
    Dependency,
    DependencyGraph,
    EnvironmentProfile,
    EvidenceRef,
    ManifestEdit,
    ObservedTarget,
    TargetSpec,
    is_project_path,
)
from reproproof.environment import ProbeUnavailable
from reproproof.interfaces import CommandPlan, EditRejected, Manifest
from reproproof.source_tree import SourceMismatch, is_link, read_regular_file

MANIFESTS = ("requirements.txt", "pyproject.toml")
READ_LIMIT = 8 * 1024 * 1024
ROW_LIMIT = 4096
REQUIREMENT_LIMIT = 4096
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*+")
VERSION = (
    r"(?:[-_.]?(?:alpha|beta|preview|pre|rc|a|b|c)[-_.]?[0-9]*+)?"
    r"(?:-[0-9]++|[-_.]?(?:post|rev|r)[-_.]?[0-9]*+)?"
    r"(?:[-_.]?dev[-_.]?[0-9]*+)?"
)
RELEASE = r"v?(?:[0-9]++!)?[0-9]++"
LOCAL = r"(?:\+[a-z0-9]++(?:[-_.][a-z0-9]++)*+)?"
SPECIFIER = re.compile(
    rf"(?:(?:==|!=)\s*+{RELEASE}(?:\.[0-9]++)*+"
    rf"(?:\.\*|{VERSION}{LOCAL})"
    rf"|~=\s*+{RELEASE}(?:\.[0-9]++)++{VERSION}"
    rf"|(?:<=|>=|<|>)\s*+{RELEASE}(?:\.[0-9]++)*+{VERSION}"
    r"|===\s*+[a-z0-9][a-z0-9._+!-]*+)",
    re.IGNORECASE | re.ASCII,
)
MARKER_VALUE = (
    r"(?:python_version|python_full_version|os_name|sys_platform|platform_release|"
    r"platform_system|platform_version|platform_machine|platform_python_implementation|"
    r"implementation_name|implementation_version|extra|extras|dependency_groups)\b"
    r"""|'[^'\r\n]*'|"[^"\r\n]*" """
).strip()
MARKER_ATOM = re.compile(
    rf"(?:{MARKER_VALUE})\s*+(?:===|~=|==|!=|<=|>=|<|>|not\s++in\b|in\b)\s*+(?:{MARKER_VALUE})"
)
MARKER_CONNECTOR = re.compile(r"(?:and|or)\b\s*+")
OPTIONAL_DEV = frozenset({"dev", "test", "tests", "testing", "lint", "docs"})
Kind = Literal["runtime", "dev", "build", "tool"]


class ManifestParseError(ValueError):
    """A Python manifest cannot be read or represented by the adapter."""


@dataclass(frozen=True)
class RequirementSource:
    text: str
    line_number: int | None
    group: str | None = None


@dataclass(frozen=True)
class ParseResult:
    graph: DependencyGraph
    requirements: tuple[RequirementSource, ...]
    unsupported: tuple[RequirementSource, ...]


def _valid_marker(marker: str) -> bool:
    position, depth = 0, 0
    while True:
        while marker.startswith("(", position):
            depth += 1
            position += 1
            while position < len(marker) and marker[position].isspace():
                position += 1
        atom = MARKER_ATOM.match(marker, position)
        if atom is None:
            return False
        position = atom.end()
        while True:
            while position < len(marker) and marker[position].isspace():
                position += 1
            if not marker.startswith(")", position):
                break
            depth -= 1
            position += 1
            if depth < 0:
                return False
        if position == len(marker):
            return depth == 0
        connector = MARKER_CONNECTOR.match(marker, position)
        if connector is None:
            return False
        position = connector.end()


def _valid_name(name: str) -> bool:
    return bool(NAME.fullmatch(name) and name[-1].isalnum())


def parse_requirement(text: str, kind: Kind) -> Dependency | None:
    if len(text) > REQUIREMENT_LIMIT or any(
        char != "\t" and unicodedata.category(char) == "Cc" for char in text
    ):
        return None
    declaration, separator, marker = text.strip().partition(";")
    name_match = NAME.match(declaration)
    if name_match is None or not name_match[0][-1].isalnum():
        return None
    marker = marker.strip()
    if separator and not _valid_marker(marker):
        return None
    specifier = declaration[name_match.end() :].strip()
    extras = ""
    if specifier.startswith("["):
        values, closing, specifier = specifier[1:].partition("]")
        names = [name.strip() for name in values.split(",")]
        if not closing or not all(_valid_name(name) for name in names):
            return None
        extras = "[" + ",".join(names) + "]"
        specifier = specifier.strip()
    if specifier.startswith("(") and specifier.endswith(")"):
        specifier = specifier[1:-1].strip()
        if not specifier:
            return None
    if specifier:
        specifiers = specifier.split(",")
        if any(SPECIFIER.fullmatch(item.strip()) is None for item in specifiers):
            return None
        specifier = ",".join("".join(item.split()) for item in specifiers)
    constraint = extras + specifier
    if separator:
        constraint = f"{constraint}; {marker}" if constraint else f"; {marker}"
    name = re.sub(r"[-_.]+", "-", name_match[0]).lower()
    try:
        return Dependency(
            name=name, constraint=constraint or "*", direct=True, kind=kind
        )
    except ValidationError:
        return None


def _without_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def requirement_rows(text: str) -> Iterator[tuple[RequirementSource, str | None, Kind]]:
    parts: list[str] = []
    length = start_offset = offset = 0
    start_line = 1
    for number, line in enumerate(io.StringIO(text), start=1):
        offset += len(line)
        content = (
            line.removesuffix("\n").removesuffix("\r") if line.endswith("\n") else line
        )
        uncommented = _without_comment(content)
        continuation = uncommented == content and uncommented.endswith("\\")
        part = (uncommented[:-1] if continuation else uncommented).lstrip(" \t")
        length += len(part)
        if part and length <= REQUIREMENT_LIMIT:
            parts.append(part)
        if continuation:
            continue
        cooked = "".join(parts).strip(" ") if length <= REQUIREMENT_LIMIT else None
        if cooked or cooked is None:
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            yield (
                RequirementSource(
                    text[start_offset:offset].removesuffix(ending), start_line
                ),
                cooked,
                "runtime",
            )
        parts.clear()
        length = 0
        start_line = number + 1
        start_offset = offset
    if start_offset < offset:
        original = text[start_offset:offset]
        if original.endswith("\n"):
            original = original[:-1].removesuffix("\r")
        yield RequirementSource(original, start_line), None, "runtime"


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return not is_link(info) and stat.S_ISREG(info.st_mode)


def _project_root(project: Path) -> Path:
    info = project.lstat()
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ManifestParseError("Expected a regular project directory")
    return project.resolve(strict=True)


def _read_text(path: Path) -> str:
    try:
        return read_regular_file(path, READ_LIMIT).decode("utf-8-sig")
    except (OSError, SourceMismatch, UnicodeError) as error:
        raise ManifestParseError(
            f"Could not read {path.name} as a bounded UTF-8 file"
        ) from error


def _read_pyproject(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(_read_text(path))
    except (tomllib.TOMLDecodeError, RecursionError) as error:
        raise ManifestParseError("Invalid pyproject.toml") from error


def _optional_kind(group: str) -> Kind:
    name = group.lower()
    if name in OPTIONAL_DEV:
        return "dev"
    if name == "build":
        return "build"
    if name in {"tool", "tools"}:
        return "tool"
    return "runtime"


def _pep621(
    data: dict[str, Any],
) -> Iterator[tuple[RequirementSource, str | None, Kind]]:
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict) and "dependencies" in poetry:
        yield RequirementSource("[tool.poetry.dependencies]", None), None, "runtime"
    if "dependency-groups" in data:
        yield RequirementSource("[dependency-groups] (PEP 735)", None), None, "dev"
    if "project" not in data:
        if "build-system" in data:
            yield (
                RequirementSource("[build-system] without [project]", None),
                None,
                "build",
            )
        else:
            yield RequirementSource("missing [project]", None), None, "runtime"
        return
    project = data["project"]
    if not isinstance(project, dict):
        raise ManifestParseError("The PEP 621 project field must be a table")
    dynamic = project.get("dynamic", [])
    if not isinstance(dynamic, list) or any(
        not isinstance(field, str) for field in dynamic
    ):
        raise ManifestParseError("PEP 621 dynamic must be an array of strings")
    for field in ("dependencies", "optional-dependencies"):
        if field in dynamic:
            yield (
                RequirementSource(f'[project] dynamic includes "{field}"', None),
                None,
                "runtime",
            )
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        raise ManifestParseError("PEP 621 optional-dependencies must be a table")
    groups = [(None, project.get("dependencies", [])), *optional.items()]
    for group, values in groups:
        if not isinstance(values, list) or any(
            not isinstance(value, str) for value in values
        ):
            raise ManifestParseError("PEP 621 dependencies must be arrays of strings")
        kind = "runtime" if group is None else _optional_kind(group)
        for value in values:
            yield RequirementSource(value, None, group), value, kind


def _pytest_configured(project: Path, entries: set[str], manifest: Manifest) -> bool:
    pytest_ini = "pytest.ini" in entries and _regular(project / "pytest.ini")
    pyproject = project / "pyproject.toml"
    if pytest_ini and manifest.path != pyproject.name:
        return True
    if pyproject.name in entries and _regular(pyproject):
        try:
            table: object = _read_pyproject(pyproject)
        except ManifestParseError:
            if manifest.path == pyproject.name:
                raise
            return False
        for key in ("tool", "pytest", "ini_options"):
            table = table.get(key) if isinstance(table, dict) else None
        if isinstance(table, dict):
            return True
    return pytest_ini


def _case_conflict(names: list[str], target_name: str) -> bool:
    if target_name in names:
        return False
    folded = target_name.casefold()
    return any(name.casefold() == folded for name in names)


def _edit_path(root: Path, relative: str) -> Path:
    target = root / relative
    for part in Path(relative).parts[:-1]:
        root = root / part
        info = root.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise EditRejected(
                "Edit parent must be a regular directory within the copy"
            )
    if target.parent.resolve(strict=True) != target.parent:
        raise EditRejected("Edit parent traverses a link")
    if _case_conflict([entry.name for entry in target.parent.iterdir()], target.name):
        raise EditRejected("Edit path must match the file's case exactly")
    return target


def _write_edit(target: Path, op: str, data: bytes) -> None:
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.chmod(
            stat.S_IMODE(target.stat().st_mode) if op == "replace" else 0o644
        )
        if op == "create":
            os.link(temporary, target)
        else:
            os.replace(temporary, target)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except PermissionError:
                temporary.chmod(stat.S_IREAD | stat.S_IWRITE)
                temporary.unlink(missing_ok=True)


class PythonAdapter:
    def __init__(
        self, prober: Callable[[TargetSpec], EnvironmentProfile] | None = None
    ) -> None:
        self._prober = prober

    def detect(self, project: Path) -> Manifest | None:
        try:
            root = _project_root(project)
            entries = {path.name for path in root.iterdir()}
            for name in MANIFESTS:
                if name in entries and _regular(root / name):
                    return Manifest(path=name)
        except (OSError, RuntimeError) as error:
            raise ManifestParseError(
                "Could not inspect the project directory"
            ) from error
        return None

    def parse(self, project: Path, manifest: Manifest) -> ParseResult:
        if manifest.path not in MANIFESTS:
            raise ManifestParseError("Unsupported Python manifest")
        try:
            path = _project_root(project) / manifest.path
        except (OSError, RuntimeError) as error:
            raise ManifestParseError(
                "Could not resolve the project directory"
            ) from error
        if manifest.path == "requirements.txt":
            rows = requirement_rows(_read_text(path))
        else:
            rows = _pep621(_read_pyproject(path))
        dependencies: list[Dependency] = []
        requirements: list[RequirementSource] = []
        unsupported: list[RequirementSource] = []
        for number, (original, text, kind) in enumerate(rows, start=1):
            if number > ROW_LIMIT:
                raise ManifestParseError(
                    "Python manifest exceeds the 4096-row graph limit"
                )
            dependency = parse_requirement(text, kind) if text is not None else None
            if dependency is None:
                unsupported.append(original)
            else:
                dependencies.append(dependency)
                requirements.append(original)
        try:
            graph = DependencyGraph(
                manifest=manifest.path, dependencies=tuple(dependencies)
            )
        except ValidationError as error:
            raise ManifestParseError(
                "Python manifest exceeds dependency graph limits"
            ) from error
        return ParseResult(graph, tuple(requirements), tuple(unsupported))

    def parse_constraints(self, project: Path, manifest: Manifest) -> DependencyGraph:
        result = self.parse(project, manifest)
        if (
            manifest.path == "pyproject.toml"
            and not result.graph.dependencies
            and result.unsupported
        ):
            raise ManifestParseError(
                "Dependency metadata is unsupported; inspect the parse report"
            )
        return result.graph

    def probe_runtime(self, project: Path, target: TargetSpec) -> EnvironmentProfile:
        if self._prober is not None:
            try:
                return self._prober(target)
            except ProbeUnavailable as error:
                return error.profile
        provenance = (
            EvidenceRef(
                source="local",
                reference="static analysis only; container probe not yet implemented (Day 4)",
                subject="runtime",
                target=target,
                verdict="inconclusive",
            ),
            EvidenceRef(
                source="local",
                reference="no registry queried; retrieval belongs to v0.2",
                subject="registry",
                target=target,
                verdict="inconclusive",
            ),
        )
        return EnvironmentProfile(
            requested=target,
            observed=ObservedTarget(
                os="unknown", cpu="unknown", runtime="unknown", abi="unknown"
            ),
            execution="unknown",
            provenance=provenance,
        )

    def registry_evidence(
        self, dependencies: DependencyGraph, target: TargetSpec
    ) -> tuple[EvidenceRef, ...]:
        return ()

    def commands(self, project: Path, target: TargetSpec) -> CommandPlan:
        manifest = self.detect(project)
        if manifest is None:
            raise ManifestParseError("No Python manifest found")
        try:
            root = _project_root(project)
            entries = {path.name for path in root.iterdir()}
            has_tests = _pytest_configured(root, entries, manifest)
            if not has_tests:
                report = self.parse(root, manifest)
                has_tests = any(
                    dep.name == "pytest" and row.group is None
                    for dep, row in zip(
                        report.graph.dependencies, report.requirements, strict=True
                    )
                )
        except (OSError, RuntimeError) as error:
            raise ManifestParseError(
                "Could not inspect the project test declarations"
            ) from error
        source = (
            ("-r", manifest.path) if manifest.path == "requirements.txt" else (".",)
        )
        return CommandPlan(
            install=(("python", "-m", "pip", "install", *source),),
            test=(("python", "-m", "pytest"),) if has_tests else (),
            test_status="declared" if has_tests else "none_detected",
        )

    def apply_edit(
        self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
    ) -> None:
        if not is_project_path(edit.path) or edit.path not in allowed_paths:
            raise EditRejected("Edit path is outside the allowlist")
        try:
            target = _edit_path(_project_root(project_copy), edit.path)
            if edit.op != "create":
                digest = hashlib.sha256(
                    read_regular_file(target, READ_LIMIT)
                ).hexdigest()
                if digest != edit.before_sha256:
                    raise EditRejected("Edit checksum does not match the current file")
            if edit.op == "delete":
                target.unlink()
            else:
                if edit.replacement is None:
                    raise EditRejected("Edit requires replacement content")
                _write_edit(target, edit.op, edit.replacement.encode("utf-8"))
        except (
            OSError,
            SourceMismatch,
            ManifestParseError,
            UnicodeError,
            RuntimeError,
        ) as error:
            raise EditRejected(
                "Could not safely apply the edit to the project copy"
            ) from error
