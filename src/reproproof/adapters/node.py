"""Offline npm project parsing, and the commands that install, build and test it."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from reproproof.adapters.python import (
    Kind,
    ManifestParseError,
    PythonAdapter,
    _project_root,
    _regular,
)
from reproproof.contracts import (
    Dependency,
    DependencyGraph,
    EnvironmentProfile,
    EvidenceRef,
    ManifestEdit,
    ObservedTarget,
    TargetSpec,
)
from reproproof.environment import ProbeUnavailable
from reproproof.interfaces import CommandPlan, Manifest
from reproproof.npm_lockfile import (
    MAX_BYTES,
    SECTIONS,
    NpmFileError,
    check_lockfile,
    read_object,
    read_ranges,
)
from reproproof.source_tree import SourceMismatch, read_regular_file

MANIFEST = "package.json"
LOCKFILE = "package-lock.json"
# These change where packages come from, or belong to another package manager.
REFUSED_FILES = frozenset(
    {
        ".npmrc",
        "npm-shrinkwrap.json",
        "yarn.lock",
        ".yarnrc",
        ".yarnrc.yml",
        ".pnpmfile.cjs",
        "bun.lock",
        "bun.lockb",
    }
)
REFUSED_STARTS = ("pnpm-lock.", "pnpm-workspace.")
REFUSED_KEYS = ("workspaces", "overrides")
KINDS: dict[str, Kind] = {"devDependencies": "dev"}
# A script made only of these prints something or ends, and tests nothing. npm's own
# default is: echo "Error: no test specified" && exit 1
_QUOTED = r"""(?:"[^"]*+"|'[^']*+'|[^\s"'&|;<>$`()]++)"""
_SILENT = r"[ \t]*+[0-9]?>>?(?:&[0-9]|[ \t]*+/dev/null)"
_IDLE = rf"(?:(?:echo|printf)(?:[ \t]++{_QUOTED}|{_SILENT})*+|exit(?:[ \t]++[0-9]++)?|true|false|:)"
NO_TEST = re.compile(rf"\s*+{_IDLE}(?:[ \t]*+(?:&&|\|\||;|[\r\n])\s*+{_IDLE})*+[\s;]*+")


class NpmProjectError(ManifestParseError):
    """An npm project cannot be read, or holds something that is not supported."""


def _read(path: Path) -> bytes:
    try:
        return read_regular_file(path, MAX_BYTES)
    except (OSError, SourceMismatch) as error:
        raise NpmProjectError(
            f"Could not read {path.name} as a regular file of at most 1 MB"
        ) from error


def _script(manifest: dict[str, Any], name: str) -> str:
    scripts = manifest.get("scripts", {})
    if not isinstance(scripts, dict):
        raise NpmProjectError("scripts in package.json must be an object")
    text = scripts.get(name, "")
    if not isinstance(text, str):
        raise NpmProjectError(f"The script {name} in package.json must be a text")
    return text.strip()


def declares_test(script: str) -> bool:
    """Whether the test script does more than print something or end."""
    return bool(script) and NO_TEST.fullmatch(script) is None


class NodeAdapter:
    """npm only. Every file of the project is read, and nothing of it is run."""

    def __init__(
        self, prober: Callable[[TargetSpec], EnvironmentProfile] | None = None
    ) -> None:
        self._prober = prober

    def detect(self, project: Path) -> Manifest | None:
        try:
            root = _project_root(project)
            if MANIFEST in {path.name for path in root.iterdir()} and _regular(
                root / MANIFEST
            ):
                return Manifest(path=MANIFEST)
        except (OSError, RuntimeError) as error:
            raise NpmProjectError("Could not inspect the project directory") from error
        return None

    def _checked(self, project: Path) -> tuple[dict[str, Any], bool]:
        """Return package.json and whether there is a lockfile, if all is supported."""
        try:
            root = _project_root(project)
            # A project from Windows can spell a name differently.
            names = {path.name.casefold(): path.name for path in root.iterdir()}
        except (OSError, RuntimeError) as error:
            raise NpmProjectError("Could not inspect the project directory") from error
        for name in sorted(names):
            if name in REFUSED_FILES or name.startswith(REFUSED_STARTS):
                raise NpmProjectError(f"Projects with {name} are not supported")
        for name in (MANIFEST, LOCKFILE):
            if names.get(name, name) != name:
                raise NpmProjectError(f"{name} must be spelled in small letters")
        if MANIFEST not in names:
            raise NpmProjectError("No package.json found")
        locked = LOCKFILE in names
        try:
            manifest = read_object(_read(root / MANIFEST), MANIFEST)
            for key in REFUSED_KEYS:
                if key in manifest:
                    raise NpmProjectError(f"Projects with {key} are not supported")
            for section in SECTIONS:
                read_ranges(manifest, section, MANIFEST)
            if locked:
                check_lockfile(_read(root / LOCKFILE))
        except NpmFileError as error:
            raise NpmProjectError(str(error)) from error
        return manifest, locked

    def parse_constraints(self, project: Path, manifest: Manifest) -> DependencyGraph:
        """Return the direct dependencies, in the way npm reads them."""
        if manifest.path != MANIFEST:
            raise NpmProjectError("Unsupported npm manifest")
        data, _ = self._checked(project)
        found: dict[str, Dependency] = {}
        try:
            # npm lets an optional dependency replace a normal one of the same name.
            for section in (
                "peerDependencies",
                "devDependencies",
                "dependencies",
                "optionalDependencies",
            ):
                for name, text in read_ranges(data, section, MANIFEST).items():
                    found[name] = Dependency(
                        name=name,
                        constraint=text.strip() or "*",
                        direct=True,
                        kind=KINDS.get(section, "runtime"),
                    )
            return DependencyGraph(
                manifest=MANIFEST, dependencies=tuple(found.values())
            )
        except ValidationError as error:
            raise NpmProjectError(
                "package.json exceeds the dependency graph limits"
            ) from error

    def probe_runtime(self, project: Path, target: TargetSpec) -> EnvironmentProfile:
        if self._prober is not None:
            try:
                return self._prober(target)
            except ProbeUnavailable as error:
                return error.profile
        return EnvironmentProfile(
            requested=target,
            observed=ObservedTarget(
                os="unknown", cpu="unknown", runtime="unknown", abi="unknown"
            ),
            execution="unknown",
            provenance=(
                EvidenceRef(
                    source="local",
                    reference="static analysis only; no container was probed",
                    subject="runtime",
                    target=target,
                    verdict="inconclusive",
                ),
            ),
        )

    def registry_evidence(
        self, dependencies: DependencyGraph, target: TargetSpec
    ) -> tuple[EvidenceRef, ...]:
        return ()

    def commands(self, project: Path, target: TargetSpec) -> CommandPlan:
        """Plan the steps. The container adds --ignore-scripts to each npm command."""
        manifest, locked = self._checked(project)
        tested = declares_test(_script(manifest, "test"))
        return CommandPlan(
            install=(
                ("npm", "ci") if locked else ("npm", "install", "--no-package-lock"),
            ),
            build=(("npm", "run", "build"),) if _script(manifest, "build") else (),
            test=(("npm", "test"),) if tested else (),
            test_status="declared" if tested else "none_detected",
        )

    def apply_edit(
        self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
    ) -> None:
        # The same checks and the same way of writing as for Python.
        PythonAdapter().apply_edit(project_copy, edit, allowed_paths)
