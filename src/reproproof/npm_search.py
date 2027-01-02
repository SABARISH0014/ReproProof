"""The bounded search of npm: which version is tried next, and when the search ends.

A strategy only suggests versions. The filters, the limits, the lockfile and both clean
runs are the same for every strategy, so that an AI can add its suggestions later.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.node_runtime import NODE_ARCH
from reproproof.npm_candidate import Request
from reproproof.npm_registry import (
    JobRegistry,
    NpmPackage,
    NpmRelease,
    RegistryUnavailable,
    RegistryUnclear,
)
from reproproof.npm_versions import (
    Version,
    allowed,
    distance,
    read_version,
    satisfies,
)
from reproproof.search_loop import RunKind, RunStatus, SearchLimits
from reproproof.search_structures import Termination

MAX_SKIPPED = 200
# A package with more names than this is not asked about, and its version stays in.
MAX_NATIVE_NAMES = 40


@dataclass(frozen=True)
class NpmTarget:
    """The target in the words of npm."""

    os: str
    cpu: str
    # None if the probe did not see it. Then nothing is compared with it.
    libc: str | None
    node: Version | None

    def refuses(self, release: NpmRelease) -> str | None:
        if not allowed(release.os, self.os):
            return f"not made for {self.os}"
        if not allowed(release.cpu, self.cpu):
            return f"not made for the CPU {self.cpu}"
        if self.libc is not None and not allowed(release.libc, self.libc):
            return f"not made for {self.libc}"
        if (
            self.node is not None
            and release.node is not None
            and satisfies(self.node, release.node) is False
        ):
            return "needs another version of Node"
        return None


def npm_target(target: TargetSpec, profile: EnvironmentProfile) -> NpmTarget:
    libc, node = None, None
    for item in profile.provenance:
        try:
            details = json.loads(item.reference)
            if details["libc"]["name"] == "glibc":
                libc = "glibc"
            node = read_version(str(details["version"]).removeprefix("v"))
        except (KeyError, TypeError, ValueError):
            continue
    return NpmTarget(target.os, NODE_ARCH.get(target.cpu, target.cpu), libc, node)


@dataclass(frozen=True)
class Suggestion:
    version: str
    source: Literal["rule", "ai"] = "rule"


@dataclass(frozen=True)
class NpmContext:
    """What a strategy may know about the failure."""

    package: NpmPackage
    request: Request
    # The version that failed.
    base: str
    # Everything that was already tried or left out.
    known: frozenset[str] = frozenset()


class Strategy(Protocol):
    """Suggest versions, the best one first. It is asked again when its list is used up."""

    def __call__(self, context: NpmContext) -> Iterator[Suggestion]: ...


def nearest_first(context: NpmContext) -> Iterator[Suggestion]:
    """The rule: every version of the registry, the nearest one first."""
    base = read_version(context.base)
    assert base is not None
    found = {
        release.version: version
        for release in context.package.releases
        if (version := read_version(release.version)) is not None
    }
    for text in sorted(found, key=lambda text: (distance(found[text], base), text)):
        if text not in context.known:
            yield Suggestion(text)


@dataclass(frozen=True)
class Skipped:
    version: str
    reason: str


class VersionFilter:
    """Leave out what cannot work, by the data of the registry and without a container."""

    def __init__(
        self,
        package: NpmPackage,
        request: Request,
        base: str,
        target: NpmTarget,
        registry: JobRegistry,
        *,
        locked: bool,
    ) -> None:
        self.package, self.request, self.base = package, request, base
        self.target, self.registry, self.locked = target, registry, locked
        self.releases = {item.version: item for item in package.releases}

    def why_not(self, text: str) -> str | None:
        """Return the reason to skip a version. Raises RegistryUnavailable."""
        release, version = self.releases.get(text), read_version(text)
        if release is None or version is None:
            return "not in the registry"
        if text == self.base:
            return "the version that failed"
        if version.pre:
            return "a pre-release"
        if reason := self.target.refuses(release):
            return reason
        if not self.locked and self.picked(self.request.with_version(text)) != text:
            return (
                "without a lockfile, npm would install another version for this range"
            )
        return self.no_native_part(release)

    def picked(self, text: str) -> str | None:
        """The version that npm takes for a range: the tag "latest", else the highest."""
        return _pick(self.package, text)

    def no_native_part(self, release: NpmRelease) -> str | None:
        """Whether a version has parts for this system, but none for this CPU.

        npm would install it without an error, and the program would fail. Whatever is
        not clear keeps the version in.
        """
        if len(release.optional) > MAX_NATIVE_NAMES:
            return None
        ours = 0
        for name, text in release.optional:
            try:
                package = self.registry.package(name)
            except RegistryUnclear:
                return None
            if package is None:
                return None
            picked = _pick(package, text)
            part = next((x for x in package.releases if x.version == picked), None)
            if part is None:
                return None
            if part.cpu and allowed(part.os, self.target.os):
                if allowed(part.cpu, self.target.cpu) and (
                    self.target.libc is None or allowed(part.libc, self.target.libc)
                ):
                    return None
                ours += 1
        if ours:
            return (
                f"has native parts for {self.target.os}, but none for {self.target.cpu}"
            )
        return None


def _pick(package: NpmPackage, text: str) -> str | None:
    fitting = [
        (version, item.version)
        for item in package.releases
        if (version := read_version(item.version)) is not None
        and satisfies(version, text)
    ]
    if any(item == package.latest for _, item in fitting):
        return package.latest
    return max(fitting, key=lambda item: item[0].key)[1] if fitting else None


@dataclass(frozen=True)
class TryResult:
    status: RunStatus
    step: str = "install"
    seconds: float = 0.0


@dataclass(frozen=True)
class NpmTry:
    label: str
    kind: RunKind
    version: str
    status: RunStatus
    step: str
    seconds: float


@dataclass
class NpmSearchOutcome:
    """What the search did. `chosen` is the version that ended it, if there is one."""

    status: Termination
    reason: str
    limits: SearchLimits
    request: Request
    runs: list[NpmTry] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    skipped_count: int = 0
    chosen: str | None = None
    unstable: list[str] = field(default_factory=list)
    passed_once: str | None = None
    seconds: float = 0.0
    # The registry failed, so this is an outage.
    registry_lost: bool = False
    # It only did not answer in time.
    registry_late: bool = False

    def used(self, kind: RunKind) -> int:
        return sum(run.kind is kind for run in self.runs)

    def record(self) -> dict[str, object]:
        """The same fields as for Python, so that one report holds both."""

        def edit(version: str | None) -> list[str] | None:
            if version is None:
                return None
            return [f"{self.request.package}@{self.request.with_version(version)}"]

        return {
            "status": self.status.value,
            "reason": self.reason,
            "elapsed_seconds": self.seconds,
            "limits": asdict(self.limits),
            "generated": self.used(RunKind.NORMAL),
            "used": {kind.value: self.used(kind) for kind in RunKind},
            "runs": [
                {
                    "label": run.label,
                    "kind": run.kind.value,
                    "edits": edit(run.version),
                    "status": run.status.value,
                    "step": run.step,
                    "seconds": run.seconds,
                    "log": None,
                }
                for run in self.runs
            ],
            "candidate": edit(self.chosen),
            "unstable": [edit(version) for version in self.unstable],
            "passed_once": edit(self.passed_once),
            "diff": None,
            "unknown": [],
        }


class _Ended(Exception):
    def __init__(self, status: Termination, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


class NpmSearch:
    """Try suggestions one after another, and run the first good one a second time."""

    def __init__(
        self,
        context: NpmContext,
        versions: VersionFilter,
        *,
        # Makes one clean run. The flag says that it is the second one.
        attempt: Callable[[str, str, bool], TryResult],
        time_left: Callable[[], bool],
        has_oracle: bool,
        limits: SearchLimits,
        strategy: Strategy = nearest_first,
    ) -> None:
        self.context, self.versions, self.attempt = context, versions, attempt
        self.time_left, self.has_oracle = time_left, has_oracle
        self.strategy = strategy
        self.outcome = NpmSearchOutcome(
            Termination.NO_REPAIR, "", limits, context.request
        )
        self.seen: set[str] = set()

    def candidates(self) -> Iterator[str]:
        """Every version that passes the filters, once, whoever suggested it."""
        while True:
            context = NpmContext(
                self.context.package,
                self.context.request,
                self.context.base,
                frozenset(self.seen),
            )
            before = len(self.seen)
            for suggestion in self.strategy(context):
                version = suggestion.version
                if version in self.seen:
                    continue
                self.seen.add(version)
                if not self.time_left():
                    raise _Ended(Termination.TIMEOUT, "The time limit was reached")
                reason = self.versions.why_not(version)
                if reason is None:
                    yield version
                    continue
                self.outcome.skipped_count += 1
                if len(self.outcome.skipped) < MAX_SKIPPED:
                    self.outcome.skipped.append(Skipped(version[:64], reason))
            if len(self.seen) == before:
                return

    def run_once(self, label: str, version: str, kind: RunKind) -> TryResult:
        if not self.time_left():
            raise _Ended(Termination.TIMEOUT, "The time limit was reached")
        result = self.attempt(label, version, kind is RunKind.CHECK)
        self.outcome.runs.append(
            NpmTry(label, kind, version, result.status, result.step, result.seconds)
        )
        if result.status is RunStatus.OUT_OF_TIME:
            raise _Ended(Termination.TIMEOUT, "The time limit was reached")
        if result.status is RunStatus.UNAVAILABLE:
            raise _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "The network, the registry or Docker was lost during a try",
            )
        if result.status is RunStatus.REJECTED_BY_ORACLE:
            self.outcome.chosen = version
            raise _Ended(
                Termination.REJECTED_BY_ORACLE,
                "The oracle rejected a candidate, which ends the search",
            )
        return result

    def confirm(self, label: str, version: str, first: TryResult) -> None:
        """Run a good candidate again. Return only if it proved unstable."""
        self.outcome.passed_once = version
        if self.outcome.used(RunKind.CHECK) >= self.outcome.limits.checks:
            raise _Ended(
                Termination.PASSED_ONCE,
                "Passed once, not verified: no second check was left",
            )
        second = self.run_once(f"{label}-check", version, RunKind.CHECK)
        if second.status is RunStatus.INTERRUPTED:
            raise _Ended(
                Termination.PASSED_ONCE,
                "Passed once, not verified: the second check had no result",
            )
        self.outcome.passed_once = None
        if second.status is not RunStatus.PASSED:
            self.outcome.unstable.append(version)
            return
        self.outcome.chosen = version
        if self.has_oracle and first.step == second.step == "oracle":
            raise _Ended(Termination.VERIFIED, "Two clean runs and the oracle passed")
        raise _Ended(
            Termination.LIMITED_VALIDATION,
            "Two clean runs passed, but no oracle confirmed them",
        )

    def search(self) -> None:
        limits = self.outcome.limits
        for version in self.candidates():
            used = self.outcome.used(RunKind.NORMAL)
            if used >= min(limits.runs, limits.generated):
                raise _Ended(
                    Termination.RESOURCE_LIMIT, "Versions were left out by a limit"
                )
            label = f"search-{used + 1}"
            result = self.run_once(label, version, RunKind.NORMAL)
            if result.status is RunStatus.PASSED:
                self.confirm(label, version, result)
        if not self.outcome.runs:
            raise _Ended(
                Termination.NO_REPAIR, "No version in the registry fits the target"
            )
        raise _Ended(Termination.EXHAUSTED, "Every fitting version was tried")

    def run(self) -> NpmSearchOutcome:
        try:
            self.search()
        except _Ended as ended:
            self.outcome.status, reason = ended.status, ended.reason
            if ended.status is Termination.REJECTED_BY_ORACLE:
                self.outcome.passed_once = None
        except RegistryUnavailable as error:
            self.outcome.registry_lost, self.outcome.registry_late = True, error.late
            self.outcome.status = Termination.INFRASTRUCTURE_UNAVAILABLE
            reason = str(error)
        limits = self.outcome.limits
        self.outcome.reason = (
            f"{reason}. Runs used: {self.outcome.used(RunKind.NORMAL)} of {limits.runs} "
            f"normal, {self.outcome.used(RunKind.CHECK)} of {limits.checks} second checks"
        )
        return self.outcome
