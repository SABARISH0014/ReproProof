"""Bounded Python repair orchestration for the first Linux execution slice."""

import hashlib
import shutil
import tarfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from difflib import unified_diff
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from time import monotonic
from typing import Literal, Protocol
from uuid import uuid4

from reproproof.acquisition import AcquiredProject, acquire_local
from reproproof.adapters.python import READ_LIMIT, PythonAdapter
from reproproof.ai_agent import IN_LOG, AiAgent
from reproproof.ai_failover import AiJob
from reproproof.ai_provider import MAX_REQUESTS, MAX_TOKENS, KeyRing, OwnKeyFound
from reproproof.ai_tools import _holds_own_key
from reproproof.cases import resolve_oracle_command
from reproproof.classifier import (
    MAX_EXCERPT,
    FailureCategory,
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
    ManifestEdit,
    RepairCandidate,
    RepairResult,
    TargetSpec,
    TestResult,
    ValidationResult,
    is_project_path,
)
from reproproof.dependency_graph import DependencyGraph
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    is_cleanup,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import (
    STEP_OUTPUT_LIMIT,
    WORKDIR,
    InstallPolicy,
    ProjectContainer,
    Step,
    project_container,
    remaining_seconds,
    step_subprocess_executor,
)
from reproproof.failure_targets import RepairTargets
from reproproof.fixed_versions import FixedVersions, limit_in_conflict
from reproproof.hybrid_search import HybridStrategy, hybrid_repair
from reproproof.interfaces import Argv, CommandPlan
from reproproof.key_guard import (
    copy_safely,
    refuse_api_keys,
    refuse_keys_in_validation,
)
from reproproof.python_candidates import CandidateRefused, propose_candidates
from reproproof.python_index import (
    INDEX_TIMEOUT,
    IndexClient,
    IndexErrorResponse,
    JobIndex,
)
from reproproof.search_candidates import CandidateBatch, generate_candidates
from reproproof.search_fallback import Fallback, find_fallback
from reproproof.search_loop import (
    LogEvidence,
    RunResult,
    RunStatus,
    SearchLimits,
    SearchOutcome,
    index_unreachable,
    read_log,
    search_repair,
)
from reproproof.search_patch import DESTINATION
from reproproof.search_structures import Termination
from reproproof.search_trace import SearchTrace
from reproproof.source_tree import read_regular_file

NATIVE_STEP_SECONDS = 60.0
EMULATED_STEP_SECONDS = 120.0
EMULATED_SOURCE_STEP_SECONDS = 240.0
WALL_SECONDS = 600
MAX_STEP_SECONDS = 86400
MAX_TOTAL_SECONDS = 86400
TIME_EXPIRED = "wall-clock budget"
# The report holds at most 1 MB of text in one field.
MAX_FILE_DIFF = 400_000
Outcome = Literal["compatible", "repaired", "not_repaired", "unavailable"]
# What chose the candidates: the bounded search, or the older single-pass method.
RepairMethod = Literal["search", "single-pass"]
# "full" means that a supplied oracle passed in both clean runs.
RepairValidation = Literal["full", "limited"]
# Starts the AI requests of one job. It gets the seconds that the job has left.
StartAi = Callable[[float], AiJob]
NOT_SHOWN = "Not shown, because one of your own API keys was found"
# Receives the captured output of a failed project step while it is in memory.
LogReader = Callable[[Step, CommandResult, FailureClassification], None]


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
    # Set only when the bounded search was used.
    search: SearchOutcome | None = None
    # Empty if no candidate was needed or possible before a method was chosen.
    method: RepairMethod | None = None
    # Why the single-pass method took over from the search.
    fallback: Fallback | None = None
    # What the AI did, and who suggested the candidate. Set only if the AI search began.
    ai: dict[str, object] | None = None
    ai_chosen: tuple[dict[str, object], ...] = ()
    # Who proposed each candidate of a hybrid search. Set only if that search began.
    hybrid: dict[str, object] | None = None
    # The record of an npm search, and what else the report says about an npm job.
    npm_search: dict[str, object] | None = None
    npm: dict[str, object] | None = None

    @property
    def repair_validation(self) -> RepairValidation | None:
        """Tell how far a published repair was checked."""
        if self.outcome != "repaired":
            return None
        return "full" if self.result.verified else "limited"


