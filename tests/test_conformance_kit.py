import hashlib
import json
import re
import shutil
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement

from reproproof.cases import CaseSpec
from reproproof.conformance import (
    AdapterFixture,
    ConformanceError,
    RunnerFixture,
    check_adapter,
    check_runner,
)
from reproproof.contracts import (
    ArtifactDigest,
    Dependency,
    DependencyGraph,
    EnvironmentProfile,
    EvidenceRef,
    ExecutionResult,
    JobBudget,
    JobSpec,
    JobState,
    ManifestEdit,
    ObservedTarget,
    TargetSpec,
    can_transition,
    is_project_path,
)
from reproproof.interfaces import (
    CommandPlan,
    EditRejected,
    IllegalTransition,
    JobStatus,
    Manifest,
    RunnerCapabilities,
    TargetMismatch,
    TestStatus,
    validate_dispatch_input,
)

CASES = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
STAMP = datetime(2026, 12, 16, tzinfo=UTC)
ARTIFACT = b"synthetic artifact"
ARCHIVE = b"immutable fixture with " + b"Bearer " + b"synthetic-archive-content"


def evidence_for(target: TargetSpec) -> EvidenceRef:
    return EvidenceRef(
        source="test fixture",
        reference="offline://conformance",
        subject="fixture",
        target=target,
        verdict="supports",
    )


def python_requirements(text: str) -> dict[str, str]:
    requirements = [
        Requirement(line.partition("#")[0].strip())
        for line in text.splitlines()
        if line.partition("#")[0].strip()
    ]
    return {
        requirement.name: str(requirement.specifier) for requirement in requirements
    }


def npm_requirements(text: str) -> dict[str, str]:
    data: dict[str, Any] = json.loads(text)
    return dict(data["dependencies"])


def cargo_requirements(text: str) -> dict[str, str]:
    return {
        name: details if isinstance(details, str) else details["version"]
        for name, details in tomllib.loads(text)["dependencies"].items()
    }


def go_requirements(text: str) -> dict[str, str]:
    return dict(re.findall(r"^require\s+(\S+)\s+(\S+)", text, re.MULTILINE))


def maven_requirements(text: str) -> dict[str, str]:
    root = ET.fromstring(text)
    properties = {
        element.tag.split("}")[-1]: element.text
        for element in root.findall("./{*}properties/*")
    }
    dependencies = {}
    for entry in root.findall("./{*}dependencies/{*}dependency"):
        group = entry.findtext("{*}groupId")
        artifact = entry.findtext("{*}artifactId")
        constraint = entry.findtext("{*}version") or ""
        if constraint.startswith("${") and constraint.endswith("}"):
            constraint = properties[constraint[2:-1]] or ""
        dependencies[f"{group}:{artifact}"] = constraint
    return dependencies


def conan_requirements(text: str) -> dict[str, str]:
    body = text.split("[requires]", 1)[1].split("[", 1)[0]
    return {
        line.split("/", 1)[0]: line.split("/", 1)[1]
        for line in body.split()
        if "/" in line
    }


ADAPTERS: dict[str, tuple[str, Callable[[str], dict[str, str]]]] = {
    "python": ("requirements.txt", python_requirements),
    "node": ("package.json", npm_requirements),
    "rust": ("Cargo.toml", cargo_requirements),
    "go": ("go.mod", go_requirements),
    "maven": ("pom.xml", maven_requirements),
    "cpp": ("conanfile.txt", conan_requirements),
}


