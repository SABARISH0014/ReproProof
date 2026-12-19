"""Schema for approved benchmark cases."""

from collections.abc import Sequence
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


def resolve_oracle_command(command: Sequence[str], directory: str) -> tuple[str, ...]:
    return tuple(
        f"{directory}/{arg.removeprefix('{oracle}/')}"
        if arg.startswith("{oracle}/")
        else arg
        for arg in command
    )


CaseId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]
Nonempty = Annotated[str, StringConstraints(min_length=1)]
SHA256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Filename = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")]
PatchFilename = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.patch$")
]
ProjectPath = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
]
FailureClass = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
]


class CaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Target(CaseModel):
    os: Literal["linux", "windows", "macos"]
    cpu: Nonempty
    runtime: Nonempty
    label: Nonempty
    image: Nonempty | None


class Oracle(CaseModel):
    files: Annotated[list[Filename], Field(min_length=1)]
    command: Annotated[list[Nonempty], Field(min_length=1)]
    expected_exit_status: Annotated[int, Field(ge=0, le=255)]


class ArtifactPin(CaseModel):
    filename: Nonempty
    sha256: SHA256 | None


class Pins(CaseModel):
    source_tree_sha256: SHA256
    oracle_sha256: dict[Filename, SHA256]
    dependency_artifacts: list[ArtifactPin]
    runner_image_digest: Digest | None


class CaseSpec(CaseModel):
    id: CaseId
    ecosystem: Literal["python", "node", "rust", "go", "maven", "cpp"]
    outcome_class: Literal["repair", "compatible", "unrepairable"]
    target: Target
    failure_description: str
    expected_failure_class: FailureClass | None
    allowed_edits: list[ProjectPath]
    executable_files: list[ProjectPath]
    oracle: Oracle
    pins: Pins
    synthetic: bool
    notes: str
    negative_patch: PatchFilename | None = None

    @model_validator(mode="after")
    def check_isolation_and_repair_pins(self) -> Self:
        oracle_files = {name.casefold() for name in self.oracle.files}
        if "case.json" in oracle_files or len(oracle_files) != len(self.oracle.files):
            raise ValueError("Oracle files must be distinct case-local filenames.")
        if self.pins.oracle_sha256.keys() != set(self.oracle.files):
            raise ValueError("Pin exactly the declared oracle files.")
        if any(
            any(part in {".", ".."} for part in path.split("/"))
            for path in self.executable_files
        ):
            raise ValueError("Executable files must remain in the project.")
        if any(
            path.casefold() in oracle_files
            or any(part in {".", ".."} for part in path.split("/"))
            for path in self.allowed_edits
        ):
            raise ValueError(
                "Allowed edits must remain in the project and exclude oracle files."
            )
        referenced = {
            argument.removeprefix("{oracle}/")
            for argument in self.oracle.command
            if argument.startswith("{oracle}/")
        }
        if not referenced or not referenced.issubset(self.oracle.files):
            raise ValueError(
                "Oracle argv must reference declared files through {oracle}/."
            )
        if self.outcome_class == "repair":
            if (
                not self.negative_patch
                or self.negative_patch.casefold() == f"{self.id}.patch"
            ):
                raise ValueError("Repair cases require a distinct negative patch.")
            if self.pins.runner_image_digest is None:
                raise ValueError("Repair cases require a runner image digest.")
        return self
