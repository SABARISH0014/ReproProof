"""Bounded Python repair orchestration for the first Linux execution slice."""

import hashlib
import shutil
import tarfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from time import monotonic
from typing import Literal
from uuid import uuid4

from reproproof.acquisition import AcquiredProject, acquire_local
from reproproof.adapters.python import PythonAdapter
from reproproof.cases import resolve_oracle_command
from reproproof.classifier import (
    MAX_EXCERPT,
    FailureClassification,
    classify,
    redact,
    sanitized_log,
)
from reproproof.contracts import (
    EnvironmentProfile,
    EvidenceRef,
    ExecutionResult,
    JobBudget,
    JobSpec,
    JobState,
    RepairCandidate,
    RepairResult,
    TargetSpec,
    TestResult,
    ValidationResult,
    is_project_path,
)
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import (
    WORKDIR,
    InstallPolicy,
    ProjectContainer,
    Step,
    project_container,
    remaining_seconds,
    step_subprocess_executor,
)
from reproproof.interfaces import Argv, CommandPlan
from reproproof.python_candidates import CandidateRefused, propose_candidates
from reproproof.python_index import INDEX_TIMEOUT, IndexClient, IndexErrorResponse

NATIVE_STEP_SECONDS = 60.0
EMULATED_STEP_SECONDS = 120.0
EMULATED_SOURCE_STEP_SECONDS = 240.0
WALL_SECONDS = 600
MAX_STEP_SECONDS = 86400
MAX_TOTAL_SECONDS = 86400
Outcome = Literal["compatible", "repaired", "not_repaired", "unavailable"]


@dataclass(frozen=True)
class Attempt:
    label: str
    state: JobState
    step: Step
    exit_code: int | None
    logs: str
    classification: FailureClassification | None = None
    interruption: str | None = None
    startup_failed: bool = False
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class RepairReport:
    outcome: Outcome
    reason: str
    result: RepairResult
    attempts: tuple[Attempt, ...]
    install_policy: InstallPolicy
    validation_mode: Literal["install-only", "declared-tests", "supplied-oracle"] = (
        "install-only"
    )


@dataclass(frozen=True)
class SuppliedValidation:
    commands: tuple[Argv, ...]
    expected_exit_status: int = 0
    files: tuple[tuple[str, bytes], ...] = ()

    def __post_init__(self) -> None:
        if not self.commands or any(
            isinstance(argv, str)
            or not argv
            or any(not arg or "\0" in arg for arg in argv)
            for argv in self.commands
        ):
            raise ValueError("Expected validation commands as non-empty argument lists")
        if not 0 <= self.expected_exit_status <= 255:
            raise ValueError("Invalid validation exit status")
        names = [name.casefold() for name, _ in self.files]
        if len(set(names)) != len(names) or any(
            "/" in name or not is_project_path(name) for name, _ in self.files
        ):
            raise ValueError("Expected distinct validation filenames")

    def stage(self, workspace: Path) -> tuple[Argv, ...]:
        if not self.files:
            return self.commands
        directory = Path(mkdtemp(prefix=".reproproof-oracle-", dir=workspace))
        directory.chmod(0o755)
        for name, data in self.files:
            file = directory / name
            file.write_bytes(data)
            file.chmod(0o444)
        return tuple(
            resolve_oracle_command(command, f"{WORKDIR}/{directory.name}")
            for command in self.commands
        )


class ProfileMismatch(ValueError):
    """The current probe did not match a previously saved profile."""


@contextmanager
def _copy(source: Path) -> Iterator[AcquiredProject]:
    workspace = acquire_local(source)
    try:
        yield workspace
    finally:
        workspace.cleanup()


def _input_digest(workspace: Path) -> str:
    with TemporaryFile() as data:
        with tarfile.open(fileobj=data, mode="w") as archive:
            for path in sorted(workspace.rglob("*")):
                info = archive.gettarinfo(
                    str(path), path.relative_to(workspace).as_posix()
                )
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                if path.is_file():
                    with path.open("rb") as stream:
                        archive.addfile(info, stream)
                else:
                    archive.addfile(info)
        data.seek(0)
        return hashlib.file_digest(data, "sha256").hexdigest()


def _apply(
    adapter: PythonAdapter,
    workspace: Path,
    job: JobSpec,
    candidate: RepairCandidate | None,
) -> None:
    if candidate is not None:
        for edit in candidate.edits:
            adapter.apply_edit(workspace, edit, job.allowed_edits)