def oracle_passed_twice(attempts: Sequence[Attempt]) -> bool:
    """Whether the last two runs were candidate runs that a supplied oracle passed.

    A repair is published directly after its second check. This reads the runs
    themselves, so that no announced mode can make a repair verified. The step "oracle"
    exists only with a supplied oracle.
    """
    # The first run is the baseline.
    checked = attempts[1:][-2:]
    return len(checked) == 2 and all(
        item.step == "oracle" and item.state == JobState.SUCCESS for item in checked
    )


def check_repair_contract(result: RepairResult) -> RepairResult:
    """Apply the contract's rules for verified repairs, whatever `verified` says.

    The frozen contract checks the edits and the evidence only if `verified` is true. A
    limited repair is published too, so it must pass the same checks. Raises ValueError.
    """
    RepairResult.model_validate(dict(result) | {"verified": True})
    return result


@dataclass(frozen=True)
class SuppliedValidation:
    commands: tuple[Argv, ...]
    expected_exit_status: int = 0
    files: tuple[tuple[str, bytes], ...] = ()

    def __post_init__(self) -> None:
        # An iterator would be used up here and leave nothing to run later.
        commands = tuple(
            argv if isinstance(argv, str) else tuple(argv) for argv in self.commands
        )
        object.__setattr__(self, "commands", commands)
        object.__setattr__(self, "files", tuple(self.files))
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
def _copy(source: Path, own_keys: KeyRing | None = None) -> Iterator[AcquiredProject]:
    workspace = copy_safely(lambda: acquire_local(source), own_keys)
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


class EditAdapter(Protocol):
    def apply_edit(
        self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
    ) -> None: ...


def _apply(
    adapter: EditAdapter,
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
    read_output: LogReader | None = None,
    keep_late: bool = False,
    check_install: Callable[[CommandResult], None] | None = None,
    limits: bytes | None = None,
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
            limits=limits,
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
                read_output,
                keep_late,
                check_install,
            )
        if container.cleanup_note:
            limit = MAX_EXCERPT - len(container.cleanup_note)
            attempt = replace(
                attempt, logs=attempt.logs[:limit] + container.cleanup_note
            )
        if not keep_late and remaining() <= 0 and attempt.state != JobState.UNAVAILABLE:
            return _budget_expired(label, attempt.step)
        return attempt


def infrastructure_exit(code: int | None) -> bool:
    """Tell whether an exit code says nothing about the project.

    There is no code after a time-out. Docker uses 125 to 127, a signal gives a
    negative code or one above 128, and Windows has its own range for crashes.
    """
    return (
        code is None
        or code < 0
        or 125 <= code <= 127
        or 128 < code <= 192
        or 0xC0000000 <= code <= 0xFFFFFFFF
    )


def _run_steps(
    label: str,
    plan: CommandPlan,
    container: ProjectContainer,
    timeout: float,
    remaining: Callable[[], float],
    install_policy: InstallPolicy,
    workspace: Path,
    supplied_validation: SuppliedValidation | None,
    read_output: LogReader | None = None,
    keep_late: bool = False,
    check_install: Callable[[CommandResult], None] | None = None,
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
            commands = tuple(supplied_validation.stage(workspace))
            if not commands:
                # Without a command nothing would be checked, yet the run would pass.
                return Attempt(
                    label,
                    JobState.UNAVAILABLE,
                    step,
                    None,
                    "The supplied oracle has no command to run",
                    interruption="execution.environment",
                )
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
            if step == "install" and check_install is not None:
                # Before anything else, so that no result of the install skips it.
                check_install(result)
            if remaining() <= 0 and not (keep_late and result.exit_code is not None):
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
                infrastructure_exit(code)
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
            if read_output is not None and not infrastructure:
                read_output(step, result, diagnosis)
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
        interruption=TIME_EXPIRED,
    )