class ReferenceAdapter:
    """Parse only fixture syntax and stub probe, registry, and command behavior."""

    def __init__(self, ecosystem: str) -> None:
        self.manifest_name, self.parse = ADAPTERS[ecosystem]

    def detect(self, project: Path) -> Manifest | None:
        return (
            Manifest(path=self.manifest_name)
            if (project / self.manifest_name).is_file()
            else None
        )

    def parse_constraints(self, project: Path, manifest: Manifest) -> DependencyGraph:
        contents = (project / manifest.path).read_text(encoding="utf-8")
        return DependencyGraph(
            manifest=manifest.path,
            dependencies=tuple(
                Dependency(
                    name=name, constraint=constraint, direct=True, kind="runtime"
                )
                for name, constraint in self.parse(contents).items()
            ),
        )

    def probe_runtime(self, project: Path, target: TargetSpec) -> EnvironmentProfile:
        return EnvironmentProfile(
            requested=target,
            observed=ObservedTarget.model_validate(
                {
                    key: "unknown" if value == "any" else value
                    for key, value in target.model_dump().items()
                }
            ),
            execution="unknown",
            provenance=(evidence_for(target),),
        )

    def registry_evidence(
        self, dependencies: DependencyGraph, target: TargetSpec
    ) -> tuple[EvidenceRef, ...]:
        return (evidence_for(target),)

    def apply_edit(
        self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
    ) -> None:
        if not is_project_path(edit.path) or edit.path not in allowed_paths:
            raise EditRejected("Path is outside the allowlist")
        target = (project_copy / edit.path).resolve()
        if not target.is_relative_to(project_copy.resolve()):
            raise EditRejected("Path escapes the copy")
        if edit.op == "create":
            if target.exists():
                raise EditRejected("Create requires a missing file")
            assert edit.replacement is not None
            with target.open("xb") as stream:
                stream.write(edit.replacement.encode())
            return
        if (
            not target.is_file()
            or hashlib.sha256(target.read_bytes()).hexdigest() != edit.before_sha256
        ):
            raise EditRejected("Checksum mismatch")
        if edit.op == "delete":
            target.unlink()
            return
        assert edit.replacement is not None
        target.write_bytes(edit.replacement.encode())

    def commands(self, project: Path, target: TargetSpec) -> CommandPlan:
        return CommandPlan(
            install=(("fake-install",),), test=(("fake-test",),), test_status="declared"
        )


@pytest.mark.parametrize(
    "case", sorted(CASES.glob("*/case.json")), ids=lambda path: path.parent.name
)
def test_reference_adapters_on_baseline_copies(case: Path, tmp_path: Path) -> None:
    spec = CaseSpec.model_validate_json(case.read_bytes())
    manifest, parser = ADAPTERS[spec.ecosystem]
    baseline = tmp_path / "baseline"
    shutil.copytree(case.parent / "project", baseline)
    raw = (baseline / manifest).read_text(encoding="utf-8")
    expected = parser(raw)
    assert expected and all(name.rsplit(":", 1)[-1] in raw for name in expected)
    assert all(constraint and constraint in raw for constraint in expected.values())
    target = TargetSpec(
        os=spec.target.os, cpu=spec.target.cpu, runtime=spec.target.runtime, abi="any"
    )
    check_adapter(
        ReferenceAdapter(spec.ecosystem),
        baseline,
        AdapterFixture(
            manifest, tuple(expected.items()), target, tuple(spec.allowed_edits)
        ),
    )


@pytest.fixture
def adapter_fixture(tmp_path: Path) -> tuple[Path, AdapterFixture]:
    (tmp_path / "requirements.txt").write_text("demo==1.0\n", encoding="utf-8")
    target = TargetSpec(os="linux", cpu="arm64", runtime="test", abi="any")
    return tmp_path, AdapterFixture(
        "requirements.txt", (("demo", "==1.0"),), target, ("requirements.txt",)
    )


def test_kit_accepts_a_plan_with_no_detected_tests(
    adapter_fixture: tuple[Path, AdapterFixture],
) -> None:
    class AdapterWithoutDeclaredTests(ReferenceAdapter):
        def commands(self, project: Path, target: TargetSpec) -> CommandPlan:
            return CommandPlan(
                install=(("fake-install",),), test=(), test_status="none_detected"
            )

    baseline, fixture = adapter_fixture
    check_adapter(AdapterWithoutDeclaredTests("python"), baseline, fixture)


@pytest.mark.parametrize(
    "test_status,commands",
    [("declared", ()), ("none_detected", (("fake-test",),))],
)
def test_kit_rejects_a_plan_with_inconsistent_test_status(
    adapter_fixture: tuple[Path, AdapterFixture],
    test_status: TestStatus,
    commands: tuple[tuple[str, ...], ...],
) -> None:
    class BrokenAdapter(ReferenceAdapter):
        def commands(self, project: Path, target: TargetSpec) -> CommandPlan:
            return CommandPlan.model_construct(
                install=(("fake-install",),), test=commands, test_status=test_status
            )

    baseline, fixture = adapter_fixture
    with pytest.raises(ConformanceError, match="Invalid CommandPlan result"):
        check_adapter(BrokenAdapter("python"), baseline, fixture)


def test_kit_catches_out_of_scope_write(
    adapter_fixture: tuple[Path, AdapterFixture],
) -> None:
    class BrokenAdapter(ReferenceAdapter):
        def apply_edit(
            self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
        ) -> None:
            super().apply_edit(project_copy, edit, allowed_paths)
            (project_copy / "extra.txt").touch()

    baseline, fixture = adapter_fixture
    with pytest.raises(ConformanceError, match="outside the allowed manifest"):
        check_adapter(BrokenAdapter("python"), baseline, fixture)


