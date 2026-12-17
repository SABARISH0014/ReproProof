"""Typed boundaries for ecosystem adapters and authenticated runner backends."""

import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from reproproof.contracts import (
    BoundedString,
    ContractModel,
    DependencyGraph,
    EnvironmentProfile,
    EvidenceRef,
    ExecutionResult,
    JobId,
    JobSpec,
    JobState,
    ManifestEdit,
    ObservedTarget,
    TargetSpec,
)
from reproproof.credential_patterns import (
    CredentialRejected,
    contains_credentials,
    wire_contains_credentials,
)


class EditRejected(ValueError):
    """An edit violates the path allowlist or the baseline checksum."""


class TargetMismatch(ValueError):
    """Observed runner capabilities differ from the requested target."""


class ChecksumMismatch(ValueError):
    """Submitted input bytes differ from the job's checksum."""


def validate_dispatch_input(
    job: JobSpec, payload: bytes, *, metadata: bytes = b""
) -> None:
    if contains_credentials(job.model_dump()) or wire_contains_credentials(metadata):
        raise CredentialRejected("Job envelope contains a credential signature")
    if hashlib.sha256(payload).hexdigest() != job.input_sha256:
        raise ChecksumMismatch("Input checksum mismatch")


class IllegalTransition(ValueError):
    """A runner tried to change state outside the v1 lifecycle."""


class Manifest(ContractModel):
    path: BoundedString


Argv = Annotated[tuple[BoundedString, ...], Field(min_length=1, max_length=128)]
TestStatus = Literal["declared", "none_detected"]


class CommandPlan(ContractModel):
    model_config = ConfigDict(
        json_schema_extra={
            "if": {
                "properties": {"test_status": {"const": "declared"}},
                "required": ["test_status"],
            },
            "then": {"properties": {"test": {"minItems": 1}}},
            "else": {
                "if": {
                    "properties": {"test_status": {"const": "none_detected"}},
                    "required": ["test_status"],
                },
                "then": {"properties": {"test": {"maxItems": 0}}},
            },
        }
    )

    install: Annotated[tuple[Argv, ...], Field(min_length=1, max_length=64)]
    build: Annotated[tuple[Argv, ...], Field(max_length=64)] = ()
    test: Annotated[tuple[Argv, ...], Field(max_length=64)]
    test_status: TestStatus

    @model_validator(mode="after")
    def validate_test_status(self) -> Self:
        if self.test_status == "declared" and not self.test:
            raise ValueError("Declared tests require at least one test command")
        if self.test_status == "none_detected" and self.test:
            raise ValueError("A plan with none_detected requires an empty test list")
        return self


class RunnerCapabilities(ContractModel):
    backend: BoundedString
    targets: Annotated[tuple[ObservedTarget, ...], Field(max_length=256)]


class JobStatus(ContractModel):
    job_id: JobId
    state: JobState
    progress_events: Annotated[int, Field(ge=0)]
    updated_utc: AwareDatetime

    @field_validator("updated_utc")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("Status timestamp must be in UTC")
        return value


class EcosystemAdapter(Protocol):
    def detect(self, project: Path) -> Manifest | None: ...

    def parse_constraints(
        self, project: Path, manifest: Manifest
    ) -> DependencyGraph: ...

    def probe_runtime(
        self, project: Path, target: TargetSpec
    ) -> EnvironmentProfile: ...

    def registry_evidence(
        self, dependencies: DependencyGraph, target: TargetSpec
    ) -> tuple[EvidenceRef, ...]: ...

    def apply_edit(
        self, project_copy: Path, edit: ManifestEdit, allowed_paths: tuple[str, ...]
    ) -> None:
        """Create at a missing allowed path or replace/delete a checksum-matching file."""
        ...

    def commands(self, project: Path, target: TargetSpec) -> CommandPlan: ...


class RunnerBackend(Protocol):
    """Transport authentication belongs to the backend and stays outside job data."""

    def discover(self) -> RunnerCapabilities: ...

    def verify_target(self, target: TargetSpec) -> EnvironmentProfile: ...

    def submit(
        self, job: JobSpec, payload: bytes, *, metadata: bytes = b""
    ) -> JobStatus:
        """Authenticate dispatch and call validate_dispatch_input before accepting it."""
        ...

    def status(self, job_id: str) -> JobStatus | None: ...

    def cancel(self, job_id: str) -> JobStatus: ...

    def collect(self, job_id: str) -> ExecutionResult: ...

    def fetch_artifact(self, job_id: str, name: str) -> bytes: ...

    def cleanup(self, job_id: str) -> None: ...