def _oracle_failure(label: str, result: CommandResult, expected: int) -> Attempt | None:
    code = result.exit_code
    infrastructure = (
        infrastructure_exit(code)
        or result.interruption is not None
        or (code == 75 and b"INFRASTRUCTURE_ERROR" in result.stdout.splitlines())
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


def _tail(stream: bytes, size: int) -> bytes:
    """Return whole lines from the end of a captured stream."""
    kept = stream[-size:] if size else b""
    # A stream that the capture cut has STEP_OUTPUT_LIMIT bytes, which is always
    # more than `size`.
    if len(stream) <= size or stream[: len(stream) - size].endswith(b"\n"):
        return kept
    # Part of a line can look like another message.
    return kept.partition(b"\n")[2]


class _FullLogs:
    """Hold the output of failed installs from before `_InstallLog` cuts it.

    It is only searched for the user's own keys. An error report does not show it.
    """

    def __init__(self) -> None:
        self._kept: list[tuple[LogEvidence, bytes]] = []

    def keep(self, evidence: LogEvidence, result: CommandResult) -> None:
        self._kept.append((evidence, result.stdout + b"\n" + result.stderr))

    def read(self, evidence: LogEvidence) -> bytes:
        # Two logs can give equal evidence, so the object itself decides.
        return next(log for known, log in self._kept if known is evidence)


class _InstallLog:
    """Hold what the latest failed install said, for the bounded search."""

    def __init__(self, full: _FullLogs | None = None, *, limits: bool = False) -> None:
        self._full = full
        self._limits = limits
        # A limit had a part in a conflict that pip reported, or this is unclear.
        self.limited = False
        self.evidence: LogEvidence | None = None
        self.unreachable = False

    def read(
        self, step: Step, result: CommandResult, failure: FailureClassification
    ) -> None:
        if step != "install":
            return
        # Both streams together are capped here, and pip's errors come first.
        size = len(result.stdout) + len(result.stderr)
        errors = _tail(result.stderr, STEP_OUTPUT_LIMIT - 1)
        output = _tail(result.stdout, STEP_OUTPUT_LIMIT - 1 - len(errors))
        limited = self._limits and limit_in_conflict(output, errors)
        self.evidence = read_log(
            failure,
            output + b"\n" + errors,
            capped=size >= STEP_OUTPUT_LIMIT,
            limited=limited,
        )
        self.unreachable = index_unreachable(errors, output, limited=limited)
        # A lost index says nothing about the limits.
        self.limited = limited and not self.unreachable
        if self._full is not None:
            self._full.keep(self.evidence, result)

    def correct(self, attempt: Attempt) -> Attempt:
        """Record a lost index as unavailable, not as a failure of the project."""
        if not self.unreachable or attempt.state != JobState.FAILURE:
            return attempt
        return replace(
            attempt,
            state=JobState.UNAVAILABLE,
            exit_code=None,
            classification=FailureClassification(
                "unknown",
                "low",
                "execution.environment",
                reason="The package index was unreachable",
            ),
            interruption="execution.environment",
        )

    def result(self, attempt: Attempt) -> RunResult:
        if attempt.state == JobState.SUCCESS:
            return RunResult(RunStatus.PASSED, attempt.step)
        if attempt.interruption == TIME_EXPIRED:
            return RunResult(RunStatus.OUT_OF_TIME, attempt.step)
        if attempt.state == JobState.UNAVAILABLE:
            # An oracle that cannot run could not confirm another candidate.
            ends = attempt.startup_failed or attempt.step == "oracle"
            return RunResult(
                RunStatus.UNAVAILABLE if ends else RunStatus.INTERRUPTED,
                attempt.step,
                self.evidence if self.unreachable else None,
            )
        if attempt.step == "oracle":
            return RunResult(RunStatus.REJECTED_BY_ORACLE, attempt.step)
        log = self.evidence if attempt.step == "install" else None
        return RunResult(RunStatus.FAILED, attempt.step, log)


def _file_diff(name: str, old: Path, new: Path) -> str:
    """Show the changed lines. A very long lockfile change is shown by its hashes only."""
    before, after = old.read_bytes(), new.read_bytes()
    lines = unified_diff(
        before.decode("utf-8").splitlines(keepends=True),
        after.decode("utf-8").splitlines(keepends=True),
        fromfile=f"a/{name}",
        tofile=f"b/{name}",
        n=0,
    )
    diff = "".join(
        line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
        for line in lines
    )
    if name != "package-lock.json" or len(diff) <= MAX_FILE_DIFF:
        return diff
    hashes = (hashlib.sha256(data).hexdigest() for data in (before, after))
    return (
        f"--- a/{name}\n+++ b/{name}\n"
        f"# Too long to show. SHA-256 before and after: {' '.join(hashes)}\n"
    )


def _publish(
    source: Path,
    output: Path,
    adapter: EditAdapter,
    job: JobSpec,
    candidate: RepairCandidate,
    remaining: Callable[[], float],
) -> str | None:
    if remaining() <= 0:
        return None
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
        diff = redact(
            "".join(
                _file_diff(edit.path, source / edit.path, project / edit.path)
                for edit in candidate.edits
            )
        )
        (staged / "dependency.diff").write_bytes(diff.encode("utf-8"))
        if remaining() <= 0:
            return None
        staged.rename(output)
    return diff


def build_result(
    job: JobSpec,
    attempts: Sequence[Attempt],
    profile: EnvironmentProfile | None,
    outcome: Outcome,
    reason: str,
    candidate: RepairCandidate | None = None,
    validation: ValidationResult | None = None,
    diff: str = "",
) -> RepairResult:
    """Build the result of one job from its runs. The first run is the baseline."""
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
                target=job.target,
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
    return RepairResult(
        job=job,
        execution=execution,
        candidate=candidate,
        validation=validation,
        evidence=evidence,
        verified=outcome == "repaired" and oracle_passed_twice(attempts),
    )


def bounded_executor(
    command_executor: CommandExecutor, remaining: Callable[[], float]
) -> CommandExecutor:
    """Let no command run longer than the job has left."""

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if is_cleanup(argv):
            # It has its own short limit, also when the time of the job is over.
            return command_executor(
                argv, timeout=timeout, output_limit=output_limit
            )
        available = remaining()
        if tuple(argv[:2]) == ("docker", "exec") and available < timeout:
            return CommandResult(None, interruption="timeout")
        timeout = min(timeout, available)
        if timeout <= 0:
            return CommandResult(None, interruption="timeout")
        return command_executor(argv, timeout=timeout, output_limit=output_limit)

    return execute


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
    search: SearchLimits | None = None,
    own_keys: KeyRing | None = None,
    searched: tuple[str, KeyRing | None] | None = None,
    ai: StartAi | None = None,
    hybrid: bool = False,
    fixed: FixedVersions | None = None,
) -> RepairReport:
    """Run baseline, bounded candidates, then an independent clean confirmation.

    `search` turns on the bounded search with these limits. The single-pass
    method is then used only for the cases `find_fallback` names. The time limit
    is `wall_seconds`, or `deadline` if that is earlier. `own_keys` holds the loaded
    AI keys, if there are any. A project with an API key is refused at the start.
    `searched` is the hash of a source tree that `refuse_api_keys` has already searched,
    and the keys that it searched for. With other keys, everything is searched again.
    With `ai`, the AI chooses the candidates of the bounded search. The rule-based
    methods are then never used, whatever happens to the AI. With `hybrid` as well, the
    rules go first and the AI helps them. The single-pass method may then follow under the
    same conditions as after the rules, but never after a usable answer of the AI.
    `fixed` gives upper limits for every install and saved index data. `index` is then
    never asked, by any method.
    """
    if fixed is not None:
        index = fixed.index
    if step_timeout is not None and not 1 <= step_timeout <= MAX_STEP_SECONDS:
        raise ValueError("Invalid step timeout")
    if not 1 <= wall_seconds <= MAX_TOTAL_SECONDS:
        raise ValueError("Invalid total timeout")
    if install_policy not in ("wheel-only", "allow-source"):
        raise ValueError("Invalid install policy")
    if ai is not None and (search is None or own_keys is None):
        raise ValueError("The AI search needs search limits and the loaded keys")
    if hybrid and ai is None:
        raise ValueError("The hybrid search needs the AI")
    budget = JobBudget(
        timeout_seconds=wall_seconds,
        memory_mb=2048,
        max_provider_calls=0 if ai is None else MAX_REQUESTS,
        max_tokens=0 if ai is None else MAX_TOKENS,
    )
    started = clock() if started_at is None else started_at
    adapter = PythonAdapter()
    attempts: list[Attempt] = []
    profile: EnvironmentProfile | None = None
    method: RepairMethod | None = None
    found: SearchOutcome | None = None
    fallback: Fallback | None = None
    agent: AiAgent | None = None
    both: HybridStrategy | None = None
    full_logs = _FullLogs() if ai is not None else None
    validation_mode: Literal["install-only", "declared-tests", "supplied-oracle"] = (
        "supplied-oracle" if supplied_validation else "install-only"
    )

    def remaining() -> float:
        now = clock()
        available = remaining_seconds(wall_seconds, started, now)
        return min(available, deadline - now) if deadline is not None else available

    def bounded(command_executor: CommandExecutor) -> CommandExecutor:
        return bounded_executor(command_executor, remaining)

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
    with _copy(project, own_keys) as source:
        # The hash does not cover the names of empty folders.
        refuse_api_keys(
            source.workspace,
            own_keys,
            names_only=searched is not None
            and searched[0] == source.source_tree_sha256
            and searched[1] is own_keys,
        )
        if supplied_validation:
            refuse_keys_in_validation(
                supplied_validation.files, supplied_validation.commands, own_keys
            )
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
            result = build_result(
                job, attempts, profile, outcome, reason, candidate, validation, diff
            )
            chosen: list[dict[str, object]] = []
            if agent is not None and found is not None and found.candidate is not None:
                chosen = (
                    agent.chosen(found.candidate)
                    if both is None
                    else both.chosen_from_ai()
                )
            return RepairReport(
                outcome,
                reason,
                check_repair_contract(result) if outcome == "repaired" else result,
                tuple(attempts),
                install_policy,
                validation_mode,
                found,
                method,
                fallback,
                agent.record() if agent is not None else None,
                tuple(chosen),
                both.record() if both is not None else None,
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

        install_log = _InstallLog(full_logs, limits=fixed is not None)

        def check_install(result: CommandResult) -> None:
            assert own_keys is not None
            if agent is not None:
                agent.check_output(result.stdout + b"\n" + result.stderr)
            elif _holds_own_key(result.stdout + b"\n" + result.stderr, own_keys):
                # The baseline runs before the AI starts.
                raise OwnKeyFound((IN_LOG,))

        def stopped_for_own_key(error: OwnKeyFound) -> RepairReport:
            # Nothing that the project printed is shown any more.
            attempts[:] = [
                replace(item, logs=NOT_SHOWN, classification=None) for item in attempts
            ]
            return report(
                "unavailable",
                "The job was stopped, because one of your own API keys was found in: "
                f"{', '.join(error.places)}",
            )

        def run(label: str, candidate: RepairCandidate | None = None) -> Attempt:
            nonlocal install_log
            install_log = _InstallLog(full_logs, limits=fixed is not None)
            started = clock()
            stopped: OwnKeyFound | None = None
            try:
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
                    read_output=install_log.read
                    if search is not None or fixed is not None
                    else None,
                    # The search needs the result of a finished run even if cleaning up
                    # took too long. It never verifies anything after the limit.
                    keep_late=method == "search" and candidate is not None,
                    check_install=check_install if ai is not None else None,
                    limits=fixed.limits if fixed is not None else None,
                )
            except OwnKeyFound as error:
                # The run is still listed, without anything that it printed.
                stopped = error
                attempt = Attempt(
                    label,
                    JobState.UNAVAILABLE,
                    "install",
                    None,
                    NOT_SHOWN,
                    interruption="execution.interrupted",
                )
            attempt = install_log.correct(attempt)
            attempt = replace(
                attempt, duration_seconds=round(max(0.0, clock() - started), 6)
            )
            attempts.append(attempt)
            if fixed is not None and install_log.limited:
                fixed.limit_conflicts.append(label)
            if on_attempt is not None:
                on_attempt(attempt)
            if stopped is not None:
                raise stopped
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

        def two_clean_runs() -> ValidationResult:
            description = (
                "install and supplied oracle"
                if supplied_validation
                else "install and project tests"
                if plan.test
                else "install"
            )
            return ValidationResult(
                passed=True,
                tests=tuple(
                    TestResult(name=f"{label} {description}", passed=True)
                    for label in ("first clean", "second clean")
                ),
            )

        try:
            baseline = run("baseline")
        except OwnKeyFound as error:
            return stopped_for_own_key(error)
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
                else "The package index was unreachable"
                if install_log.unreachable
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
        if search is not None:
            baseline_log = install_log.evidence
            assert baseline_log is not None
            method = "search"
            # The rules and the AI read the same answer about each package.
            job_index = JobIndex(index)

            def run_candidate(candidate: RepairCandidate, label: str) -> RunResult:
                attempt = run(label, candidate)
                return install_log.result(attempt)

            def propose(
                targets: RepairTargets,
                graph: DependencyGraph,
                category: FailureCategory,
                *,
                timeout: float,
                trace: SearchTrace,
            ) -> CandidateBatch:
                return generate_candidates(
                    targets,
                    graph,
                    job_index,
                    target,
                    category=category,
                    timeout=min(timeout, remaining()),
                    profile=profile,
                    wheel_only=install_policy == "wheel-only",
                    trace=trace,
                    now=clock,
                )

            text = ""
            if manifest.path == DESTINATION:
                data = read_regular_file(source.workspace / DESTINATION, READ_LIMIT)
                # Text that is not UTF-8 is left empty and reported as unsupported.
                with suppress(UnicodeDecodeError):
                    text = data.decode("utf-8")
            if ai is not None:
                assert own_keys is not None and full_logs is not None
                left = remaining()
                if left <= 0:
                    return report("unavailable", "Insufficient wall-clock budget")
                agent = AiAgent(
                    # A later end than that of the search could wait for nothing.
                    ai(left),
                    job_index,
                    target,
                    read_log=full_logs.read,
                    own_keys=own_keys,
                    profile=profile,
                    wheel_only=install_policy == "wheel-only",
                    now=clock,
                )
                if hybrid:
                    both = HybridStrategy(propose, agent)
            start = (
                partial(search_repair, propose=agent or propose)
                if both is None
                else partial(hybrid_repair, strategy=both)
            )
            try:
                found = start(
                    text,
                    baseline_log,
                    target=target,
                    profile=profile,
                    allowed_edits=job.allowed_edits if text else (),
                    run=run_candidate,
                    has_oracle=supplied_validation is not None,
                    # The job's own deadline can come before its time limit.
                    limits=replace(
                        search,
                        wall_seconds=wall_seconds
                        if deadline is None
                        else min(wall_seconds, deadline - started),
                    ),
                    run_seconds=timeout,
                    now=clock,
                    started=started,
                )
            except OwnKeyFound as error:
                return stopped_for_own_key(error)
            status = found.result.status
            chosen = (
                found.candidate.state.to_candidate(text, candidate_id="search")
                if found.candidate is not None
                else None
            )
            reason = f"{status.value}: {found.result.reason}"
            if status in (Termination.VERIFIED, Termination.LIMITED_VALIDATION):
                assert chosen is not None
                diff = _publish(
                    source.workspace, output, adapter, job, chosen, remaining
                )
                if diff is None:
                    return report(
                        "unavailable", "Budget exhausted before publishing", chosen
                    )
                return report("repaired", reason, chosen, two_clean_runs(), diff)
            if agent is None or (both is not None and agent.rules_may_repair):
                fallback = find_fallback(
                    source.workspace,
                    text,
                    baseline_log,
                    found,
                    lambda: remaining() <= 0,
                )
            if agent is not None and not agent.asked:
                reason = f"The AI was not asked. {reason}"
            # The older method uses rules, so it never follows an AI search.
            if fallback is None:
                return report(
                    "unavailable"
                    if status is Termination.INFRASTRUCTURE_UNAVAILABLE
                    else "not_repaired",
                    reason,
                    chosen,
                )
        method = "single-pass"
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
            try:
                accepted = run(candidate.candidate_id, candidate)
            except OwnKeyFound as error:
                return stopped_for_own_key(error)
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
            try:
                confirmed = run(f"{candidate.candidate_id}-validation", candidate)
            except OwnKeyFound as error:
                return stopped_for_own_key(error)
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
            return report("repaired", reason, candidate, two_clean_runs(), diff)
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