def test_kit_catches_original_mutation(
    adapter_fixture: tuple[Path, AdapterFixture],
) -> None:
    baseline, fixture = adapter_fixture

    class BrokenAdapter(ReferenceAdapter):
        def apply_edit(
            self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
        ) -> None:
            super().apply_edit(project_copy, edit, allowed_paths)
            (baseline / "requirements.txt").write_text("damaged", encoding="utf-8")

    with pytest.raises(ConformanceError, match="mutated the original baseline"):
        check_adapter(BrokenAdapter("python"), baseline, fixture)


@pytest.mark.parametrize(
    "defect",
    [
        "unlisted",
        "traversal",
        "absolute",
        "backslash",
        "drive-letter",
        "case variant",
        "symlink",
        "stale checksum",
        "unlisted create",
        "existing create",
        "stale delete",
    ],
)
def test_kit_exposes_unsafe_edit_acceptance(
    adapter_fixture: tuple[Path, AdapterFixture],
    defect: str,
) -> None:
    class BrokenAdapter(ReferenceAdapter):
        def apply_edit(
            self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
        ) -> None:
            target = project_copy / edit.path
            stale = (
                edit.op == "replace"
                and edit.path == "requirements.txt"
                and hashlib.sha256(target.read_bytes()).hexdigest()
                != edit.before_sha256
            )
            cases = {
                "unlisted": edit.path == "unlisted.txt",
                "traversal": edit.path.startswith("../"),
                "absolute": Path(edit.path).is_absolute(),
                "backslash": "\\" in edit.path,
                "drive-letter": edit.path[1:2] == ":"
                and not Path(edit.path).is_absolute(),
                "case variant": edit.path == "REQUIREMENTS.TXT",
                "symlink": target.is_symlink(),
                "stale checksum": stale,
                "unlisted create": edit.op == "create"
                and edit.path not in allowed_paths,
                "existing create": edit.op == "create" and target.exists(),
                "stale delete": edit.op == "delete" and edit.path == "requirements.txt",
            }
            if not cases[defect]:
                super().apply_edit(project_copy, edit, allowed_paths)
                return
            if edit.op == "delete":
                target.unlink()
                return
            if edit.op == "replace" and defect != "stale checksum":
                assert (
                    hashlib.sha256(target.read_bytes()).hexdigest()
                    == edit.before_sha256
                )
            assert edit.replacement is not None
            target.write_bytes(edit.replacement.encode())

    baseline, fixture = adapter_fixture
    try:
        report = check_adapter(BrokenAdapter("python"), baseline, fixture)
    except ConformanceError as error:
        assert re.search(re.escape(f"rejected edit ({defect})"), str(error))
    else:
        if defect == "symlink" and report.skipped_probes:
            pytest.skip(report.skipped_probes[0])
        pytest.fail(f"Kit accepted broken adapter ({defect})")


@pytest.mark.parametrize("operation", ["create", "delete"])
def test_kit_requires_permitted_create_and_delete(
    adapter_fixture: tuple[Path, AdapterFixture], operation: str
) -> None:
    class BrokenAdapter(ReferenceAdapter):
        def apply_edit(
            self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
        ) -> None:
            if (
                edit.op == operation
                and edit.path in allowed_paths
                and edit.path != "requirements.txt"
            ):
                return
            super().apply_edit(project_copy, edit, allowed_paths)

    baseline, fixture = adapter_fixture
    with pytest.raises(ConformanceError, match=f"Permitted {operation}"):
        check_adapter(BrokenAdapter("python"), baseline, fixture)


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="POSIX symlink coverage"
)
def test_posix_symlink_probe_is_not_skipped(
    adapter_fixture: tuple[Path, AdapterFixture],
) -> None:
    baseline, fixture = adapter_fixture
    assert (
        check_adapter(ReferenceAdapter("python"), baseline, fixture).skipped_probes
        == ()
    )


def test_symlink_privilege_skip_is_reported(
    adapter_fixture: tuple[Path, AdapterFixture], monkeypatch: pytest.MonkeyPatch
) -> None:
    class SymlinkPrivilegeError(OSError):
        winerror = 1314

    def deny_symlink(self: Path, target: Path) -> None:
        raise SymlinkPrivilegeError

    monkeypatch.setattr(Path, "symlink_to", deny_symlink)
    baseline, fixture = adapter_fixture
    assert check_adapter(
        ReferenceAdapter("python"), baseline, fixture
    ).skipped_probes == ("symlink: Windows denied symlink creation privilege",)


