"""Bounded Python repair orchestration for the first Linux execution slice."""

import hashlib
import shutil
import tarfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic
from typing import Literal
from uuid import uuid4

from reproproof.acquisition import AcquiredProject, acquire_local
from reproproof.adapters.python import PythonAdapter
from reproproof.classifier import FailureClassification, classify, redact, sanitized_log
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
)
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import VENV_NAME, Step, run_step, step_subprocess_executor
from reproproof.interfaces import Argv, CommandPlan
from reproproof.python_candidates import CandidateRefused, propose_candidates
from reproproof.python_index import INDEX_TIMEOUT, IndexClient, IndexErrorResponse

NATIVE_STEP_SECONDS = 60.0
EMULATED_STEP_SECONDS = 120.0
WALL_SECONDS = 600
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


@dataclass(frozen=True)
class RepairReport:
    outcome: Outcome
    reason: str
    result: RepairResult
    attempts: tuple[Attempt, ...]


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
) -> Attempt:
    with _copy(source) as copy:
        _apply(adapter, copy.workspace, job, candidate)
        steps: tuple[tuple[Step, tuple[Argv, ...]], ...] = (
            ("install", plan.install),
            ("build", plan.build),
            ("test", plan.test),
        )
        for step, commands in steps:
            for command in commands:
                available = remaining()
                if available <= 0:
                    return Attempt(
                        label,
                        JobState.UNAVAILABLE,
                        step,
                        None,
                        "Wall-clock budget expired",
                        interruption="wall-clock budget",
                    )
                result = run_step(
                    executor,
                    image,
                    job.target,
                    copy,
                    step,
                    command,
                    timeout=min(timeout, available),
                )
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
                    if result.startup_failed or (
                        code is not None and 125 <= code <= 127
                    ):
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
                    sanitized_log(raw) or "Command failed without diagnostic output",
                    diagnosis,
                    (result.interruption or diagnosis.rule_id)
                    if infrastructure
                    else None,
                    result.startup_failed,
                )
    return Attempt(
        label,
        JobState.SUCCESS,
        "test" if plan.test else "install",
        0,
        "Install and project tests passed" if plan.test else "Install passed",
    )


def _publish(
    source: Path,
    output: Path,
    adapter: PythonAdapter,
    job: JobSpec,
    candidate: RepairCandidate,
) -> str:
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
) -> RepairReport:
    """Run baseline, bounded candidates, then an independent clean confirmation."""
    budget = JobBudget(
        timeout_seconds=wall_seconds, memory_mb=2048, max_provider_calls=0, max_tokens=0
    )
    deadline = clock() + wall_seconds
    adapter = PythonAdapter()
    attempts: list[Attempt] = []
    profile: EnvironmentProfile | None = None

    def remaining() -> float:
        return deadline - clock()

    def bounded(command_executor: CommandExecutor) -> CommandExecutor:
        def execute(
            argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            if tuple(argv[:2]) != ("docker", "kill"):
                timeout = min(timeout, remaining())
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
            job_id=f"repair-{uuid4().hex}",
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
            )

        if (source.workspace / VENV_NAME).exists():
            return report(
                "unavailable",
                "The source contains the reserved execution workspace path",
            )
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
        timeout = (
            NATIVE_STEP_SECONDS
            if profile.execution == "native"
            else EMULATED_STEP_SECONDS
        )
        manifest = adapter.detect(source.workspace)
        if manifest is None:
            return report("not_repaired", "No supported Python manifest was found")
        plan = adapter.commands(source.workspace, target)

        def run(label: str, candidate: RepairCandidate | None = None) -> Attempt:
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
            )
            attempts.append(attempt)
            return attempt

        baseline = run("baseline")
        if baseline.state == JobState.SUCCESS:
            return report("compatible", "Baseline passed")
        if baseline.state == JobState.UNAVAILABLE:
            return report("unavailable", "Baseline execution was unavailable")
        assert baseline.classification is not None
        if remaining() <= 0:
            return report("not_repaired", "Wall-clock budget exhausted")
        try:
            candidates = propose_candidates(
                source.workspace,
                adapter.parse(source.workspace, manifest),
                baseline.classification,
                target,
                job.allowed_edits,
                index,
                timeout=min(INDEX_TIMEOUT, remaining()),
                profile=profile,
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
            description = "install and project tests" if plan.test else "install"
            validation = ValidationResult(
                passed=True,
                tests=tuple(
                    TestResult(name=f"{label} {description}", passed=True)
                    for label in ("first clean", "second clean")
                ),
            )
            reason = (
                "Install and project tests passed twice"
                if plan.test
                else "no project tests; install-only validation"
            )
            diff = _publish(source.workspace, output, adapter, job, candidate)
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
            else "No plausible alternative release",
        )
