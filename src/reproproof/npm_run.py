"""One clean run of an npm project: its own steps, then the oracle on a fresh copy.

Rule: an npm oracle installs the packages itself. It gets a second copy of exactly the
files that the first container got, in a container of its own. So it sees nothing that
the install, the build or the tests made.

Not reachable from the command yet.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from reproproof.acquisition import AcquiredProject
from reproproof.adapters.node import NodeAdapter
from reproproof.classifier import (
    MAX_EXCERPT,
    FailureClassification,
    sanitized_log,
)
from reproproof.contracts import JobState, RepairCandidate, TargetSpec
from reproproof.environment import CommandExecutor, CommandResult
from reproproof.execution import WORKDIR, ProjectContainer, Step, project_container
from reproproof.interfaces import CommandPlan
from reproproof.node_runtime import NODE_CONTAINER, install_check, read_install_check
from reproproof.npm_errors import classify_install
from reproproof.repair import (
    Attempt,
    SuppliedValidation,
    _budget_expired,
    _copy,
    _input_digest,
    _oracle_failure,
)

# What happened to the tests of the project itself.
TestState = Literal["not declared", "not run", "failed", "passed"]


@dataclass(frozen=True)
class NpmRun:
    """The result of one clean run. It always says whether a test was declared and run."""

    attempt: Attempt
    test: TestState
    oracle_passed: bool = False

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


def _failure(label: str, step: Step, result: CommandResult) -> Attempt | None:
    """Judge one npm command. The container has already proven that it ended."""
    code = result.exit_code
    if code == 0:
        return None
    logs = sanitized_log(result.stdout, result.stderr)
    if code is None or 128 < code <= 192:
        reason = (
            "The step took too long"
            if result.interruption == "timeout"
            else "It is not proven that npm ran and ended by itself"
        )
        return replace(_unavailable(label, step, reason, result), logs=logs or reason)
    diagnosis = (
        classify_install(result.stderr)
        if step == "install"
        # 126 and 127 too: npm itself ran, and a tool of the project did not.
        else FailureClassification(
            "unknown", "low", f"npm.{step}-failed", reason=f"npm's {step} step failed"
        )
    )
    outage = diagnosis.rule_id.startswith("execution.")
    return Attempt(
        label,
        JobState.UNAVAILABLE if outage else JobState.FAILURE,
        step,
        None if outage else code,
        logs or "Command failed without diagnostic output",
        diagnosis,
        diagnosis.rule_id if outage else None,
    )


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
                    return _budget_expired(self.label, step), test
                result = container.run_step(step, command, timeout=self.timeout)
                failure = _failure(self.label, step, result)
                # What the test did stays true, also if the time of the run is over.
                if step == "test" and failure is None:
                    test = "passed"
                elif step == "test" and failure and failure.state == JobState.FAILURE:
                    test = "failed"
                if self.remaining() <= 0:
                    return _budget_expired(self.label, step), test
                if failure:
                    return failure, test
                if step == "install" and (stopped := self.check_install(container)):
                    return stopped, test
        return None, test

    def check_install(self, container: ProjectContainer) -> Attempt | None:
        """An install with a silent gap never counts, whatever the next steps say."""
        if self.expired():
            return _budget_expired(self.label, "install")
        result = container.inspect(install_check(WORKDIR), timeout=self.timeout)
        reason = sanitized_log(read_install_check(result).encode())
        return _unavailable(self.label, "install", reason, result) if reason else None

    def oracle(self, validation: SuppliedValidation, expected: str) -> Attempt | None:
        if self.expired():
            return _budget_expired(self.label, "oracle")
        if self.notes:
            return _unavailable(
                self.label,
                "oracle",
                "The first container may still exist, so the oracle was not started",
            )
        with _copy(self.source) as copy:
            if self.apply(copy) != expected:
                return _unavailable(
                    self.label,
                    "oracle",
                    "The copy for the oracle differs from the tested one, so the oracle "
                    "was not started",
                )
            commands = tuple(validation.stage(copy.workspace))
            if not commands:
                # Without a command nothing would be checked, yet the run would pass.
                return _unavailable(
                    self.label, "oracle", "The supplied oracle has no command to run"
                )
            with self.container(copy) as container:
                for command in commands:
                    if self.expired():
                        return _budget_expired(self.label, "oracle")
                    result = container.run_step("oracle", command, timeout=self.timeout)
                    if self.remaining() <= 0:
                        return _budget_expired(self.label, "oracle")
                    if failure := _oracle_failure(
                        self.label, result, validation.expected_exit_status
                    ):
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
            attempt = _budget_expired(label, "install")
        else:
            with run.container(copy) as container:
                attempt, test = run.project_steps(container, plan)
    # Here the first container is removed, or a note says that this is not confirmed.
    if attempt is None and validation is not None:
        attempt = run.oracle(validation, digest)
    if attempt is None:
        attempt = _passed(label, plan, validation is not None)
        if remaining() <= 0:
            attempt = _budget_expired(label, attempt.step)
    passed = attempt.state == JobState.SUCCESS
    if run.notes:
        limit = MAX_EXCERPT - len(run.notes)
        attempt = replace(attempt, logs=attempt.logs[:limit] + run.notes)
    return NpmRun(attempt, test, oracle_passed=passed and validation is not None)
