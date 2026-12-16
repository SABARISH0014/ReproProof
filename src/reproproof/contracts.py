"""Frozen models shared by adapters, runners, and repair orchestration."""

import json
import re
from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_serializer,
    model_validator,
)

from reproproof.cases import SHA256, FailureClass, ProjectPath
from reproproof.credential_patterns import CredentialRejected, contains_credentials

CONTRACT_VERSION: Literal["1"] = "1"
UNKNOWN = "unknown"
Ecosystem = Literal["python", "node", "rust", "go", "maven", "cpp"]
ExecutionMode = Literal["native", "emulated", "unknown"]
RequestedExecution = Literal["native", "emulated", "any"]
JobId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", min_length=1, max_length=64
    ),
]
TargetValue = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9 ._()\[\]+-]+$", min_length=1, max_length=64
    ),
]
LargeText = Annotated[str, StringConstraints(max_length=1_048_576)]
BoundedString = Annotated[str, StringConstraints(min_length=1, max_length=4096)]
AllowedPath = Annotated[ProjectPath, StringConstraints(max_length=4096)]
CpuValue = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9 ._()\[\]+/:,-]+$", min_length=1, max_length=64
    ),
]
RuntimeValue = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9 ._()\[\]+/:,-]+$", min_length=1, max_length=128
    ),
]
PATH_ADAPTER = TypeAdapter(AllowedPath)
DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.IGNORECASE)


class ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILURE = "failure"
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {JobState.SUCCESS, JobState.FAILURE, JobState.UNAVAILABLE, JobState.CANCELLED}
)
TRANSITIONS = {
    JobState.QUEUED: (
        JobState.RUNNING,
        JobState.FAILURE,
        JobState.UNAVAILABLE,
        JobState.CANCELLED,
    ),
    JobState.RUNNING: (
        JobState.SUCCESS,
        JobState.FAILURE,
        JobState.UNAVAILABLE,
        JobState.CANCELLED,
    ),
    JobState.SUCCESS: (),
    JobState.FAILURE: (),
    JobState.UNAVAILABLE: (),
    JobState.CANCELLED: (),
}


def can_transition(current: JobState, proposed: JobState) -> bool:
    return proposed in TRANSITIONS[current]


def is_project_path(path: str) -> bool:
    """Accept a canonical, portable path relative to a project root."""
    # Verified edit paths rely on these checks because their field has no path pattern.
    if not path.isascii() or any(
        ord(character) < 32 or ord(character) == 127 for character in path
    ):
        return False
    try:
        PATH_ADAPTER.validate_python(path)
    except ValidationError:
        return False
    return all(
        not piece.endswith((".", " ")) and DEVICE.fullmatch(piece) is None
        for piece in path.split("/")
    )


class TargetSpec(ContractModel):
    invalid_marker: ClassVar[str] = UNKNOWN
    os: TargetValue
    cpu: CpuValue
    runtime: RuntimeValue
    abi: TargetValue

    @model_validator(mode="after")
    def validate_target_values(self) -> Self:
        values = (self.os, self.cpu, self.runtime, self.abi)
        if any(
            not value.strip() or value.strip().casefold() == self.invalid_marker
            for value in values
        ):
            raise ValueError(
                f"Target fields must be nonblank and cannot use {self.invalid_marker}"
            )
        if any(
            value != "any" and value.strip().casefold() == "any" for value in values
        ):
            raise ValueError("Target wildcard must be exactly lowercase any")
        return self

    def accepts(self, target: "TargetSpec") -> bool:
        return all(
            requested == "any" or requested == measured
            for requested, measured in (
                (self.os, target.os),
                (self.cpu, target.cpu),
                (self.runtime, target.runtime),
                (self.abi, target.abi),
            )
        )


class ObservedTarget(TargetSpec):
    invalid_marker: ClassVar[str] = "any"


class EvidenceRef(ContractModel):
    source: BoundedString
    reference: BoundedString
    subject: BoundedString
    target: TargetSpec
    verdict: Literal["supports", "contradicts", "inconclusive"]
    sha256: SHA256 | None = None


class EnvironmentProfile(ContractModel):
    requested: TargetSpec
    observed: ObservedTarget
    execution: ExecutionMode
    provenance: Annotated[tuple[EvidenceRef, ...], Field(min_length=1, max_length=256)]


