"""Repair one npm project: first run, search, two clean runs, and the published result."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

from reproproof.adapters.node import LOCKFILE, MANIFEST, NodeAdapter
from reproproof.ai_provider import KeyRing
from reproproof.classifier import redact
from reproproof.contracts import (
    EnvironmentProfile,
    JobBudget,
    JobSpec,
    JobState,
    ManifestEdit,
    RepairCandidate,
    TargetSpec,
    TestResult,
    ValidationResult,
)
from reproproof.environment import (
    CommandExecutor,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import remaining_seconds, step_subprocess_executor
from reproproof.key_guard import refuse_api_keys, refuse_keys_in_validation
from reproproof.node_runtime import NODE
from reproproof.npm_candidate import (
    NotRepairable,
    change_manifest,
    files_for_npm,
    find_request,
    finish_lockfile,
    locked_version,
    new_gaps,
)
from reproproof.npm_errors import OUTAGES, Cause
from reproproof.npm_lockfile import MAX_BYTES
from reproproof.npm_registry import (
    JobRegistry,
    RegistryClient,
    RegistryUnavailable,
    RegistryUnclear,
)
from reproproof.npm_run import (
    NpmRun,
    TestState,
    run_npm_project,
    with_notes,
    write_lockfile,
)
from reproproof.npm_search import (
    NpmContext,
    NpmSearch,
    NpmSearchOutcome,
    Strategy,
    TryResult,
    VersionFilter,
    nearest_first,
    npm_target,
)
from reproproof.npm_versions import read_version, satisfies
from reproproof.output_safety import credential_content
from reproproof.repair import (
    EMULATED_STEP_SECONDS,
    MAX_STEP_SECONDS,
    MAX_TOTAL_SECONDS,
    NATIVE_STEP_SECONDS,
    TIME_EXPIRED,
    WALL_SECONDS,
    Attempt,
    Outcome,
    RepairReport,
    SuppliedValidation,
    _copy,
    _input_digest,
    _publish,
    bounded_executor,
    build_result,
    check_repair_contract,
)
from reproproof.search_loop import DEFAULT_LIMITS, RunStatus, SearchLimits
from reproproof.search_structures import Termination
from reproproof.source_tree import read_regular_file
from reproproof.system_sleep import SLEPT_SECONDS, asleep_seconds

UNCLEANED = re.compile(r"; Docker cleanup (?:was not confirmed|could not be started)")
REPAIRABLE = ("npm.bad-platform", "npm.no-version")
CAUSES: dict[Cause, str] = {
    "network": "The network or the package registry was lost",
    "docker": "Docker was lost or did not answer",
    "sleep": "The computer slept during the job",
    "time": "The job or one of its steps used up its time",
    "too-large": "The project needs more memory or space than a container has",
    "no-lockfile": "An optional package is missing, and there is no lockfile. A cut-off "
    "answer of the registry looks the same",
    "other": "A run gave no usable result",
}


def _text(path: Path) -> str:
    return read_regular_file(path, MAX_BYTES).decode("utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Repair:
    """The state of one job. `repair_npm_project` is the only way to start it."""

    def __init__(
        self,
        source: Path,
        job: JobSpec,
        image: str,
        *,
        executor: CommandExecutor,
        timeout: float,
        remaining: Callable[[], float],
        clock: Callable[[], float],
        validation: SuppliedValidation | None,
        on_attempt: Callable[[Attempt], None] | None,
        slept: Callable[[], bool],
        registry: JobRegistry,
        untested: TestState,
    ) -> None:
        self.source, self.job, self.image = source, job, image
        self.executor, self.timeout, self.remaining = executor, timeout, remaining
        self.clock, self.validation, self.on_attempt = clock, validation, on_attempt
        self.slept, self.registry, self.untested = slept, registry, untested
        # What the next log must say about the container that wrote a lockfile.
        self.notes = ""
        self.adapter = NodeAdapter()
        self.attempts: list[Attempt] = []
        self.last: NpmRun | None = None
        self.manifest = _text(source / MANIFEST)
        self.lockfile = (
            _text(source / LOCKFILE) if (source / LOCKFILE).is_file() else None
        )
        # One candidate for each version, so that both clean runs get the same bytes.
        self.candidates: dict[str, RepairCandidate] = {}

    def note(self, run: NpmRun, started: float) -> NpmRun:
        seconds = round(max(0.0, self.clock() - started), 6)
        run = replace(run, attempt=replace(run.attempt, duration_seconds=seconds))
        if run.cause == "time" and self.slept():
            run = replace(run, cause="sleep")
        self.attempts.append(run.attempt)
        self.last = run
        if self.on_attempt is not None:
            self.on_attempt(run.attempt)
        return run

    def run(
        self, label: str, candidate: RepairCandidate | None = None, notes: str = ""
    ) -> NpmRun:
        started = self.clock()
        run = run_npm_project(
            label,
            self.source,
            self.job.target,
            self.image,
            executor=self.executor,
            timeout=self.timeout,
            remaining=self.remaining,
            candidate=candidate,
            allowed_edits=self.job.allowed_edits,
            validation=self.validation,
            adapter=self.adapter,
        )
        run = replace(run, attempt=with_notes(run.attempt, notes))
        return self.note(run, started)

    def prepare(
        self, label: str, context: NpmContext, version: str
    ) -> RepairCandidate | NpmRun:
        """Write the files of one candidate. A run comes back if npm refused it."""
        request = context.request
        files = {
            MANIFEST: change_manifest(
                self.manifest, request, request.with_version(version)
            )
        }
        if self.lockfile is not None:
            written = write_lockfile(
                label,
                self.source,
                self.job.target,
                self.image,
                files_for_npm(self.manifest, self.lockfile, request, version),
                executor=self.executor,
                timeout=self.timeout,
                remaining=self.remaining,
            )
            if isinstance(written, NpmRun):
                return written
            data, self.notes = written
            files[LOCKFILE] = finish_lockfile(
                data, self.lockfile, files[MANIFEST], request, version
            )
            reason, late = "", False
            try:
                if lost := self.lost_package(files[LOCKFILE], request.package):
                    reason = (
                        f"npm left {lost} out of the new lockfile, but the registry "
                        "has it"
                    )
            except RegistryUnavailable as error:
                # npm already ran, so this was a try, and the report must show it.
                reason, late = str(error), error.late and self.remaining() <= 0
            if reason:
                return NpmRun(
                    Attempt(
                        *(label, JobState.UNAVAILABLE, "install", None, reason),
                        interruption=TIME_EXPIRED if late else None,
                    ),
                    self.untested,
                    cause="time" if late else "network",
                )
        if any(
            redact(text) != text or credential_content(text.encode("utf-8"))
            for text in files.values()
        ):
            raise NotRepairable("The new files hold text that looks like a key")
        before = {MANIFEST: self.manifest, LOCKFILE: self.lockfile or ""}
        return RepairCandidate(
            candidate_id="search",
            edits=tuple(
                ManifestEdit(
                    path=name,
                    op="replace",
                    before_sha256=_sha(before[name]),
                    replacement=text,
                )
                for name, text in files.items()
                if text != before[name]
            ),
            rationale=f"{request.package} {request.text} -> "
            f"{request.with_version(version)}",
            strategy="rule",
        )

    def lost_package(self, lockfile: str, chosen: str) -> str | None:
        """An optional package that npm left out because it could not be loaded.

        npm ends with 0 then, and after an answer that was cut off even its log is silent.
        """
        for name, text in sorted(new_gaps(lockfile, self.lockfile or "", chosen)):
            try:
                package = self.registry.package(name)
            except RegistryUnclear as error:
                raise NotRepairable(f"{name} is missing. {error}") from error
            found = [
                satisfies(version, text)
                for release in (package.releases if package else ())
                if (version := read_version(release.version)) is not None
            ]
            if package is not None and (True in found or text.strip() in package.tags):
                return name
            if None in found:
                raise NotRepairable(
                    f"{name} is missing in the new lockfile for an unknown reason"
                )
        return None

    def attempt(
        self, context: NpmContext, label: str, version: str, second: bool
    ) -> TryResult:
        """One try: the new lockfile, then a clean run. The second run only repeats it."""
        started = self.clock()
        run: NpmRun | None = None
        notes = ""
        if not second:
            try:
                prepared = self.prepare(label, context, version)
            except NotRepairable as error:
                prepared = NpmRun(
                    Attempt(label, JobState.FAILURE, "install", None, str(error)),
                    self.untested,
                )
            notes, self.notes = self.notes, ""
            if isinstance(prepared, NpmRun):
                prepared = replace(
                    prepared,
                    attempt=with_notes(prepared.attempt, notes),
                    test=self.untested,
                )
                run = self.note(prepared, started)
            else:
                self.candidates[version] = prepared
        if run is None:
            run = self.run(label, self.candidates[version], notes)
        return TryResult(
            self.status(run), run.attempt.step, round(self.clock() - started, 6)
        )

    def status(self, run: NpmRun) -> RunStatus:
        attempt = run.attempt
        if attempt.state == JobState.SUCCESS:
            return RunStatus.PASSED
        if attempt.state == JobState.FAILURE:
            return (
                RunStatus.REJECTED_BY_ORACLE
                if attempt.step == "oracle"
                else RunStatus.FAILED
            )
        # An outage ends the search, or it would count as a version that does not work.
        if run.cause in OUTAGES:
            return RunStatus.UNAVAILABLE
        return (
            RunStatus.OUT_OF_TIME
            if attempt.interruption == TIME_EXPIRED
            else RunStatus.INTERRUPTED
        )


def repair_npm_project(
    project: Path,
    target: TargetSpec,
    image: str,
    allowed_edits: tuple[str, ...],
    output: Path,
    *,
    executor: CommandExecutor,
    registry: RegistryClient,
    step_executor: CommandExecutor | None = None,
    clock: Callable[[], float] = monotonic,
    wall_seconds: int = WALL_SECONDS,
    step_timeout: int | None = None,
    supplied_validation: SuppliedValidation | None = None,
    analyse_only: bool = False,
    job_id: str | None = None,
    on_attempt: Callable[[Attempt], None] | None = None,
    started_at: float | None = None,
    own_keys: KeyRing | None = None,
    searched: tuple[str, KeyRing | None] | None = None,
    limits: SearchLimits = DEFAULT_LIMITS,
    strategy: Strategy = nearest_first,
    asleep: Callable[[], float] = asleep_seconds,
) -> RepairReport:
    """Repair a project in the same way as `repair_project`, but always by the search.

    There is no single-pass method for npm. `strategy` only suggests versions. Every
    container of the job shares `wall_seconds`.
    """
    if step_timeout is not None and not 1 <= step_timeout <= MAX_STEP_SECONDS:
        raise ValueError("Invalid step timeout")
    if not 1 <= wall_seconds <= MAX_TOTAL_SECONDS:
        raise ValueError("Invalid total timeout")
    started = clock() if started_at is None else started_at
    slept_before = asleep()

    def remaining() -> float:
        return remaining_seconds(wall_seconds, started, clock())

    def slept() -> bool:
        return asleep() - slept_before >= SLEPT_SECONDS

    if step_executor is None:
        step_executor = (
            step_subprocess_executor if executor is subprocess_executor else executor
        )
    project, output = project.absolute(), output.absolute()
    if output.resolve().is_relative_to(project.resolve()):
        raise ValueError("The output directory must be outside the original project")
    if output.exists() or output.is_symlink():
        raise FileExistsError("The output directory already exists")
    with _copy(project, own_keys) as source:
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
        plan = NodeAdapter().commands(source.workspace, target)
        mode: Literal["install-only", "declared-tests", "supplied-oracle"] = (
            "supplied-oracle"
            if supplied_validation
            else "declared-tests"
            if plan.test
            else "install-only"
        )
        job = JobSpec(
            job_id=job_id or f"repair-{uuid4().hex}",
            ecosystem="node",
            target=target,
            source_tree_sha256=source.source_tree_sha256,
            input_sha256=_input_digest(source.workspace),
            budget=JobBudget(
                timeout_seconds=wall_seconds,
                memory_mb=2048,
                max_provider_calls=0,
                max_tokens=0,
            ),
            requested_execution="any",
            allowed_edits=allowed_edits,
        )
        profile: EnvironmentProfile | None = None
        state: _Repair | None = None
        found: NpmSearchOutcome | None = None

        def record(cause: Cause | None, candidate: RepairCandidate | None) -> object:
            last = state.last if state is not None else None
            return {
                "test": last.test
                if last is not None
                else "not run"
                if plan.test
                else "not declared",
                "unavailable": None
                if cause is None
                else {
                    "kind": "outage" if cause in OUTAGES else "result",
                    "cause": cause,
                },
                "change": None
                if found is None or found.chosen is None
                else {
                    "package": found.request.package,
                    "before": found.request.text,
                    "after": found.request.with_version(found.chosen),
                },
                "changed_files": []
                if candidate is None
                else [edit.path for edit in candidate.edits],
                "skipped": []
                if found is None
                else [
                    {"version": item.version, "reason": item.reason}
                    for item in found.skipped
                ],
                "skipped_count": 0 if found is None else found.skipped_count,
            }

        def report(
            outcome: Outcome,
            reason: str,
            candidate: RepairCandidate | None = None,
            validation: ValidationResult | None = None,
            diff: str = "",
            cause: Cause | None = None,
        ) -> RepairReport:
            attempts = state.attempts if state is not None else []
            if any(UNCLEANED.search(item.logs) for item in attempts):
                reason += ". Docker did not confirm that every container was removed"
            result = build_result(
                job, attempts, profile, outcome, reason, candidate, validation, diff
            )
            extra = record(cause, candidate)
            assert isinstance(extra, dict)
            return RepairReport(
                outcome,
                reason,
                check_repair_contract(result) if outcome == "repaired" else result,
                tuple(attempts),
                "wheel-only",
                mode,
                method="search" if found is not None else None,
                npm_search=found.record() if found is not None else None,
                npm=extra,
            )

        def unavailable(
            cause: Cause, text: str = "", candidate: RepairCandidate | None = None
        ) -> RepairReport:
            if cause == "time" and slept():
                cause = "sleep"
            reason = f"{CAUSES[cause]}. {text}" if text else CAUSES[cause]
            return report("unavailable", reason, candidate, cause=cause)

        if step_timeout is not None and step_timeout > wall_seconds:
            return unavailable("time", "Insufficient wall-clock budget")
        try:
            profile = probe_target(
                bounded_executor(executor, remaining), image, target, NODE
            )
        except ProbeUnavailable as error:
            profile = error.profile
            reached: Cause = "docker" if error.outage else "other"
            if remaining() <= 0 and (error.late or not error.outage):
                reached = "time"
            return unavailable(reached, str(error))
        if (
            profile.execution == "unknown"
            or not target.accepts(profile.observed)
            or not all(item.verdict == "supports" for item in profile.provenance)
        ):
            # The probe ran, but Docker did not say on what kind of computer.
            no_host = profile.execution == "unknown" and target.accepts(
                profile.observed
            )
            return unavailable(
                "docker" if no_host else "other",
                "The probe did not confirm the requested execution environment",
            )
        timeout = (
            step_timeout
            if step_timeout is not None
            else NATIVE_STEP_SECONDS
            if profile.execution == "native"
            else EMULATED_STEP_SECONDS
        )
        answers = JobRegistry(registry, remaining)
        state = _Repair(
            source.workspace,
            job,
            image,
            executor=bounded_executor(step_executor, remaining),
            timeout=timeout,
            remaining=remaining,
            clock=clock,
            validation=supplied_validation,
            on_attempt=on_attempt,
            slept=slept,
            registry=answers,
            untested="not run" if plan.test else "not declared",
        )
        first = state.run("baseline")
        baseline = first.attempt
        if baseline.state == JobState.SUCCESS:
            return report(
                "compatible",
                f"Baseline passed. {first.test_note}",
                validation=ValidationResult(
                    passed=True,
                    tests=(TestResult(name="baseline supplied oracle", passed=True),),
                )
                if supplied_validation
                else None,
            )
        if baseline.state == JobState.UNAVAILABLE:
            return unavailable(first.cause or "other", baseline.logs)
        if analyse_only:
            return report("not_repaired", "Baseline failed in analyse-only mode")
        failure = baseline.classification
        if baseline.step != "install" or failure is None:
            return report("not_repaired", baseline.logs)
        if failure.rule_id not in REPAIRABLE or failure.package is None:
            return report(
                "not_repaired",
                "npm repairs need a version that does not exist or does not fit the "
                f"platform, and npm must name the package. {failure.reason or ''}",
            )
        if MANIFEST not in allowed_edits or (
            state.lockfile is not None and LOCKFILE not in allowed_edits
        ):
            return report(
                "not_repaired",
                "The files that must change are not in the allowed edits",
            )
        try:
            request = find_request(state.manifest, failure.package)
            package = answers.package(request.package)
        except NotRepairable as error:
            return report("not_repaired", str(error))
        except RegistryUnavailable as error:
            late = error.late and remaining() <= 0
            return unavailable("time" if late else "network", str(error))
        except RegistryUnclear as error:
            return unavailable("other", str(error))
        if package is None:
            return report("not_repaired", "The registry has no such package")
        base = (
            locked_version(state.lockfile, request.package) if state.lockfile else None
        ) or request.version
        if read_version(base) is None:
            return report("not_repaired", "The locked version cannot be read")
        context = NpmContext(package, request, base)
        search = NpmSearch(
            context,
            VersionFilter(
                package,
                request,
                base,
                npm_target(target, profile),
                answers,
                locked=state.lockfile is not None,
            ),
            attempt=lambda label, version, second: state.attempt(
                context, label, version, second
            ),
            time_left=lambda: remaining() >= timeout,
            has_oracle=supplied_validation is not None,
            limits=replace(limits, wall_seconds=wall_seconds),
            strategy=strategy,
        )
        found = search.run()
        found.seconds = round(max(0.0, clock() - started), 6)
        reason = f"{found.status.value}: {found.reason}"
        chosen = state.candidates.get(found.chosen) if found.chosen else None
        if found.status in (Termination.VERIFIED, Termination.LIMITED_VALIDATION):
            assert chosen is not None
            diff = _publish(
                source.workspace, output, state.adapter, job, chosen, remaining
            )
            if diff is None:
                return unavailable("time", "Budget exhausted before publishing", chosen)
            validation = ValidationResult(
                passed=True,
                tests=tuple(
                    TestResult(name=f"{name} clean run ({mode})", passed=True)
                    for name in ("first", "second")
                ),
            )
            return report("repaired", reason, chosen, validation, diff)
        if found.status is Termination.INFRASTRUCTURE_UNAVAILABLE:
            lost = state.last.cause if state.last and not found.registry_lost else None
            if found.registry_late and remaining() <= 0:
                lost = "time"
            return unavailable(lost or "network", reason, chosen)
        if found.status is Termination.TIMEOUT and slept():
            return unavailable("sleep", reason)
        if found.runs and all(
            run.status is RunStatus.INTERRUPTED for run in found.runs
        ):
            # No try said anything about its version.
            lost = state.last.cause if state.last else None
            return unavailable(lost or "other", reason)
        if found.status is Termination.REJECTED_BY_ORACLE:
            return report(
                "not_repaired",
                reason,
                chosen,
                ValidationResult(
                    passed=False,
                    tests=(TestResult(name="supplied oracle", passed=False),),
                ),
            )
        return report("not_repaired", reason)