def _attempt(
    label: str,
    adapter: PythonAdapter,
    source: Path,
    job: JobSpec,
    image: str,
    plan: CommandPlan,
    executor: CommandExecutor,
    timeout: float,
    remaining: Callable[[], float],
    candidate: RepairCandidate | None = None,
    *,
    install_policy: InstallPolicy,
    supplied_validation: SuppliedValidation | None,
) -> Attempt:
    if remaining() < timeout:
        return _budget_expired(label, "install")
    with _copy(source) as copy:
        _apply(adapter, copy.workspace, job, candidate)
        lifetime = max(0.0, remaining())
        if lifetime < timeout:
            return _budget_expired(label, "install")
        with project_container(
            executor,
            image,
            job.target,
            copy,
            timeout=min(30.0, lifetime),
            lifetime=lifetime,
        ) as container:
            attempt = _run_steps(
                label,
                plan,
                container,
                timeout,
                remaining,
                install_policy,
                copy.workspace,
                supplied_validation,
            )
        if container.cleanup_note:
            limit = MAX_EXCERPT - len(container.cleanup_note)
            attempt = replace(
                attempt, logs=attempt.logs[:limit] + container.cleanup_note
            )
        if remaining() <= 0 and attempt.state != JobState.UNAVAILABLE:
            return _budget_expired(label, attempt.step)
        return attempt


def _run_steps(
    label: str,
    plan: CommandPlan,
    container: ProjectContainer,
    timeout: float,
    remaining: Callable[[], float],
    install_policy: InstallPolicy,
    workspace: Path,
    supplied_validation: SuppliedValidation | None,
) -> Attempt:
    steps: tuple[tuple[Step, tuple[Argv, ...]], ...] = (
        ("install", plan.install),
        ("build", plan.build),
        ("test", plan.test),
    )
    if supplied_validation:
        steps += (("oracle", supplied_validation.commands),)
    for step, commands in steps:
        if step == "oracle" and supplied_validation:
            if remaining() < timeout:
                return _budget_expired(label, step)
            commands = supplied_validation.stage(workspace)
        for command in commands:
            available = remaining()
            if available < timeout:
                return _budget_expired(label, step)
            result = container.run_step(
                step,
                command,
                timeout=min(timeout, available),
                install_policy=install_policy,
            )
            if remaining() <= 0:
                return _budget_expired(label, step)
            if step == "oracle" and supplied_validation:
                if failure := _oracle_failure(
                    label, result, supplied_validation.expected_exit_status
                ):
                    return failure
                continue
            if result.exit_code == 0:
                continue
            raw = result.stdout + b"\n" + result.stderr
            diagnosis = classify(raw, "python")
            code = result.exit_code
            infrastructure = (
                code is None
                or code < 0
                or 125 <= code <= 127
                or 128 < code <= 192
                or 0xC0000000 <= code <= 0xFFFFFFFF
                or diagnosis.rule_id.startswith("execution.")
            )
            if infrastructure and not diagnosis.rule_id.startswith("execution."):
                if result.startup_failed or (code is not None and 125 <= code <= 127):
                    rule = "execution.environment"
                elif result.interruption == "timeout":
                    rule = "execution.timeout"
                else:
                    rule = "execution.interrupted"
                diagnosis = FailureClassification(
                    "unknown",
                    "low",
                    rule,
                    reason="The project step did not complete",
                )
            return Attempt(
                label,
                JobState.UNAVAILABLE if infrastructure else JobState.FAILURE,
                step,
                None if infrastructure else result.exit_code,
                sanitized_log(result.stdout, result.stderr)
                or "Command failed without diagnostic output",
                diagnosis,
                (result.interruption or diagnosis.rule_id) if infrastructure else None,
                result.startup_failed,
            )
    return Attempt(
        label,
        JobState.SUCCESS,
        "oracle" if supplied_validation else "test" if plan.test else "install",
        0,
        "Install and supplied oracle passed"
        if supplied_validation
        else "Install and project tests passed"
        if plan.test
        else "Install passed",
    )


def _budget_expired(label: str, step: Step) -> Attempt:
    return Attempt(
        label,
        JobState.UNAVAILABLE,
        step,
        None,
        "Insufficient wall-clock budget",
        interruption="wall-clock budget",
    )