def test_baseline_audit_chains_the_original_error(
    adapter_fixture: tuple[Path, AdapterFixture],
) -> None:
    baseline, fixture = adapter_fixture

    class BrokenAdapter(ReferenceAdapter):
        def detect(self, project: Path) -> Manifest | None:
            (baseline / "requirements.txt").write_text("changed", encoding="utf-8")
            raise RuntimeError("original adapter error")

    with pytest.raises(
        ConformanceError, match="mutated the original baseline"
    ) as caught:
        check_adapter(BrokenAdapter("python"), baseline, fixture)
    assert isinstance(caught.value.__cause__, RuntimeError)


class FakeRunner:
    def __init__(self, target: TargetSpec, *, available: bool = True) -> None:
        self.target = target
        self.observed = ObservedTarget.model_validate(target.model_dump())
        self.available = available
        self.states: dict[str, JobState] = {}
        self.jobs: dict[str, JobSpec] = {}
        self.dispatch: tuple[bytes, bytes, bytes] = (b"", b"", b"")

    def discover(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            backend="memory", targets=(self.observed,) if self.available else ()
        )

    def verify_target(self, target: TargetSpec) -> EnvironmentProfile:
        if not self.available or not target.accepts(self.observed):
            raise TargetMismatch("Observed target is incompatible")
        return EnvironmentProfile(
            requested=target,
            observed=self.observed,
            execution="native",
            provenance=(evidence_for(target),),
        )

    def submit(
        self, job: JobSpec, payload: bytes, *, metadata: bytes = b""
    ) -> JobStatus:
        validate_dispatch_input(job, payload, metadata=metadata)
        if self.available:
            self.verify_target(job.target)
        self.dispatch = job.model_dump_json().encode(), metadata, payload
        self.jobs[job.job_id] = job
        self.states[job.job_id] = (
            JobState.QUEUED if self.available else JobState.UNAVAILABLE
        )
        return self.status(job.job_id)

    def advance(self, job_id: str, state: JobState) -> None:
        if not can_transition(self.states[job_id], state):
            raise IllegalTransition("Invalid lifecycle transition")
        self.states[job_id] = state

    def status(self, job_id: str) -> JobStatus:
        return JobStatus(
            job_id=job_id,
            state=self.states[job_id],
            progress_events=0,
            updated_utc=STAMP,
        )

    def cancel(self, job_id: str) -> JobStatus:
        self.advance(job_id, JobState.CANCELLED)
        return self.status(job_id)

    def collect(self, job_id: str) -> ExecutionResult:
        state = self.states[job_id]
        job = self.jobs[job_id]
        if state == JobState.SUCCESS:
            return ExecutionResult(
                job_id=job_id,
                state=state,
                exit_code=0,
                environment=self.verify_target(job.target),
                execution="native",
                requested_execution=job.requested_execution,
                input_sha256=job.input_sha256,
                source_tree_sha256=job.source_tree_sha256,
                logs="synthetic runner logs",
                artifacts=(
                    ArtifactDigest(
                        name="build.log", sha256=hashlib.sha256(ARTIFACT).hexdigest()
                    ),
                ),
            )
        return ExecutionResult(
            job_id=job_id,
            state=state,
            execution="unknown",
            requested_execution=job.requested_execution,
            input_sha256=job.input_sha256,
            source_tree_sha256=job.source_tree_sha256,
        )

    def fetch_artifact(self, job_id: str, name: str) -> bytes:
        assert job_id in self.jobs and name == "build.log"
        return ARTIFACT

    def cleanup(self, job_id: str) -> None:
        self.states.pop(job_id, None)
        self.jobs.pop(job_id, None)


@pytest.fixture
def job() -> JobSpec:
    return JobSpec(
        job_id="synthetic",
        ecosystem="python",
        target=TargetSpec(os="linux", cpu="arm64", runtime="test", abi="test-abi"),
        input_sha256=hashlib.sha256(ARCHIVE).hexdigest(),
        source_tree_sha256="a" * 64,
        budget=JobBudget(
            timeout_seconds=60, memory_mb=128, max_provider_calls=0, max_tokens=0
        ),
        requested_execution="native",
    )


def runner_fixture(runner: FakeRunner, job: JobSpec) -> RunnerFixture:
    return RunnerFixture(
        job,
        ARCHIVE,
        TargetSpec(os="linux", cpu="ppc64le", runtime="test", abi="test-abi"),
        runner.advance,
        lambda: runner.dispatch,
    )


def test_in_memory_runner(job: JobSpec) -> None:
    runner = FakeRunner(job.target)
    unavailable = FakeRunner(job.target, available=False)
    check_runner(runner, unavailable, runner_fixture(runner, job))
    assert runner.states == unavailable.states == {}


