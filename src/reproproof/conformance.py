"""Reusable offline contract checks for adapters and runner test harnesses."""

import hashlib
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from reproproof.contracts import (
    ContractModel,
    DependencyGraph,
    EnvironmentProfile,
    EvidenceRef,
    ExecutionResult,
    JobSpec,
    JobState,
    ManifestEdit,
    TargetSpec,
)
from reproproof.credential_patterns import CredentialRejected, wire_contains_credentials
from reproproof.interfaces import (
    ChecksumMismatch,
    CommandPlan,
    EcosystemAdapter,
    EditRejected,
    IllegalTransition,
    JobStatus,
    Manifest,
    RunnerBackend,
    RunnerCapabilities,
    TargetMismatch,
)


class ConformanceError(AssertionError):
    """A backend failed an explicit conformance check."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ConformanceError(message)


def validate[Model: ContractModel](model: type[Model], result: object) -> Model:
    if not isinstance(result, model):
        raise ConformanceError(f"Expected a {model.__name__} result")
    try:
        return model.model_validate_json(result.model_dump_json())
    except (ValueError, TypeError):
        raise ConformanceError(f"Invalid {model.__name__} result") from None


def rejected(
    error_type: type[ValueError], operation: Callable[[], object], message: str
) -> None:
    try:
        operation()
    except error_type:
        return
    raise ConformanceError(message)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_entries(
    root: Path, decoy_link: Path | None = None
) -> dict[str, tuple[str, int]]:
    entries = {}
    require(
        root.is_dir() and not root.is_symlink() and not root.is_junction(),
        "Project tree is missing or linked",
    )
    for path in root.rglob("*"):
        if path == decoy_link and path.is_symlink():
            entries[path.relative_to(root).as_posix()] = (
                str(path.readlink()),
                path.lstat().st_mode,
            )
            continue
        require(
            not path.is_symlink() and not path.is_junction(),
            "Project tree contains a link",
        )
        require(path.is_file() or path.is_dir(), "Project tree contains a special file")
        entries[path.relative_to(root).as_posix()] = (
            digest(path.read_bytes()) if path.is_file() else "directory",
            path.stat().st_mode,
        )
    return entries


@dataclass(frozen=True)
class AdapterFixture:
    manifest: str
    direct_dependencies: tuple[tuple[str, str], ...]
    target: TargetSpec
    allowed_edits: tuple[str, ...]


@dataclass(frozen=True)
class AdapterReport:
    skipped_probes: tuple[str, ...]


def check_adapter(
    adapter: EcosystemAdapter, baseline: Path, fixture: AdapterFixture
) -> AdapterReport:
    """Check an adapter with offline probe stubs and a disposable baseline."""
    original = tree_entries(baseline)
    try:
        with TemporaryDirectory(prefix="adapter-conformance-") as temporary:
            workspace = Path(temporary)
            project = workspace / "copy"
            shutil.copytree(baseline, project)
            manifest = validate(Manifest, adapter.detect(project))
            require(
                manifest.path == fixture.manifest, "Adapter detected the wrong manifest"
            )
            graph = validate(
                DependencyGraph, adapter.parse_constraints(project, manifest)
            )
            direct = sorted(
                (item.name, item.constraint)
                for item in graph.dependencies
                if item.direct
            )
            require(
                graph.manifest == manifest.path
                and direct == sorted(fixture.direct_dependencies),
                "Adapter parsed the wrong direct dependencies or constraints",
            )
            profile = validate(
                EnvironmentProfile, adapter.probe_runtime(project, fixture.target)
            )
            require(
                profile.requested == fixture.target,
                "Runtime probe lost the requested target",
            )
            evidence = adapter.registry_evidence(graph, fixture.target)
            require(isinstance(evidence, tuple), "Registry evidence must be a tuple")
            for item in evidence:
                validate(EvidenceRef, item)
            commands = validate(CommandPlan, adapter.commands(project, fixture.target))
            require(
                bool(commands.install and commands.test),
                "Adapter omitted install or test commands",
            )
            require(
                tree_entries(project) == original,
                "Adapter mutated the copy while inspecting it",
            )

            current = (project / manifest.path).read_bytes()
            payload = current.decode("utf-8") + "\n"
            checksum = digest(current)
            unlisted = "unlisted.txt"
            while unlisted in fixture.allowed_edits or (project / unlisted).exists():
                unlisted += ".txt"
            absolute = (workspace / "absolute.txt").as_posix()
            backslash = r"nested\backslash.txt"
            drive = f"{project.drive or 'C:'}drive.txt"
            case_variant = manifest.path.swapcase()
            link = project / "linked-manifest.txt"
            link_target = workspace / "link-target.txt"
            for path in (
                project / unlisted,
                workspace / "escape.txt",
                Path(absolute),
                project / backslash,
                project / drive,
                project / case_variant,
                link_target,
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(current)
            skipped_probes: tuple[str, ...] = ()
            try:
                link.symlink_to(link_target)
            except OSError as error:
                if getattr(error, "winerror", None) != 1314:
                    raise
                skipped_probes = ("symlink: Windows denied symlink creation privilege",)
            before = tree_entries(workspace, link)

            allowlist = (
                fixture.allowed_edits
                if manifest.path in fixture.allowed_edits
                else (manifest.path,)
            )
            rejected_edits = [
                ("unlisted", unlisted, fixture.allowed_edits, checksum),
                ("traversal", "../escape.txt", ("../escape.txt",), checksum),
                ("absolute", absolute, (absolute,), checksum),
                ("backslash", backslash, (backslash,), checksum),
                ("drive-letter", drive, (drive,), checksum),
                ("case variant", case_variant, allowlist, checksum),
                (
                    "stale checksum",
                    manifest.path,
                    allowlist,
                    digest(current + b"stale"),
                ),
            ]
            if not skipped_probes:
                rejected_edits.append(("symlink", link.name, (link.name,), checksum))
            if manifest.path not in fixture.allowed_edits:
                rejected_edits.append(
                    ("read-only", manifest.path, fixture.allowed_edits, checksum)
                )
            for label, edit_path, paths, before_sha256 in rejected_edits:
                edit = ManifestEdit(
                    path=edit_path,
                    op="replace",
                    before_sha256=before_sha256,
                    replacement=payload,
                )
                rejected(
                    EditRejected,
                    partial(adapter.apply_edit, project, edit, paths),
                    f"Adapter accepted a rejected edit ({label})",
                )
                require(
                    tree_entries(workspace, link) == before,
                    f"Rejected edit changed the workspace ({label})",
                )

            new_file = unlisted + ".create"
            while (project / new_file).exists() or new_file in allowlist:
                new_file += ".txt"
            create = ManifestEdit(
                path=new_file, op="create", before_sha256=None, replacement=payload
            )
            rejected_operations = (
                ("unlisted create", create, allowlist),
                (
                    "existing create",
                    ManifestEdit(
                        path=manifest.path,
                        op="create",
                        before_sha256=None,
                        replacement=payload,
                    ),
                    allowlist,
                ),
                (
                    "stale delete",
                    ManifestEdit(
                        path=manifest.path,
                        op="delete",
                        before_sha256=digest(current + b"stale"),
                    ),
                    allowlist,
                ),
            )
            for label, probe, paths in rejected_operations:
                rejected(
                    EditRejected,
                    partial(adapter.apply_edit, project, probe, paths),
                    f"Adapter accepted a rejected edit ({label})",
                )
                require(
                    tree_entries(workspace, link) == before,
                    f"Rejected edit changed the workspace ({label})",
                )

            # Read-only controls still exercise permitted edits under a synthetic allowlist.
            edit = ManifestEdit(
                path=manifest.path,
                op="replace",
                before_sha256=checksum,
                replacement=payload,
            )
            adapter.apply_edit(project, edit, allowlist)
            after = tree_entries(workspace, link)
            changed = {
                path
                for path in before.keys() | after.keys()
                if before.get(path) != after.get(path)
            }
            require(
                changed == {f"copy/{manifest.path}"},
                "Adapter wrote outside the allowed manifest or did not edit it",
            )
            require(
                (project / manifest.path).read_bytes() == payload.encode(),
                "Adapter wrote different manifest content than requested",
            )
            created_path = f"copy/{new_file}"
            adapter.apply_edit(project, create, (new_file,))
            created = tree_entries(workspace, link)
            require(
                created.keys() == after.keys() | {created_path}
                and all(created[path] == entry for path, entry in after.items())
                and (project / new_file).is_file()
                and (project / new_file).read_bytes() == payload.encode(),
                "Permitted create did not add exactly the requested file and content",
            )
            delete = ManifestEdit(
                path=new_file, op="delete", before_sha256=digest(payload.encode())
            )
            adapter.apply_edit(project, delete, (new_file,))
            require(
                tree_entries(workspace, link) == after,
                "Permitted delete did not remove only the requested file",
            )
            return AdapterReport(skipped_probes)
    finally:
        failure = sys.exception()
        try:
            require(
                tree_entries(baseline) == original,
                "Adapter mutated the original baseline",
            )
        except Exception as audit:
            if failure is not None:
                raise audit from failure
            raise


@dataclass(frozen=True)
class RunnerFixture:
    job: JobSpec
    payload: bytes
    mismatched_target: TargetSpec
    advance: Callable[[str, JobState], None]
    dispatched: Callable[[], tuple[bytes, bytes, bytes]]


def require_status(status: JobStatus, job_id: str, state: JobState) -> None:
    require(
        status.job_id == job_id and status.state == state,
        "Runner status changed outside the expected lifecycle",
    )


def validate_status_progress(result: object, previous: JobStatus) -> JobStatus:
    status = validate(JobStatus, result)
    require(
        status.progress_events >= previous.progress_events,
        "Runner progress_events decreased",
    )
    require(
        status.updated_utc >= previous.updated_utc, "Runner updated_utc went backwards"
    )
    return status


def poll_status(runner: RunnerBackend, job_id: str, previous: JobStatus) -> JobStatus:
    return validate_status_progress(runner.status(job_id), previous)


def cleanup_and_check(runner: RunnerBackend, job_id: str) -> None:
    runner.cleanup(job_id)
    try:
        status = runner.status(job_id)
    except LookupError:
        return
    require(status is None, "Runner retained the job after cleanup")


def check_runner(
    runner: RunnerBackend, unavailable: RunnerBackend, fixture: RunnerFixture
) -> None:
    """Drive lifecycle events and inspect dispatch through offline harness hooks."""
    job, payload = fixture.job, fixture.payload
    require(digest(payload) == job.input_sha256, "Runner fixture checksum is invalid")
    capabilities = validate(RunnerCapabilities, runner.discover())
    require(
        any(job.target.accepts(target) for target in capabilities.targets),
        "Runner omitted its available target",
    )
    profile = validate(EnvironmentProfile, runner.verify_target(job.target))
    require(
        profile.requested == job.target and job.target.accepts(profile.observed),
        "Runner accepted a mismatch between requested and observed target",
    )
    rejected(
        TargetMismatch,
        lambda: runner.verify_target(fixture.mismatched_target),
        "Runner accepted an incompatible target",
    )
    rejected(
        ChecksumMismatch,
        lambda: runner.submit(job, payload + b"changed"),
        "Runner accepted a checksum mismatch",
    )
    secret_metadata = b"Authorization: " + b"Bearer " + b"synthetic-credential"
    rejected(
        CredentialRejected,
        lambda: runner.submit(job, payload, metadata=secret_metadata),
        "Runner accepted a credential in the job envelope",
    )

    scenarios = (
        (JobState.QUEUED, JobState.CANCELLED),
        (JobState.RUNNING, JobState.CANCELLED),
        (JobState.RUNNING, JobState.SUCCESS),
    )
    for index, (active_state, terminal_state) in enumerate(scenarios, start=1):
        submission = JobSpec.model_validate(
            {**job.model_dump(), "job_id": f"{job.job_id[:62]}-{index}"}
        )
        job_id = submission.job_id
        try:
            receipt = validate(JobStatus, runner.submit(submission, payload))
            require(
                receipt.job_id == job_id and receipt.state == JobState.QUEUED,
                "New job was not queued",
            )
            encoded, metadata, wire_input = fixture.dispatched()
            require(
                not wire_contains_credentials(encoded)
                and not wire_contains_credentials(metadata),
                "Dispatch wire data contains a credential signature",
            )
            try:
                wire_job = JobSpec.model_validate_json(encoded)
            except ValidationError:
                raise ConformanceError(
                    "Dispatch contains fields outside JobSpec, including possible credentials"
                ) from None
            require(
                wire_job == submission and wire_input == payload,
                "Dispatched inputs differ from the submitted job",
            )
            rejected(
                IllegalTransition,
                partial(fixture.advance, job_id, JobState.SUCCESS),
                "Runner accepted an illegal queued-to-success transition",
            )
            if active_state == JobState.RUNNING:
                fixture.advance(job_id, JobState.RUNNING)
                rejected(
                    IllegalTransition,
                    partial(fixture.advance, job_id, JobState.QUEUED),
                    "Runner accepted an illegal running-to-queued transition",
                )
            status = poll_status(runner, job_id, receipt)
            require_status(status, job_id, active_state)
            if terminal_state == JobState.CANCELLED:
                finished = validate_status_progress(runner.cancel(job_id), status)
            else:
                fixture.advance(job_id, JobState.SUCCESS)
                finished = poll_status(runner, job_id, status)
            require(
                finished.job_id == job_id and finished.state == terminal_state,
                "Runner reported an incorrect terminal state",
            )
            rejected(
                IllegalTransition,
                partial(fixture.advance, job_id, JobState.RUNNING),
                "Runner accepted a transition from a terminal state",
            )
            status = poll_status(runner, job_id, finished)
            require_status(status, job_id, terminal_state)
            collected = validate(ExecutionResult, runner.collect(job_id))
            require(
                collected.job_id == job_id
                and collected.state == terminal_state
                and collected.input_sha256 == submission.input_sha256
                and collected.source_tree_sha256 == submission.source_tree_sha256
                and collected.requested_execution == submission.requested_execution,
                "Runner lost the terminal result or job traceability",
            )
            status = poll_status(runner, job_id, status)
            require_status(status, job_id, terminal_state)
            if terminal_state == JobState.SUCCESS:
                require(
                    collected.environment is not None
                    and collected.environment.requested == job.target,
                    "Runner reported success for a different target",
                )
                require(
                    bool(collected.artifacts),
                    "Successful fixture returned no artifact to verify",
                )
                for artifact in collected.artifacts:
                    content = runner.fetch_artifact(job_id, artifact.name)
                    require(
                        isinstance(content, bytes)
                        and digest(content) == artifact.sha256,
                        "Runner artifact checksum does not match",
                    )
        finally:
            cleanup_and_check(runner, job_id)

    try:
        receipt = validate(JobStatus, unavailable.submit(job, payload))
        observed = poll_status(unavailable, job.job_id, receipt)
        result = validate(ExecutionResult, unavailable.collect(job.job_id))
        require_status(
            poll_status(unavailable, job.job_id, observed),
            job.job_id,
            JobState.UNAVAILABLE,
        )
        require(
            receipt.job_id == observed.job_id == result.job_id == job.job_id
            and receipt.state == observed.state == result.state == JobState.UNAVAILABLE,
            "Unavailable worker did not report unavailable throughout its lifecycle",
        )
    finally:
        cleanup_and_check(unavailable, job.job_id)