def _oracle_failure(label: str, result: CommandResult, expected: int) -> Attempt | None:
    code = result.exit_code
    infrastructure = (
        code is None
        or result.interruption is not None
        or (code == 75 and b"INFRASTRUCTURE_ERROR" in result.stdout.splitlines())
        or (
            code is not None
            and (
                code < 0
                or 125 <= code <= 127
                or 129 <= code <= 192
                or 0xC0000000 <= code <= 0xFFFFFFFF
            )
        )
    )
    if infrastructure:
        return Attempt(
            label,
            JobState.UNAVAILABLE,
            "oracle",
            None,
            "Supplied oracle could not run",
            interruption=result.interruption or "oracle infrastructure",
            startup_failed=result.startup_failed,
        )
    if code == expected:
        return None
    message = f"Supplied oracle exited with status {code}, expected {expected}"
    return Attempt(
        label,
        JobState.FAILURE,
        "oracle",
        code,
        message,
        FailureClassification("unknown", "low", "validation.oracle", reason=message),
    )


def _publish(
    source: Path,
    output: Path,
    adapter: PythonAdapter,
    job: JobSpec,
    candidate: RepairCandidate,
    remaining: Callable[[], float],
) -> str | None:
    if remaining() <= 0:
        return None
    manifest = candidate.edits[0].path
    before = (source / manifest).read_bytes().decode("utf-8")
    if output.exists() or output.is_symlink():
        raise FileExistsError("The output directory already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="repair-output-", dir=output.parent) as temporary:
        root = Path(temporary)
        staged = root / "result"
        staged.mkdir()
        project = staged / "project"
        shutil.copytree(source, project)
        _apply(adapter, project, job, candidate)
        after = (project / manifest).read_bytes().decode("utf-8")
        lines = unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{manifest}",
            tofile=f"b/{manifest}",
            n=0,
        )
        diff = redact(
            "".join(
                line
                if line.endswith("\n")
                else f"{line}\n\\ No newline at end of file\n"
                for line in lines
            )
        )
        (staged / "dependency.diff").write_bytes(diff.encode("utf-8"))
        if remaining() <= 0:
            return None
        staged.rename(output)
    return diff


