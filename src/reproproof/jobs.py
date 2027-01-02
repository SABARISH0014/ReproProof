"""Synchronous one-job service for local Python clients."""

import hashlib
import json
import signal
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, current_thread, main_thread
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from reproproof.acquisition import (
    AcquiredProject,
    AcquisitionError,
    acquire_local,
    exclusion_category,
)
from reproproof.adapters.node import LOCKFILE, MANIFEST, NodeAdapter
from reproproof.adapters.python import READ_LIMIT, ManifestParseError, PythonAdapter
from reproproof.ai_failover import AiJob, Breaker, Mode, providers_for
from reproproof.ai_http import Answer, Target, noting_post
from reproproof.ai_provider import MAX_REQUESTS, MAX_TOKENS, ApiKey, KeyRing
from reproproof.case_input import case_settings
from reproproof.classifier import sanitized_log
from reproproof.connection import Ipv4Fallbacks
from reproproof.contracts import (
    SHA256,
    EnvironmentProfile,
    ExecutionResult,
    JobBudget,
    JobSpec,
    JobState,
    RepairResult,
    TargetSpec,
    can_transition,
    is_project_path,
)
from reproproof.credential_patterns import contains_credentials
from reproproof.doctor import DoctorInputError, DoctorReport, check_doctor
from reproproof.environment import (
    PINNED_IMAGE,
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    _capture_process,
    is_cleanup,
    probe_target,
)
from reproproof.execution import InstallPolicy, remaining_seconds
from reproproof.fixed_versions import (
    FixedVersions,
    FixedVersionsError,
    load_fixed_versions,
)
from reproproof.job_output import (
    LIMITED_NOTE,
    AiReport,
    FallbackReport,
    FixedVersionsReport,
    HybridReport,
    Ipv4Fallback,
    JobOutcome,
    JobReport,
    JobReportDraft,
    NpmReport,
    NpmUnavailable,
    PackageError,
    SearchReport,
    ai_report,
    clean_text,
    publish_report,
    rename_new,
    tool_digest,
)
from reproproof.key_guard import (
    copy_safely,
    packed_note,
    refuse_api_keys,
    without_key,
)
from reproproof.npm_registry import NpmRegistryClient, RegistryClient
from reproproof.npm_repair import repair_npm_project
from reproproof.output_safety import credential_content
from reproproof.python_index import IndexClient, PyPIClient
from reproproof.repair import (
    MAX_STEP_SECONDS,
    MAX_TOTAL_SECONDS,
    WALL_SECONDS,
    Attempt,
    ProfileMismatch,
    RepairReport,
    SuppliedValidation,
    _input_digest,
    repair_project,
)
from reproproof.requirements_files import (
    INCLUDE_DEPTH,
    included_path,
    requirements_includes,
    unsafe_include,
)
from reproproof.search_loop import DEFAULT_LIMITS
from reproproof.source_tree import SourceMismatch, is_link, read_regular_file
from reproproof.system_sleep import SLEPT_SECONDS, asleep_seconds
from reproproof.targets import resolve_node_target, resolve_python_target

# The strategies that need the loaded keys and the consent of the user.
AI_STRATEGIES = ("ai", "hybrid")
CASE_ROOT = Path(__file__).resolve().parents[2] / "benchmarks/cases"
PYTHON_MANIFESTS = ("requirements.txt", "pyproject.toml")
NPM_RULE_ONLY = (
    "npm projects can only be repaired with --strategy rule. The strategies ai and "
    "hybrid do not support npm yet"
)
# Only hashes. The limits and the index data themselves are outside the repository.
FIXED_HASHES = CASE_ROOT.parent / "fixed-versions.json"
PROFILE_AGE = timedelta(hours=24)
# Starts the AI requests of one job: loaded keys, seconds left, clock and waiting.
AiStarter = Callable[
    [KeyRing, float, Callable[[], float], Callable[[float], None]], AiJob
]


class JobInputError(ValueError):
    """The caller supplied invalid job input."""