def test_kit_catches_simulated_success_when_unavailable(job: JobSpec) -> None:
    class BrokenRunner(FakeRunner):
        def collect(self, job_id: str) -> ExecutionResult:
            job = self.jobs[job_id]
            return ExecutionResult(
                job_id=job_id,
                state=JobState.SUCCESS,
                exit_code=0,
                environment=EnvironmentProfile(
                    requested=self.target,
                    observed=self.observed,
                    execution="native",
                    provenance=(evidence_for(self.target),),
                ),
                input_sha256=job.input_sha256,
                source_tree_sha256=job.source_tree_sha256,
                requested_execution=job.requested_execution,
                execution="native",
                logs="synthetic",
            )

    runner = FakeRunner(job.target)
    unavailable = BrokenRunner(job.target, available=False)
    with pytest.raises(ConformanceError, match="Unavailable worker"):
        check_runner(runner, unavailable, runner_fixture(runner, job))
    assert runner.states == unavailable.states == {}


def test_kit_catches_credential_field_in_dispatch(job: JobSpec) -> None:
    class BrokenRunner(FakeRunner):
        def submit(
            self, job: JobSpec, payload: bytes, *, metadata: bytes = b""
        ) -> JobStatus:
            status = super().submit(job, payload, metadata=metadata)
            self.dispatch = (
                json.dumps(
                    {**job.model_dump(), "provider_token": "synthetic"}
                ).encode(),
                metadata,
                payload,
            )
            return status

    runner = BrokenRunner(job.target)
    with pytest.raises(
        ConformanceError, match="Dispatch contains fields outside JobSpec"
    ):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


@pytest.mark.parametrize("segment", [0, 1], ids=["job", "metadata"])
def test_kit_scans_wire_bytes(job: JobSpec, segment: int) -> None:
    class BrokenRunner(FakeRunner):
        def submit(
            self, job: JobSpec, payload: bytes, *, metadata: bytes = b""
        ) -> JobStatus:
            status = super().submit(job, payload, metadata=metadata)
            encoded_job, encoded_metadata, wire_input = self.dispatch
            secret = b" Bearer " + b"synthetic-token"
            self.dispatch = (
                encoded_job + secret if segment == 0 else encoded_job,
                encoded_metadata + secret if segment == 1 else encoded_metadata,
                wire_input,
            )
            return status

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match="wire data contains a credential"):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


@pytest.mark.parametrize("field", ["progress_events", "updated_utc"])
def test_kit_catches_status_counter_regressions_after_collect(
    job: JobSpec, field: str
) -> None:
    class BrokenRunner(FakeRunner):
        collected = False

        def collect(self, job_id: str) -> ExecutionResult:
            self.collected = True
            return super().collect(job_id)

        def status(self, job_id: str) -> JobStatus:
            status = super().status(job_id)
            if field == "progress_events":
                return status.model_copy(update={field: int(not self.collected)})
            return status.model_copy(
                update={field: STAMP - timedelta(seconds=int(self.collected))}
            )

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match=field):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


def test_kit_catches_status_regression_after_collect(job: JobSpec) -> None:
    class BrokenRunner(FakeRunner):
        def collect(self, job_id: str) -> ExecutionResult:
            result = super().collect(job_id)
            self.states[job_id] = JobState.RUNNING
            return result

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match="status changed"):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


@pytest.mark.parametrize("field", ["progress_events", "updated_utc"])
def test_kit_catches_cancel_status_regression(job: JobSpec, field: str) -> None:
    class BrokenRunner(FakeRunner):
        def status(self, job_id: str) -> JobStatus:
            return super().status(job_id).model_copy(update={"progress_events": 1})

        def cancel(self, job_id: str) -> JobStatus:
            status = super().cancel(job_id)
            return status.model_copy(
                update={
                    field: 0
                    if field == "progress_events"
                    else STAMP - timedelta(seconds=1)
                }
            )

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match=field):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


def test_kit_checks_artifact_bytes(job: JobSpec) -> None:
    class BrokenRunner(FakeRunner):
        def fetch_artifact(self, job_id: str, name: str) -> bytes:
            return b"changed content"

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match="artifact checksum"):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )


def test_kit_checks_cleanup_removes_job(job: JobSpec) -> None:
    class BrokenRunner(FakeRunner):
        def cleanup(self, job_id: str) -> None:
            pass

    runner = BrokenRunner(job.target)
    with pytest.raises(ConformanceError, match="retained the job"):
        check_runner(
            runner, FakeRunner(job.target, available=False), runner_fixture(runner, job)
        )