def repair_project(
    project: Path,
    target: TargetSpec,
    image: str,
    allowed_edits: tuple[str, ...],
    output: Path,
    *,
    executor: CommandExecutor,
    index: IndexClient,
    step_executor: CommandExecutor | None = None,
    clock: Callable[[], float] = monotonic,
    wall_seconds: int = WALL_SECONDS,
    step_timeout: int | None = None,
    install_policy: InstallPolicy = "wheel-only",
    supplied_validation: SuppliedValidation | None = None,
    analyse_only: bool = False,
    job_id: str | None = None,
    expected_profile: EnvironmentProfile | None = None,
    on_attempt: Callable[[Attempt], None] | None = None,
    deadline: float | None = None,
    started_at: float | None = None,
) -> RepairReport:
    """Run baseline, bounded candidates, then an independent clean confirmation."""
    if step_timeout is not None and not 1 <= step_timeout <= MAX_STEP_SECONDS:
        raise ValueError("Invalid step timeout")
    if not 1 <= wall_seconds <= MAX_TOTAL_SECONDS:
        raise ValueError("Invalid total timeout")
    if install_policy not in ("wheel-only", "allow-source"):
        raise ValueError("Invalid install policy")
    budget = JobBudget(
        timeout_seconds=wall_seconds, memory_mb=2048, max_provider_calls=0, max_tokens=0
    )
    started = clock() if started_at is None else started_at
    adapter = PythonAdapter()
    attempts: list[Attempt] = []
    profile: EnvironmentProfile | None = None
    validation_mode: Literal["install-only", "declared-tests", "supplied-oracle"] = (
        "supplied-oracle" if supplied_validation else "install-only"
    )

    def remaining() -> float:
        now = clock()
        available = remaining_seconds(wall_seconds, started, now)
        return min(available, deadline - now) if deadline is not None else available

    def bounded(command_executor: CommandExecutor) -> CommandExecutor:
        def execute(
            argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            available = remaining()
            if tuple(argv[:2]) == ("docker", "exec") and available < timeout:
                return CommandResult(None, interruption="timeout")
            timeout = min(timeout, available)
            if timeout <= 0:
                return CommandResult(None, interruption="timeout")
            return command_executor(argv, timeout=timeout, output_limit=output_limit)

        return execute

    project = project.absolute()
    output = output.absolute()
    if output.resolve().is_relative_to(project.resolve()):
        raise ValueError("The output directory must be outside the original project")
    if output.exists() or output.is_symlink():
        raise FileExistsError("The output directory already exists")
    if step_executor is None:
        step_executor = (
            step_subprocess_executor if executor is subprocess_executor else executor
        )
    run_command = bounded(step_executor)
    with _copy(project) as source:
        job = JobSpec(
            job_id=job_id or f"repair-{uuid4().hex}",
            ecosystem="python",
            target=target,
            source_tree_sha256=source.source_tree_sha256,
            input_sha256=_input_digest(source.workspace),
            budget=budget,
            requested_execution="any",
            allowed_edits=allowed_edits,
        )

        def report(
            outcome: Outcome,
            reason: str,
            candidate: RepairCandidate | None = None,
            validation: ValidationResult | None = None,
            diff: str = "",
        ) -> RepairReport:
            attempt = attempts[-1] if attempts else None
            failed_candidates = [
                item for item in attempts[1:] if item.state == JobState.FAILURE
            ]
            state = (
                JobState.UNAVAILABLE
                if outcome == "unavailable"
                else (
                    JobState.SUCCESS
                    if outcome in ("compatible", "repaired")
                    else JobState.FAILURE
                )
            )
            if state == JobState.FAILURE and failed_candidates:
                attempt = failed_candidates[-1]
            exit_code = (
                0
                if state == JobState.SUCCESS
                else (
                    attempt.exit_code
                    if state == JobState.FAILURE and attempt and attempt.exit_code != 0
                    else None
                )
            )
            evidence = profile.provenance if profile is not None else ()
            citations = ""
            if outcome == "repaired" and attempt is not None and candidate is not None:
                citations = f"{candidate.candidate_id}, {attempt.label}: {reason}"
            elif outcome == "not_repaired" and failed_candidates:
                citations = "; ".join(
                    f"{item.label} (exit {item.exit_code}, {item.classification.rule_id if item.classification else 'unclassified'})"
                    for item in failed_candidates
                )
            if profile is not None and citations:
                evidence += (
                    EvidenceRef(
                        source="local execution",
                        reference=citations,
                        subject="candidate validation",
                        target=target,
                        verdict="supports" if outcome == "repaired" else "contradicts",
                    ),
                )
            execution = ExecutionResult(
                job_id=job.job_id,
                state=state,
                input_sha256=job.input_sha256,
                source_tree_sha256=job.source_tree_sha256,
                requested_execution=job.requested_execution,
                execution=profile.execution if profile is not None else "unknown",
                environment=profile,
                exit_code=exit_code,
                failure_class="RepairNotCompleted"
                if state == JobState.FAILURE
                else None,
                logs=attempt.logs if attempt is not None else reason,
                diff=diff,
                tests=validation.tests if validation is not None else (),
            )
            return RepairReport(
                outcome,
                reason,
                RepairResult(
                    job=job,
                    execution=execution,
                    candidate=candidate,
                    validation=validation,
                    evidence=evidence,
                    verified=outcome == "repaired",
                ),
                tuple(attempts),
                install_policy,
                validation_mode,
            )

        if step_timeout is not None and step_timeout > wall_seconds:
            return report("unavailable", "Insufficient wall-clock budget")

        try:
            profile = probe_target(bounded(executor), image, target)
        except ProbeUnavailable as error:
            profile = error.profile
            return report("unavailable", str(error))
        if (
            profile.execution == "unknown"
            or not target.accepts(profile.observed)
            or not all(item.verdict == "supports" for item in profile.provenance)
        ):
            return report(
                "unavailable",
                "The probe did not confirm the requested execution environment",
            )
        if expected_profile is not None and (
            profile.observed != expected_profile.observed
            or profile.execution != expected_profile.execution
            or profile.provenance != expected_profile.provenance
        ):
            raise ProfileMismatch(
                "The saved profile differs from the current environment"
            )
        timeout = (
            step_timeout
            if step_timeout is not None
            else (
                NATIVE_STEP_SECONDS
                if profile.execution == "native"
                else EMULATED_SOURCE_STEP_SECONDS
                if install_policy == "allow-source"
                else EMULATED_STEP_SECONDS
            )
        )
        manifest = adapter.detect(source.workspace)
        if manifest is None:
            return report("not_repaired", "No supported Python manifest was found")
        plan = adapter.commands(source.workspace, target)
        if plan.test and not supplied_validation:
            validation_mode = "declared-tests"

        def run(label: str, candidate: RepairCandidate | None = None) -> Attempt:
            started = clock()
            attempt = _attempt(
                label,
                adapter,
                source.workspace,
                job,
                image,
                plan,
                run_command,
                timeout,
                remaining,
                candidate,
                install_policy=install_policy,
                supplied_validation=supplied_validation,
            )
            attempt = replace(
                attempt, duration_seconds=round(max(0.0, clock() - started), 6)
            )
            attempts.append(attempt)
            if on_attempt is not None:
                on_attempt(attempt)
            return attempt

        def oracle_rejection(
            attempt: Attempt, candidate: RepairCandidate
        ) -> RepairReport:
            if attempt.state == JobState.UNAVAILABLE:
                return report(
                    "unavailable",
                    "The supplied oracle could not complete on the selected candidate",
                    candidate,
                )
            return report(
                "not_repaired",
                "The supplied oracle failed on the selected candidate",
                candidate,
                ValidationResult(
                    passed=False,
                    tests=(TestResult(name="supplied oracle", passed=False),),
                ),
            )

        baseline = run("baseline")
        if baseline.state == JobState.SUCCESS:
            if supplied_validation:
                return report(
                    "compatible",
                    "Baseline install and supplied oracle passed",
                    validation=ValidationResult(
                        passed=True,
                        tests=(
                            TestResult(name="baseline supplied oracle", passed=True),
                        ),
                    ),
                )
            return report("compatible", "Baseline passed")
        if baseline.state == JobState.UNAVAILABLE:
            return report(
                "unavailable",
                "The supplied oracle could not complete on the baseline"
                if baseline.step == "oracle"
                else "Baseline execution was unavailable",
            )
        if analyse_only:
            return report("not_repaired", "Baseline failed in analyse-only mode")
        if baseline.step != "install":
            return report(
                "not_repaired",
                baseline.logs,
                validation=ValidationResult(
                    passed=False,
                    tests=(TestResult(name="baseline supplied oracle", passed=False),),
                )
                if baseline.step == "oracle"
                else None,
            )
        assert baseline.classification is not None
        parsed = adapter.parse(source.workspace, manifest)
        if remaining() <= 0:
            return report("not_repaired", "Wall-clock budget exhausted")
        try:
            candidates = propose_candidates(
                source.workspace,
                parsed,
                baseline.classification,
                target,
                job.allowed_edits,
                index,
                timeout=min(INDEX_TIMEOUT, remaining()),
                profile=profile,
                wheel_only=install_policy == "wheel-only",
            )
        except CandidateRefused as error:
            return report("not_repaired", str(error))
        except IndexErrorResponse as error:
            return report(
                "unavailable",
                sanitized_log(str(error).encode()) or "Package index request failed",
            )

        exhausted = False
        for candidate in candidates:
            if remaining() <= 0:
                exhausted = True
                break
            if any(
                edit.replacement and redact(edit.replacement) != edit.replacement
                for edit in candidate.edits
            ):
                return report(
                    "not_repaired", "The candidate contains credential-shaped text"
                )
            accepted = run(candidate.candidate_id, candidate)
            if accepted.step == "oracle" and accepted.state != JobState.SUCCESS:
                return oracle_rejection(accepted, candidate)
            if accepted.startup_failed:
                break
            if accepted.state != JobState.SUCCESS:
                continue
            if remaining() <= 0:
                return report(
                    "not_repaired",
                    "Budget exhausted before clean validation",
                    candidate,
                )
            confirmed = run(f"{candidate.candidate_id}-validation", candidate)
            if confirmed.step == "oracle" and confirmed.state != JobState.SUCCESS:
                return oracle_rejection(confirmed, candidate)
            if confirmed.state != JobState.SUCCESS:
                return report(
                    "unavailable"
                    if confirmed.state == JobState.UNAVAILABLE
                    else "not_repaired",
                    "The candidate failed its second clean run",
                    candidate,
                    ValidationResult(
                        passed=False,
                        tests=(TestResult(name="second clean run", passed=False),),
                    ),
                )
            if remaining() <= 0:
                return report(
                    "not_repaired", "Budget exhausted before publishing", candidate
                )
            description = (
                "install and supplied oracle"
                if supplied_validation
                else "install and project tests"
                if plan.test
                else "install"
            )
            validation = ValidationResult(
                passed=True,
                tests=tuple(
                    TestResult(name=f"{label} {description}", passed=True)
                    for label in ("first clean", "second clean")
                ),
            )
            reason = (
                "Install and supplied oracle passed twice"
                if supplied_validation
                else "Install and project tests passed twice"
                if plan.test
                else "no project tests; install-only validation"
            )
            diff = _publish(
                source.workspace, output, adapter, job, candidate, remaining
            )
            if diff is None:
                return report(
                    "unavailable", "Budget exhausted before publishing", candidate
                )
            return report("repaired", reason, candidate, validation, diff)
        if attempts[1:] and all(
            item.state == JobState.UNAVAILABLE for item in attempts[1:]
        ):
            return report(
                "unavailable",
                "Docker could not run a candidate"
                if attempts[-1].startup_failed
                else "All attempted candidates were interrupted",
            )
        return report(
            "not_repaired",
            "Wall-clock budget exhausted"
            if exhausted
            else "Candidate budget exhausted"
            if candidates
            else "No installable candidate",
        )