def is_npm(project: Path, ecosystem: str | None) -> bool:
    """A project with both manifests stays a Python project, unless the user says so."""
    if ecosystem is not None:
        return ecosystem == "node"
    names = {item.name for item in project.iterdir() if item.is_file()}
    return MANIFEST in names and not names.intersection(PYTHON_MANIFESTS)


class JobCancelled(KeyboardInterrupt):
    """A cooperative cancellation checkpoint was reached."""


def _check_manifest(
    project: Path, adapter: PythonAdapter, checkpoint: Callable[[], None]
) -> None:
    manifest = adapter.detect(project)
    if manifest is None:
        raise ManifestParseError("No Python manifest found")
    seen: set[Path] = set()

    def scan(path: Path, depth: int) -> None:
        if path in seen:
            return
        relative = clean_text(path.relative_to(project).as_posix())
        if depth > INCLUDE_DEPTH:
            raise PackageError(
                f"Requirements include depth exceeds {INCLUDE_DEPTH}: {relative}"
            )
        seen.add(path)
        checkpoint()
        try:
            content = read_regular_file(path, READ_LIMIT)
        except (FileNotFoundError, NotADirectoryError):
            if depth == 0:
                raise ManifestParseError(f"Could not read {relative}") from None
            return
        except (OSError, SourceMismatch) as error:
            if depth == 0:
                raise ManifestParseError(f"Could not read {relative}") from error
            raise PackageError(
                f"Could not scan requirements include: {relative}"
            ) from error
        if credential_content(content):
            raise PackageError(f"Credential-shaped source file: {relative}")
        if depth == 0 and manifest.path != "requirements.txt":
            return
        for value in requirements_includes(content):
            if unsafe_include(value):
                raise PackageError(f"Unsafe requirements include in {relative}")
            included = included_path(project, path, value)
            if included is None:
                raise PackageError(
                    f"Requirements include leaves the project: {relative}"
                )
            scan(included, depth + 1)

    scan(project / manifest.path, 0)


def _check_npm_files(project: Path) -> None:
    for name in (MANIFEST, LOCKFILE):
        path = project / name
        if path.is_file() and credential_content(read_regular_file(path, READ_LIMIT)):
            raise PackageError(f"Credential-shaped source file: {name}")


class SavedProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    profile_version: Literal["1"] = "1"
    generated_utc: datetime
    image: str
    profile: EnvironmentProfile
    profile_sha256: SHA256


