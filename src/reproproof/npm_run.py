"""One clean run of an npm project: its own steps, then the oracle on a fresh copy.

Rule: an npm oracle installs the packages itself. It gets a second copy of exactly the
files that the first container got, in a container of its own. So it sees nothing that
the install, the build or the tests made.
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from reproproof.acquisition import AcquiredProject
from reproproof.adapters.node import LOCKFILE, NodeAdapter
from reproproof.classifier import (
    MAX_EXCERPT,
    FailureClassification,
    sanitized_log,
)
from reproproof.contracts import JobState, RepairCandidate, TargetSpec
from reproproof.environment import CommandExecutor, CommandResult
from reproproof.execution import WORKDIR, ProjectContainer, Step, project_container
from reproproof.interfaces import CommandPlan
from reproproof.node_runtime import (
    NODE_CONTAINER,
    WRITE_LOCKFILE,
    install_check,
    read_install_gap,
)
from reproproof.npm_errors import OUTAGES, Cause, classify_install, install_cause
from reproproof.npm_lockfile import MAX_BYTES
from reproproof.repair import (
    Attempt,
    SuppliedValidation,
    _budget_expired,
    _copy,
    _input_digest,
    _oracle_failure,
)
from reproproof.source_tree import SourceMismatch, read_regular_file

# What happened to the tests of the project itself.
TestState = Literal["not declared", "not run", "failed", "passed"]


@dataclass(frozen=True)
class NpmRun:
    """The result of one clean run. It always says whether a test was declared and run."""

    attempt: Attempt
    test: TestState
    oracle_passed: bool = False
    # Why there is no result. Set only if the state of the attempt is unavailable.
    cause: Cause | None = None

    @property
    def test_declared(self) -> bool:
        return self.test != "not declared"

    @property
    def validation(
        self,
    ) -> Literal["not-run", "install-only", "declared-tests", "supplied-oracle"]:
        """What a passed run proves. Without a test and an oracle, only the install."""
        if self.attempt.state != JobState.SUCCESS:
            return "not-run"
        if self.oracle_passed:
            return "supplied-oracle"
        return "declared-tests" if self.test == "passed" else "install-only"

    @property
    def test_note(self) -> str:
        return {
            "not declared": "The project declares no test, so none was run",
            "not run": "The project declares a test, but it was not run",
            "failed": "The test of the project failed",
            "passed": "The test of the project passed",
        }[self.test]


def _unavailable(
    label: str, step: Step, reason: str, result: CommandResult | None = None
) -> Attempt:
    return Attempt(
        label,
        JobState.UNAVAILABLE,
        step,
        None,
        reason,
        FailureClassification("unknown", "low", "execution.environment", reason=reason),
        (result.interruption if result else None) or "execution.environment",
        result.startup_failed if result else False,
    )


def _failure(
    label: str, step: Step, result: CommandResult
) -> tuple[Attempt | None, Cause | None]:
    """Judge one npm command. The container has already proven that it ended."""
    code = result.exit_code
    if code == 0:
        return None, None
    logs = sanitized_log(result.stdout, result.stderr)
    if code is None or 128 < code <= 192:
        reason = (
            "The step took too long"
            if result.interruption == "timeout"
            else "It is not proven that npm ran and ended by itself"
        )
        cause: Cause = (
            "time"
            if result.interruption == "timeout"
            else "docker"
            if code is None
            # The system or Node itself stopped the program, for lack of memory.
            else "too-large"
            if code in (134, 137)
            else "other"
        )
        attempt = _unavailable(label, step, reason, result)
        return replace(attempt, logs=logs or reason), cause
    diagnosis = (
        classify_install(result.stderr)
        if step == "install"
        # 126 and 127 too: npm itself ran, and a tool of the project did not.
        else FailureClassification(
            "unknown", "low", f"npm.{step}-failed", reason=f"npm's {step} step failed"
        )
    )
    outage = diagnosis.rule_id.startswith("execution.")
    attempt = Attempt(
        label,
        JobState.UNAVAILABLE if outage else JobState.FAILURE,
        step,
        None if outage else code,
        logs or "Command failed without diagnostic output",
        diagnosis,
        diagnosis.rule_id if outage else None,
    )
    return attempt, install_cause(result.stderr) if outage else None


def _oracle_cause(result: CommandResult) -> Cause:
    if result.startup_failed or (
        result.exit_code is None and result.interruption != "timeout"
    ):
        return "docker"
    if result.interruption == "timeout":
        return "time"
    # The oracle itself says that it could not load something.
    return "network" if result.exit_code == 75 else "other"


@dataclass
class _Run:
    label: str
    adapter: NodeAdapter
    source: Path
    target: TargetSpec
    image: str
    executor: CommandExecutor
    timeout: float
    remaining: Callable[[], float]
    candidate: RepairCandidate | None
    allowed_edits: tuple[str, ...]
    notes: str = ""
    # Belongs to the attempt that ended the run.
    cause: Cause | None = None

    @contextmanager
    def container(self, copy: AcquiredProject) -> Iterator[ProjectContainer]:
        lifetime = max(0.0, self.remaining())
        with project_container(
            self.executor,
            self.image,
            self.target,
            copy,
            timeout=min(30.0, lifetime),
            lifetime=lifetime,
            runtime=NODE_CONTAINER,
        ) as container:
            yield container
        self.notes += container.cleanup_note

    def expired(self) -> bool:
        return self.remaining() < self.timeout

    def over(self) -> bool:
        """The time is used up. A lost network or Docker that was seen stays one."""
        return self.remaining() <= 0 and self.cause not in OUTAGES

    def late(self, step: Step) -> Attempt:
        self.cause = "time"
        return _budget_expired(self.label, step)

    def stopped(
        self, step: Step, reason: str, cause: Cause, result: CommandResult | None = None
    ) -> Attempt:
        self.cause = cause
        return _unavailable(self.label, step, reason, result)

    def apply(self, copy: AcquiredProject) -> str:
        """Put the candidate into a copy, and return the hash of all its files."""
        if self.candidate is not None:
            for edit in self.candidate.edits:
                self.adapter.apply_edit(copy.workspace, edit, self.allowed_edits)
        return _input_digest(copy.workspace)

    def project_steps(
        self, container: ProjectContainer, plan: CommandPlan
    ) -> tuple[Attempt | None, TestState]:
        test: TestState = "not run" if plan.test else "not declared"
        steps: tuple[tuple[Step, tuple[tuple[str, ...], ...]], ...] = (
            ("install", plan.install),
            ("build", plan.build),
            ("test", plan.test),
        )
        for step, commands in steps:
            for command in commands:
                if self.expired():
                    return self.late(step), test
                result = container.run_step(step, command, timeout=self.timeout)
                failure, self.cause = _failure(self.label, step, result)
                # What the test did stays true, also if the time of the run is over.
                if step == "test" and failure is None:
                    test = "passed"
                elif step == "test" and failure and failure.state == JobState.FAILURE:
                    test = "failed"
                if self.over():
                    return self.late(step), test
                if failure:
                    return failure, test
                if step == "install" and (stopped := self.check_install(container)):
                    return stopped, test
        return None, test

    def check_install(self, container: ProjectContainer) -> Attempt | None:
        """An install with a silent gap never counts, whatever the next steps say."""
        if self.expired():
            return self.late("install")
        result = container.inspect(install_check(WORKDIR), timeout=self.timeout)
        kind, text = read_install_gap(result)
        if not text:
            return None
        causes: dict[str, Cause] = {"network": "network", "missing": "no-lockfile"}
        cause = causes.get(kind, "other")
        if result.exit_code is None:
            cause = "time" if result.interruption == "timeout" else "docker"
        return self.stopped("install", sanitized_log(text.encode()), cause, result)

    def oracle(self, validation: SuppliedValidation, expected: str) -> Attempt | None:
        if self.expired():
            return self.late("oracle")
        if self.notes:
            return self.stopped(
                "oracle",
                "The first container may still exist, so the oracle was not started",
                "docker",
            )
        with _copy(self.source) as copy:
            if self.apply(copy) != expected:
                return self.stopped(
                    "oracle",
                    "The copy for the oracle differs from the tested one, so the oracle "
                    "was not started",
                    "other",
                )
            commands = tuple(validation.stage(copy.workspace))
            if not commands:
                # Without a command nothing would be checked, yet the run would pass.
                return self.stopped(
                    "oracle", "The supplied oracle has no command to run", "other"
                )
            with self.container(copy) as container:
                for command in commands:
                    if self.expired():
                        return self.late("oracle")
                    result = container.run_step("oracle", command, timeout=self.timeout)
                    failure = _oracle_failure(
                        self.label, result, validation.expected_exit_status
                    )
                    if failure and failure.state == JobState.UNAVAILABLE:
                        self.cause = _oracle_cause(result)
                    if self.over():
                        return self.late("oracle")
                    if failure:
                        return failure
        return None


def _passed(label: str, plan: CommandPlan, oracle: bool) -> Attempt:
    done = ["Install", *(["build"] if plan.build else [])]
    if plan.test:
        done.append("project tests")
    if oracle:
        done.append("supplied oracle")
    text = f"{' and '.join(done)} passed"
    if not plan.test:
        text += ". The project declares no test, so none was run"
    return Attempt(
        label,
        JobState.SUCCESS,
        "oracle" if oracle else "test" if plan.test else "install",
        0,
        text,
    )


def run_npm_project(
    label: str,
    source: Path,
    target: TargetSpec,
    image: str,
    *,
    executor: CommandExecutor,
    timeout: float,
    remaining: Callable[[], float],
    candidate: RepairCandidate | None = None,
    allowed_edits: tuple[str, ...] = (),
    validation: SuppliedValidation | None = None,
    adapter: NodeAdapter | None = None,
) -> NpmRun:
    """Install, build and test in one container, then run the oracle in another.

    `source` is an acquired copy that no container gets. Raises ManifestParseError for a
    project that is not supported, and EditRejected for an edit that is not allowed.
    """
    run = _Run(
        label,
        adapter or NodeAdapter(),
        source,
        target,
        image,
        executor,
        timeout,
        remaining,
        candidate,
        allowed_edits,
    )
    attempt: Attempt | None
    with _copy(source) as copy:
        # Before the container starts, because npm writes into this copy.
        digest = run.apply(copy)
        plan = run.adapter.commands(copy.workspace, target)
        test: TestState = "not run" if plan.test else "not declared"
        if run.expired():
            attempt = run.late("install")
        else:
            with run.container(copy) as container:
                attempt, test = run.project_steps(container, plan)
    # Here the first container is removed, or a note says that this is not confirmed.
    if attempt is None and validation is not None:
        attempt = run.oracle(validation, digest)
    if attempt is None:
        attempt = _passed(label, plan, validation is not None)
        if remaining() <= 0:
            attempt = run.late(attempt.step)
    passed = attempt.state == JobState.SUCCESS
    return NpmRun(
        with_notes(attempt, run.notes),
        test,
        oracle_passed=passed and validation is not None,
        cause=run.cause if attempt.state == JobState.UNAVAILABLE else None,
    )


def with_notes(attempt: Attempt, notes: str) -> Attempt:
    limit = MAX_EXCERPT - len(notes)
    return replace(attempt, logs=attempt.logs[:limit] + notes) if notes else attempt


def write_lockfile(
    label: str,
    source: Path,
    target: TargetSpec,
    image: str,
    files: Mapping[str, str],
    *,
    executor: CommandExecutor,
    timeout: float,
    remaining: Callable[[], float],
) -> tuple[bytes, str] | NpmRun:
    """Let npm write a new lockfile for these files, in a container of its own.

    Returns its bytes, and what the log must say about the container, only if npm ended
    with 0. After a failure, npm leaves the old file in
    the folder, which still looks valid.
    """
    run = _Run(
        *(label, NodeAdapter(), source, target, image, executor, timeout, remaining),
        candidate=None,
        allowed_edits=(),
    )
    data = b""
    with _copy(source) as copy:
        for name, text in files.items():
            (copy.workspace / name).write_bytes(text.encode("utf-8"))
        attempt: Attempt | None
        if run.expired():
            attempt = run.late("install")
        else:
            with run.container(copy) as container:
                result = container.run_step("install", WRITE_LOCKFILE, timeout=timeout)
            attempt, run.cause = _failure(label, "install", result)
            if run.over():
                attempt = run.late("install")
            if attempt is None:
                try:
                    data = read_regular_file(copy.workspace / LOCKFILE, MAX_BYTES)
                except (OSError, SourceMismatch):
                    attempt = Attempt(
                        *(label, JobState.FAILURE, "install", None),
                        "npm wrote no lockfile of at most 1 MB",
                    )
    if attempt is None:
        return data, run.notes
    return NpmRun(
        with_notes(attempt, run.notes),
        "not run",
        cause=run.cause if attempt.state == JobState.UNAVAILABLE else None,
    )