class JobBudget(ContractModel):
    timeout_seconds: Annotated[int, Field(ge=1, le=86400)]
    memory_mb: Annotated[int, Field(ge=1, le=262144)]
    max_provider_calls: Annotated[int, Field(ge=0, le=1000)]
    max_tokens: Annotated[int, Field(ge=0, le=10000000)]


class JobSpec(ContractModel):
    contract_version: Literal["1"] = CONTRACT_VERSION
    job_id: JobId
    ecosystem: Ecosystem
    target: TargetSpec
    source_tree_sha256: SHA256
    input_sha256: SHA256
    budget: JobBudget
    requested_execution: RequestedExecution
    allowed_edits: Annotated[tuple[AllowedPath, ...], Field(max_length=256)] = ()

    @model_validator(mode="after")
    def validate_allowlist(self) -> Self:
        if any(not is_project_path(path) for path in self.allowed_edits):
            raise ValueError("Allowed edits must be canonical project-relative paths")
        if len({path.casefold() for path in self.allowed_edits}) != len(
            self.allowed_edits
        ):
            raise ValueError("Allowed edits must be distinct ignoring case")
        if contains_credentials(self.model_dump()):
            raise CredentialRejected("Job fields cannot contain credentials")
        return self


class Dependency(ContractModel):
    name: BoundedString
    constraint: BoundedString
    direct: bool
    resolved: BoundedString | None = None
    kind: Literal["runtime", "dev", "build", "tool", "unknown"]


class DependencyEdge(ContractModel):
    dependency: BoundedString
    requires: BoundedString


class DependencyGraph(ContractModel):
    manifest: BoundedString
    dependencies: Annotated[tuple[Dependency, ...], Field(max_length=4096)]
    edges: Annotated[tuple[DependencyEdge, ...], Field(max_length=4096)] = ()