def _profile_digest(
    image: str, generated: datetime, profile: EnvironmentProfile
) -> str:
    content = json.dumps(
        [image, generated.isoformat(), profile.model_dump(mode="json")],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(content.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class JobRequest:
    output: Path
    project: Path | None = None
    target: str | None = None
    image: str | None = None
    profile: Path | None = None
    case: Path | None = None
    allowed_edits: tuple[str, ...] = ()
    mode: Literal["analyse", "repair"] = "repair"
    strategy: str = "rule"
    install_policy: InstallPolicy = "wheel-only"
    step_timeout: int | None = None
    total_timeout: int = WALL_SECONDS
    # Folder with upper limits for pip and saved index data, only for `case`.
    fixed_versions: Path | None = None
    # Empty: found out from the files of the project, or given by the case.
    ecosystem: Literal["python", "node"] | None = None


@dataclass
class _Job:
    id: str
    request: JobRequest
    project: Path
    target: TargetSpec
    image: str
    allowed: tuple[str, ...]
    oracle: SuppliedValidation | None = None
    profile: EnvironmentProfile | None = None
    fixed: FixedVersions | None = None
    fallbacks: Ipv4Fallbacks = field(default_factory=Ipv4Fallbacks)
    state: JobState = JobState.QUEUED
    cancelled: Event = field(default_factory=Event)
    report: JobReport | None = None
    active: bool = False

    @property
    def npm(self) -> bool:
        return self.target.runtime.startswith("node ")


def _output_path(path: Path, source: Path | None = None) -> Path:
    output = path.absolute()
    if output.exists() or output.is_symlink() or output.is_junction():
        raise JobInputError("Output already exists")
    if source is not None and output.resolve().is_relative_to(source.resolve()):
        raise JobInputError("Output must be outside the original project")
    if not output.parent.is_dir():
        raise JobInputError("The output parent must already exist")
    if any(is_link(parent.lstat()) for parent in reversed(output.parents)):
        raise JobInputError(
            "Output parents must be regular directories without links or junctions"
        )
    return output


class JobService:
    def __init__(
        self,
        *,
        executor: CommandExecutor | None = None,
        index: IndexClient | None = None,
        registry: RegistryClient | None = None,
        clock: Callable[[], float] = monotonic,
        own_keys: KeyRing | None = None,
        start_ai: AiStarter | None = None,
        more_cases: Path | None = None,
    ) -> None:
        self._executor = executor
        # A second folder of cases. Only the comparison script gives one, after it has
        # compared the files with their hashes. No command can set it.
        self._more_cases = more_cases
        # Loaded AI keys. A project that holds one of them is refused.
        self._own_keys = own_keys
        self._start_ai = start_ai or self._online_ai
        # Shared by all jobs, so that a payment demand stops every later one.
        self._breaker = Breaker()
        self._index = index
        self._registry = registry
        self._clock = clock
        self._lock = Lock()
        self._job: _Job | None = None

    def use_keys(self, own_keys: KeyRing) -> None:
        """Take the loaded AI keys. They are also searched for in every project."""
        with self._lock:
            if self._job is not None and self._job.active:
                raise JobInputError("A job is already running")
            self._own_keys = own_keys

    def _online_ai(
        self,
        keys: KeyRing,
        seconds: float,
        now: Callable[[], float],
        wait: Callable[[float], None],
    ) -> AiJob:
        return AiJob(
            providers_for(keys, sender=self.send),
            self._breaker,
            mode=Mode.SWITCHING,
            seconds=seconds,
            now=now,
            sleep=wait,
        )

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        """Send one AI request of the running job. Its report says if IPv6 failed."""
        assert self._job is not None
        return noting_post(self._job.fallbacks.note, target, key, body, timeout)

    def _command(self, event: Event, *, tail: bool) -> CommandExecutor:
        def run(
            argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            cleanup = is_cleanup(argv)
            if event.is_set() and not cleanup:
                raise JobCancelled
            if self._executor is None:
                answer = _capture_process(
                    argv,
                    timeout=timeout,
                    output_limit=output_limit,
                    tail=tail,
                    cancelled=None if cleanup else event,
                )
            else:
                answer = self._executor(
                    argv, timeout=timeout, output_limit=output_limit
                )
            if event.is_set() and not cleanup:
                raise JobCancelled
            return answer

        return run

    def doctor(self, targets: list[str], image: str | None = None) -> DoctorReport:
        try:
            return check_doctor(self._command(Event(), tail=False), targets, image)
        except DoctorInputError as error:
            raise JobInputError(str(error)) from error

    def detect(
        self, target: str, output: Path, image: str | None = None
    ) -> SavedProfile:
        output = _output_path(output)
        try:
            spec, image = resolve_python_target(target, image)
        except ValueError as error:
            raise JobInputError(str(error)) from error
        profile = probe_target(self._command(Event(), tail=False), image, spec)
        self._confirmed(profile)
        generated = datetime.now(UTC)
        saved = SavedProfile(
            generated_utc=generated,
            image=image,
            profile=profile,
            profile_sha256=_profile_digest(image, generated, profile),
        )
        text = saved.model_dump_json(indent=2)
        if clean_text(text) != text:
            raise JobInputError("The detected profile contains unsafe text")
        with output.open("x", encoding="utf-8") as stream:
            stream.write(text + "\n")
        return saved

    @staticmethod
    def _confirmed(profile: EnvironmentProfile) -> None:
        if (
            profile.execution == "unknown"
            or not profile.requested.accepts(profile.observed)
            or any(
                item.verdict != "supports" or not item.target.accepts(profile.observed)
                for item in profile.provenance
            )
        ):
            raise ProbeUnavailable(
                "Environment did not confirm the requested target", profile, None
            )

    def _case_root(self, case: Path) -> Path:
        """Return the folder that this case must be in. `case_settings` checks it."""
        more = self._more_cases
        if more is not None and case.absolute().parent.parent == more.resolve():
            return more
        return CASE_ROOT

    def _resolve(self, request: JobRequest) -> _Job:
        if request.mode not in ("analyse", "repair"):
            raise JobInputError("Unknown job mode")
        if request.strategy not in ("rule", *AI_STRATEGIES):
            raise JobInputError("Only the strategies rule, ai and hybrid exist")
        if request.ecosystem not in (None, "python", "node"):
            raise JobInputError("Only the ecosystems python and node exist")
        if request.strategy in AI_STRATEGIES and self.npm_request(request):
            raise JobInputError(NPM_RULE_ONLY)
        if request.strategy in AI_STRATEGIES:
            if request.mode != "repair":
                raise JobInputError(
                    f"The {request.strategy} strategy is only for repairs"
                )
            if self._own_keys is None:
                raise JobInputError(f"The {request.strategy} strategy needs --key-file")
        if request.install_policy not in ("wheel-only", "allow-source"):
            raise JobInputError("Invalid install policy")
        if (
            type(request.total_timeout) is not int
            or not 1 <= request.total_timeout <= MAX_TOTAL_SECONDS
            or (
                request.step_timeout is not None
                and (
                    type(request.step_timeout) is not int
                    or not 1 <= request.step_timeout <= MAX_STEP_SECONDS
                )
            )
        ):
            raise JobInputError("Timeouts must be between 1 and 86400 seconds")
        if (
            request.step_timeout is not None
            and request.step_timeout > request.total_timeout
        ):
            raise JobInputError("--step-timeout cannot exceed --total-timeout")
        oracle = None
        profile = None
        fixed = None
        image: str | None
        if request.fixed_versions is not None and request.case is None:
            raise JobInputError("--fixed-versions is only for --case")
        if request.case is not None:
            if (
                request.project is not None
                or request.target
                or request.image
                or request.profile
                or request.allowed_edits
            ):
                raise JobInputError(
                    "--case supplies the project, target, image and allowed edits"
                )
            project, target, image, allowed, oracle = case_settings(
                request.case, self._case_root(request.case)
            )
            npm = target.runtime.startswith("node ")
            if npm:
                self._npm_only(request)
            if request.ecosystem not in (None, "node" if npm else "python"):
                raise JobInputError("The case belongs to another ecosystem")
            if request.fixed_versions is not None:
                try:
                    fixed = load_fixed_versions(
                        request.fixed_versions, request.case.parent.name, FIXED_HASHES
                    )
                except FixedVersionsError as error:
                    raise JobInputError(str(error)) from error
        else:
            if request.project is None:
                raise JobInputError("Provide a local project directory or --case")
            project = request.project
            npm = project.is_dir() and is_npm(project, request.ecosystem)
            if npm:
                self._npm_only(request)
            editable = (
                tuple(
                    name
                    for name in (MANIFEST, LOCKFILE)
                    if name == MANIFEST or (project / name).is_file()
                )
                if npm
                else ("requirements.txt",)
            )
            allowed = request.allowed_edits or (
                editable if request.mode == "repair" else ()
            )
            target_label = request.target
            image = request.image
            if request.profile is not None:
                if (
                    request.profile.name.casefold() == ".env"
                    or request.profile.name.casefold().startswith(".env.")
                ):
                    raise JobInputError("Provide an environment profile JSON file")
                try:
                    saved = SavedProfile.model_validate_json(
                        read_regular_file(request.profile, 1024 * 1024)
                    )
                    age = datetime.now(UTC) - saved.generated_utc
                    if not timedelta(0) <= age <= PROFILE_AGE:
                        raise JobInputError("Saved environment profile is stale")
                    if saved.profile_sha256 != _profile_digest(
                        saved.image, saved.generated_utc, saved.profile
                    ):
                        raise JobInputError(
                            "Saved environment profile checksum does not match"
                        )
                    profile = saved.profile
                    self._confirmed(profile)
                    expected_label = f"{profile.requested.os}/{profile.requested.cpu}"
                    if target_label not in (None, expected_label) or image not in (
                        None,
                        saved.image,
                    ):
                        raise JobInputError(
                            "Saved profile does not match the requested target or image"
                        )
                    target_label, image = expected_label, saved.image
                    for evidence in profile.provenance:
                        reference = json.loads(evidence.reference)
                        host = reference.get("host", {})
                        if (
                            evidence.source != "docker"
                            or evidence.sha256 is None
                            or reference.get("image") != image
                            or host.get("cpu") in (None, "unknown")
                            or host.get("os") in (None, "unknown")
                            or profile.execution
                            != (
                                "native"
                                if host["cpu"] == profile.observed.cpu
                                else "emulated"
                            )
                        ):
                            raise JobInputError(
                                "Saved profile contains inconsistent image evidence"
                            )
                except JobInputError:
                    raise
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    ProbeUnavailable,
                ) as error:
                    raise JobInputError(
                        "Malformed or inconsistent saved environment profile"
                    ) from error
            if target_label is None:
                raise JobInputError("Provide --target or --profile")
            resolve = resolve_node_target if npm else resolve_python_target
            target, image = resolve(target_label, image)
            if profile is not None and target != profile.requested:
                raise JobInputError("Saved profile does not match the requested target")
        if (
            image is None
            or not PINNED_IMAGE.fullmatch(image)
            or contains_credentials(image)
        ):
            raise JobInputError("The selected image must be digest-pinned")
        if (
            len(allowed) > 256
            or len(set(allowed)) != len(allowed)
            or any(
                not is_project_path(path) or contains_credentials(path)
                for path in allowed
            )
        ):
            raise JobInputError("Allowed edits must be distinct, safe project paths")
        output = _output_path(request.output, project)
        if not project.is_dir():
            raise JobInputError("Project must be a local directory")
        if not any(
            item.name in ((MANIFEST,) if npm else PYTHON_MANIFESTS) and item.is_file()
            for item in project.iterdir()
        ):
            raise JobInputError(
                "No package.json found" if npm else "No supported Python manifest found"
            )
        return _Job(
            uuid4().hex,
            replace(request, output=output),
            project,
            target,
            image,
            allowed,
            oracle if request.mode == "repair" else None,
            profile,
            fixed,
        )

    def npm_request(self, request: JobRequest) -> bool:
        """Whether this is an npm job. Anything unclear is refused later as before."""
        try:
            if request.case is not None:
                target = case_settings(request.case, self._case_root(request.case))[1]
                return target.runtime.startswith("node ")
            return request.project is not None and is_npm(
                request.project, request.ecosystem
            )
        except (OSError, ValueError):
            return False

    @staticmethod
    def _npm_only(request: JobRequest) -> None:
        if request.install_policy != "wheel-only":
            raise JobInputError(
                "--install-policy allow-source is not for npm. Install scripts never run"
            )
        for name, value in (
            ("--fixed-versions", request.fixed_versions),
            ("--profile", request.profile),
        ):
            if value is not None:
                raise JobInputError(f"{name} is not supported for npm projects")

    def submit(self, request: JobRequest) -> str:
        with self._lock:
            if self._job is not None and (
                self._job.active
                or self._job.state in (JobState.QUEUED, JobState.RUNNING)
            ):
                raise JobInputError("A job is already queued or running")
            try:
                self._job = self._resolve(request)
            except JobInputError:
                raise
            except (OSError, ValueError) as error:
                raise JobInputError(
                    sanitized_log(str(error).encode()) or "Invalid job input"
                ) from error
            return self._job.id

    def _selected(self, job_id: str) -> _Job:
        job = self._job
        if job is None or job.id != job_id:
            raise JobInputError("Unknown job")
        return job

    def image(self, job_id: str) -> str:
        with self._lock:
            return self._selected(job_id).image

    def status(self, job_id: str) -> JobState:
        with self._lock:
            return self._selected(job_id).state

    def result(self, job_id: str) -> JobReport | None:
        with self._lock:
            return self._selected(job_id).report

    @staticmethod
    def _transition(job: _Job, state: JobState) -> None:
        if job.state != state:
            if not can_transition(job.state, state):
                raise RuntimeError("Illegal job transition")
            job.state = state

    def cancel(self, job_id: str) -> JobState:
        with self._lock:
            job = self._selected(job_id)
            if job.state in (JobState.QUEUED, JobState.RUNNING):
                job.cancelled.set()
                if job.state == JobState.QUEUED:
                    self._transition(job, JobState.CANCELLED)
            return job.state

    def _commit(self, job: _Job, staged: Path, output: Path, report: JobReport) -> None:
        with self._lock:
            if job.cancelled.is_set() and report.state != JobState.CANCELLED:
                raise JobCancelled
            _output_path(output, job.project)
            rename_new(staged, output)
            self._transition(job, report.state)
            job.report = report

    def run(self, job_id: str) -> JobReport:
        with self._lock:
            job = self._selected(job_id)
            if job.report is not None:
                return job.report
            if job.active or job.state not in (JobState.QUEUED, JobState.CANCELLED):
                raise JobInputError("This job cannot be started")
            job.active = True
            if job.state == JobState.QUEUED:
                self._transition(job, JobState.RUNNING)
        previous = (
            signal.signal(signal.SIGINT, lambda *_: job.cancelled.set())
            if current_thread() is main_thread()
            else None
        )
        try:
            return self._run(job)
        except BaseException:
            with self._lock:
                if job.state == JobState.RUNNING:
                    self._transition(
                        job,
                        JobState.CANCELLED
                        if job.cancelled.is_set()
                        else JobState.FAILURE,
                    )
            raise
        finally:
            if previous is not None:
                signal.signal(signal.SIGINT, previous)
            with self._lock:
                job.active = False

    def _npm_engine(
        self,
        job: _Job,
        acquired: AcquiredProject,
        destination: Path,
        started: float,
        attempts: list[Attempt],
    ) -> RepairReport:
        request = job.request
        return repair_npm_project(
            acquired.workspace,
            job.target,
            job.image,
            job.allowed,
            destination,
            executor=self._command(job.cancelled, tail=False),
            step_executor=self._command(job.cancelled, tail=True),
            registry=self._registry
            if self._registry is not None
            else NpmRegistryClient(job.fallbacks.note),
            clock=self._clock,
            wall_seconds=request.total_timeout,
            started_at=started,
            step_timeout=request.step_timeout,
            supplied_validation=job.oracle,
            analyse_only=request.mode == "analyse",
            job_id=job.id,
            own_keys=self._own_keys,
            searched=(acquired.source_tree_sha256, self._own_keys),
            on_attempt=attempts.append,
        )

    def _run(self, job: _Job) -> JobReport:
        started, slept_before = self._clock(), asleep_seconds()
        spec = None
        engine = None
        exclusions: dict[str, int] = {}
        packed: tuple[str, ...] = ()
        attempts: list[Attempt] = []
        ai_jobs: list[AiJob] = []
        check_mode: Literal[
            "install-only", "declared-tests", "supplied-oracle", "not-run"
        ] = "not-run"
        request = job.request
        uses_ai = request.strategy in AI_STRATEGIES

        def checkpoint() -> None:
            if job.cancelled.is_set():
                raise JobCancelled

        def now() -> float:
            # The AI asks for the time directly before it sends or waits.
            checkpoint()
            return self._clock()

        def wait(seconds: float) -> None:
            job.cancelled.wait(seconds)
            checkpoint()

        def start_ai(seconds: float) -> AiJob:
            assert self._own_keys is not None
            ai_jobs.append(self._start_ai(self._own_keys, seconds, now, wait))
            return ai_jobs[-1]

        def used_ai() -> AiReport | None:
            if engine is not None and engine.ai is not None:
                return ai_report(engine.ai, engine.ai_chosen)
            # The job was cancelled or failed, but its requests still count.
            return ai_report({"ai": ai_jobs[-1].record()}) if ai_jobs else None

        def npm_report(outcome: JobOutcome) -> NpmReport | None:
            if not job.npm:
                return None
            value = (
                NpmReport.model_validate(engine.npm)
                if engine is not None and engine.npm is not None
                else NpmReport(
                    test="not run" if check_mode == "declared-tests" else "not declared"
                )
            )
            reason = value.unavailable if outcome == "unavailable" else None
            if outcome == "unavailable" and reason is None:
                # The result could not be published, or the project was refused.
                left = remaining_seconds(request.total_timeout, started, self._clock())
                slept = asleep_seconds() - slept_before >= SLEPT_SECONDS
                reason = (
                    NpmUnavailable(kind="result", cause="other")
                    if left > 0
                    else NpmUnavailable(kind="outage", cause="sleep")
                    if slept
                    else NpmUnavailable(kind="result", cause="time")
                )
            return value.model_copy(update={"unavailable": reason})

        def report(
            outcome: JobOutcome,
            state: JobState,
            reason: str,
            result: RepairResult | None = None,
        ) -> JobReportDraft:
            reason = without_key(reason, self._own_keys)
            if result is None and spec is not None:
                result = RepairResult(
                    job=spec,
                    execution=ExecutionResult(
                        job_id=spec.job_id,
                        state=state,
                        source_tree_sha256=spec.source_tree_sha256,
                        input_sha256=spec.input_sha256,
                        execution="unknown",
                        requested_execution="any",
                        logs=reason,
                    ),
                )
            note = packed_note(packed)
            return JobReportDraft(
                job_id=job.id,
                state=state,
                outcome=outcome,
                reason=f"{reason.removesuffix('.')}. {note}" if note else reason,
                result=result,
                attempts=tuple(attempts),
                install_policy=request.install_policy,
                elapsed_seconds=round(max(0, self._clock() - started), 6),
                tool_sha256=tool_digest(),
                image=job.image,
                image_digest=job.image.partition("@")[2],
                input_sha256=spec.input_sha256 if spec else None,
                source_tree_sha256=spec.source_tree_sha256 if spec else None,
                validation=check_mode,
                test_oracle_existed=None
                if check_mode == "not-run"
                else check_mode != "install-only",
                exclusions=exclusions,
                repair_method=engine.method if engine else None,
                repair_validation=engine.repair_validation
                if engine and outcome == "repaired"
                else None,
                search=SearchReport.model_validate(engine.search.record())
                if engine and engine.search
                else SearchReport.model_validate(engine.npm_search)
                if engine and engine.npm_search
                else None,
                fallback=FallbackReport.model_validate(engine.fallback.record())
                if engine and engine.fallback
                else None,
                strategy=None
                if request.mode == "analyse"
                else "hybrid"
                if request.strategy == "hybrid"
                else "ai"
                if uses_ai
                else "rule",
                ai=used_ai(),
                hybrid=HybridReport.model_validate(engine.hybrid)
                if engine and engine.hybrid is not None
                else None,
                fixed_versions=FixedVersionsReport.model_validate(job.fixed.record())
                if job.fixed is not None
                else None,
                ipv4_fallbacks=tuple(
                    Ipv4Fallback.model_validate(item) for item in job.fallbacks.record()
                ),
                npm=npm_report(outcome),
            )

        def publish(value: JobReportDraft, repaired: Path | None = None) -> JobReport:
            def package_checkpoint() -> None:
                checkpoint()
                if (
                    remaining_seconds(request.total_timeout, started, self._clock())
                    <= 0
                ):
                    raise PackageError(
                        "Job deadline expired before package publication"
                    )

            return publish_report(
                request.output,
                value,
                repaired=repaired,
                checkpoint=package_checkpoint if repaired is not None else None,
                own_keys=self._own_keys,
                commit=lambda staged, output, written: self._commit(
                    job, staged, output, written
                ),
            )

        try:
            checkpoint()
            with TemporaryDirectory(prefix="reproproof-job-") as temporary:
                acquired = copy_safely(
                    lambda: acquire_local(
                        job.project, workspace_parent=Path(temporary)
                    ),
                    self._own_keys,
                )
                try:
                    for path in acquired.skipped:
                        category = exclusion_category(path.rsplit("/", 1)[-1])
                        if category is not None:
                            exclusions[category] = exclusions.get(category, 0) + 1
                    spec = JobSpec(
                        job_id=job.id,
                        ecosystem="node" if job.npm else "python",
                        target=job.target,
                        source_tree_sha256=acquired.source_tree_sha256,
                        input_sha256=_input_digest(acquired.workspace),
                        allowed_edits=job.allowed,
                        budget=JobBudget(
                            timeout_seconds=request.total_timeout,
                            memory_mb=2048,
                            max_provider_calls=MAX_REQUESTS if uses_ai else 0,
                            max_tokens=MAX_TOKENS if uses_ai else 0,
                        ),
                        requested_execution="any",
                    )
                    checkpoint()
                    packed = refuse_api_keys(
                        acquired.workspace, self._own_keys, checkpoint
                    )
                    if job.npm:
                        _check_npm_files(acquired.workspace)
                        plan = NodeAdapter().commands(acquired.workspace, job.target)
                    else:
                        adapter = PythonAdapter()
                        _check_manifest(acquired.workspace, adapter, checkpoint)
                        plan = adapter.commands(acquired.workspace, job.target)
                    check_mode = (
                        "supplied-oracle"
                        if job.oracle
                        else "declared-tests"
                        if plan.test
                        else "install-only"
                    )
                    destination = Path(temporary) / "repair"
                    engine = (
                        self._npm_engine(job, acquired, destination, started, attempts)
                        if job.npm
                        else repair_project(
                            acquired.workspace,
                            job.target,
                            job.image,
                            job.allowed,
                            destination,
                            executor=self._command(job.cancelled, tail=False),
                            step_executor=self._command(job.cancelled, tail=True),
                            index=self._index
                            if self._index is not None
                            else PyPIClient(job.fallbacks.note),
                            clock=self._clock,
                            wall_seconds=request.total_timeout,
                            started_at=started,
                            step_timeout=request.step_timeout,
                            install_policy=request.install_policy,
                            supplied_validation=job.oracle,
                            analyse_only=request.mode == "analyse",
                            job_id=job.id,
                            expected_profile=job.profile,
                            own_keys=self._own_keys,
                            searched=(acquired.source_tree_sha256, self._own_keys),
                            on_attempt=attempts.append,
                            search=DEFAULT_LIMITS,
                            ai=start_ai if uses_ai else None,
                            hybrid=request.strategy == "hybrid",
                            fixed=job.fixed,
                        )
                    )
                    # The same, unless an own key was found in some output.
                    attempts[:] = engine.attempts
                    spec = engine.result.job
                finally:
                    acquired.cleanup()
                checkpoint()
                reason = engine.reason
                if engine.outcome == "unavailable" and not job.npm:
                    reason = f"Execution environment unavailable. {reason}"
                elif check_mode == "install-only" and engine.outcome == "compatible":
                    reason += ". No test oracle detected; install-only validation."
                elif engine.repair_validation == "limited":
                    reason = f"{LIMITED_NOTE} {reason}"
                return publish(
                    report(
                        "baseline_failed"
                        if request.mode == "analyse"
                        and engine.outcome == "not_repaired"
                        else engine.outcome,
                        engine.result.execution.state,
                        reason,
                        engine.result,
                    ),
                    destination / "project" if engine.outcome == "repaired" else None,
                )
        except KeyboardInterrupt:
            job.cancelled.set()
            return publish(report("cancelled", JobState.CANCELLED, "Job cancelled"))
        except (AcquisitionError, ManifestParseError, ProfileMismatch) as error:
            message = without_key(str(error), self._own_keys)
            raise JobInputError(
                sanitized_log(clean_text(message).encode()) or "Invalid project input"
            ) from (error if message == str(error) else None)
        except PackageError as error:
            if job.cancelled.is_set():
                return publish(report("cancelled", JobState.CANCELLED, "Job cancelled"))
            return publish(
                report("unavailable", JobState.UNAVAILABLE, clean_text(str(error)))
            )
        except Exception as error:
            if isinstance(error, ValidationError) and spec is None:
                raise JobInputError(
                    sanitized_log(clean_text(str(error)).encode())
                    or "Invalid project input"
                ) from error
            if engine is not None and job.report is None:
                with suppress(Exception):
                    publish(
                        report(
                            "internal_error",
                            JobState.FAILURE,
                            "Internal error.",
                            engine.result.model_copy(update={"verified": False}),
                        )
                    )
            raise