class ManifestEdit(ContractModel):
    # An untrusted edit request. The adapter checks its path before writing.
    path: BoundedString
    op: Literal["replace", "create", "delete"]
    before_sha256: SHA256 | None
    replacement: LargeText | None = None

    @model_validator(mode="after")
    def validate_operation(self) -> Self:
        if (self.before_sha256 is None) != (self.op == "create"):
            raise ValueError("The baseline checksum is null only for create")
        if (self.replacement is None) != (self.op == "delete"):
            raise ValueError("Replacement content is required except for delete")
        if self.op == "delete" and "replacement" in self.model_fields_set:
            raise ValueError("Delete omits the replacement field")
        return self

    @model_serializer(mode="wrap")
    def serialize_operation(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.op == "delete":
            data.pop("replacement", None)
        return data


class RepairCandidate(ContractModel):
    candidate_id: BoundedString
    edits: Annotated[tuple[ManifestEdit, ...], Field(min_length=1, max_length=256)]
    rationale: BoundedString
    strategy: Literal["rule", "agentic", "hybrid"]
    evidence: Annotated[tuple[EvidenceRef, ...], Field(max_length=256)] = ()


class TestResult(ContractModel):
    __test__ = False
    name: BoundedString
    passed: bool


class ArtifactDigest(ContractModel):
    name: BoundedString
    sha256: SHA256


class ExecutionResult(ContractModel):
    job_id: JobId
    state: JobState
    input_sha256: SHA256
    source_tree_sha256: SHA256
    requested_execution: RequestedExecution
    execution: ExecutionMode
    environment: EnvironmentProfile | None = None
    exit_code: int | None = None
    failure_class: FailureClass | None = None
    logs: LargeText = ""
    diff: LargeText = ""
    tests: Annotated[tuple[TestResult, ...], Field(max_length=1024)] = ()
    artifacts: Annotated[tuple[ArtifactDigest, ...], Field(max_length=1024)] = ()

    @model_validator(mode="after")
    def validate_terminal_result(self) -> Self:
        if self.state not in TERMINAL_STATES:
            raise ValueError("Execution results require a terminal job state")
        if (
            self.environment is not None
            and self.environment.execution != self.execution
        ):
            raise ValueError("Execution mode differs from the environment profile")
        if self.state == JobState.SUCCESS:
            if self.exit_code != 0 or self.failure_class is not None:
                raise ValueError("Success requires exit zero and no failure class")
            if self.environment is None or not self.environment.requested.accepts(
                self.environment.observed
            ):
                raise ValueError("Success requires a matching observed target")
            if self.execution == UNKNOWN or self.requested_execution not in (
                "any",
                self.execution,
            ):
                raise ValueError(
                    "Success requires known execution matching the requested mode"
                )
            if any(not test.passed for test in self.tests):
                raise ValueError("Success requires all reported tests to pass")
            if not self.logs.strip():
                raise ValueError("Success requires nonblank logs")
        if self.state == JobState.UNAVAILABLE and (
            self.exit_code is not None or self.failure_class is not None
        ):
            raise ValueError(
                "Unavailable execution cannot report an exit code or failure class"
            )
        if self.state == JobState.CANCELLED:
            if self.failure_class is not None:
                raise ValueError("Cancelled execution cannot report a failure class")
            if self.exit_code == 0:
                raise ValueError("Cancelled execution cannot report exit zero")
        if (
            self.state == JobState.FAILURE
            and self.exit_code in (None, 0)
            and self.failure_class is None
        ):
            raise ValueError("Failure requires a nonzero exit code or failure class")
        return self


class ValidationResult(ContractModel):
    passed: bool
    tests: Annotated[tuple[TestResult, ...], Field(max_length=1024)] = ()
    issues: Annotated[tuple[BoundedString, ...], Field(max_length=1024)] = ()

    @model_validator(mode="after")
    def validate_pass(self) -> Self:
        if self.passed and (self.issues or any(not test.passed for test in self.tests)):
            raise ValueError("Passing validation cannot contain failed checks")
        return self


class RepairResult(ContractModel):
    job: JobSpec
    execution: ExecutionResult
    candidate: RepairCandidate | None = None
    validation: ValidationResult | None = None
    verified: bool = False
    evidence: Annotated[tuple[EvidenceRef, ...], Field(max_length=256)] = ()

    @model_validator(mode="after")
    def validate_verification(self) -> Self:
        if (
            self.job.job_id != self.execution.job_id
            or self.job.input_sha256 != self.execution.input_sha256
            or self.job.source_tree_sha256 != self.execution.source_tree_sha256
            or self.job.requested_execution != self.execution.requested_execution
            or (
                self.execution.environment is not None
                and self.job.target != self.execution.environment.requested
            )
        ):
            raise ValueError(
                "Execution does not match the job id, checksums or requested target and mode"
            )
        if self.verified:
            environment = self.execution.environment
            if (
                self.execution.state != JobState.SUCCESS
                or environment is None
                or self.candidate is None
            ):
                raise ValueError(
                    "Verified repairs require successful execution and a candidate"
                )
            if (
                self.validation is None
                or not self.validation.passed
                or not self.validation.tests
            ):
                raise ValueError(
                    "Verified repairs require passing validation with at least one check"
                )
            if not self.evidence:
                raise ValueError("Verified repairs require evidence")
            if any(not is_project_path(edit.path) for edit in self.candidate.edits):
                raise ValueError(
                    "Verified repair edits must use portable project paths"
                )
            if any(
                edit.path not in self.job.allowed_edits for edit in self.candidate.edits
            ):
                raise ValueError(
                    "Verified repair edits must exactly match the job allowlist"
                )
            supporting_targets = tuple(
                item.target for item in self.evidence if item.verdict == "supports"
            )
            if any(
                target.os == target.cpu == target.runtime == target.abi == "any"
                for target in supporting_targets
            ):
                raise ValueError(
                    "Supporting evidence cannot use any for every target field"
                )
            if not any(
                target.accepts(environment.observed) and self.job.target.accepts(target)
                for target in supporting_targets
            ):
                raise ValueError(
                    "Verified repairs require supporting evidence matching the observed and requested targets"
                )
            if any(
                item.verdict == "contradicts"
                and item.target.accepts(environment.observed)
                for item in self.evidence
            ):
                raise ValueError(
                    "Evidence contradicts the repair for the observed execution target"
                )
        return self


CONTRACTS = (
    JobSpec,
    TargetSpec,
    EnvironmentProfile,
    DependencyGraph,
    RepairCandidate,
    ExecutionResult,
    ValidationResult,
    RepairResult,
)


def contract_schema_bytes(model: type[ContractModel]) -> bytes:
    """Return the stable checkout format used by the v1 schema files."""
    return (
        json.dumps(model.model_json_schema(), indent=2, sort_keys=True) + "\n"
    ).encode()
