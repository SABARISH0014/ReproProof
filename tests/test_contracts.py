import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reproproof.contracts import (
    CONTRACT_VERSION,
    CONTRACTS,
    TRANSITIONS,
    UNKNOWN,
    ContractModel,
    EnvironmentProfile,
    ExecutionResult,
    JobBudget,
    JobSpec,
    JobState,
    ManifestEdit,
    ObservedTarget,
    RepairResult,
    TargetSpec,
    can_transition,
    contract_schema_bytes,
    is_project_path,
)
from reproproof.credential_patterns import CredentialRejected, contains_credentials
from reproproof.interfaces import (
    CommandPlan,
    JobStatus,
    Manifest,
    RunnerCapabilities,
    validate_dispatch_input,
)

SCHEMAS = Path(__file__).resolve().parents[1] / "docs/contracts/v1"
EXAMPLES = SCHEMAS / "examples"
FROZEN_MODELS = (*CONTRACTS, CommandPlan)


def example(name: str) -> dict[str, Any]:
    return json.loads((EXAMPLES / f"{name}.valid.json").read_bytes())


@pytest.mark.parametrize("model", FROZEN_MODELS, ids=lambda model: model.__name__)
def test_frozen_models_schemas_and_examples(model: type[ContractModel]) -> None:
    assert CONTRACT_VERSION == SCHEMAS.name.removeprefix("v")
    assert (
        contract_schema_bytes(model)
        == (SCHEMAS / f"{model.__name__}.schema.json").read_bytes()
    )
    instance = model.model_validate_json(
        (EXAMPLES / f"{model.__name__}.valid.json").read_bytes()
    )
    assert model.model_validate_json(instance.model_dump_json()) == instance
    assert model.model_config["frozen"]


INVALID_EXAMPLES = sorted(EXAMPLES.glob("*.invalid.*.json"))
VERIFIED_EVIDENCE_EXAMPLES = (
    "RepairResult.valid.evidence-other-abi.json",
    "RepairResult.valid.evidence-inconclusive.json",
)


@pytest.mark.parametrize("name", VERIFIED_EVIDENCE_EXAMPLES)
def test_frozen_verified_evidence_examples(name: str) -> None:
    result = RepairResult.model_validate_json((EXAMPLES / name).read_bytes())
    assert result.verified
    assert RepairResult.model_validate_json(result.model_dump_json()) == result


def test_frozen_plan_without_detected_tests() -> None:
    plan = CommandPlan.model_validate_json(
        (EXAMPLES / "CommandPlan.valid.none-detected.json").read_bytes()
    )
    assert plan.test_status == "none_detected"
    assert plan.install and not plan.test
    assert CommandPlan.model_validate_json(plan.model_dump_json()) == plan


@pytest.mark.parametrize("path", INVALID_EXAMPLES, ids=lambda path: path.stem)
def test_frozen_invalid_examples_have_expected_errors(path: Path) -> None:
    model_name = path.name.split(".", 1)[0]
    model = next(model for model in FROZEN_MODELS if model.__name__ == model_name)
    record = json.loads(path.read_bytes())
    with pytest.raises(ValidationError) as caught:
        model.model_validate_json(json.dumps(record["input"]))
    assert [error["msg"] for error in caught.value.errors()] == [
        record["expected_error"]
    ]


def test_frozen_file_lists() -> None:
    assert {path.name for path in SCHEMAS.iterdir() if path.is_file()} == {
        "transitions.json",
        *(f"{model.__name__}.schema.json" for model in FROZEN_MODELS),
    }
    broken_examples = {
        "CommandPlan": (
            "declared-empty none-detected-with-commands missing-test-status "
            "empty-install shell-string"
        ),
        "DependencyGraph": "dependency-kind",
        "EnvironmentProfile": "observed-any",
        "ExecutionResult": (
            "cancelled-failure-class cancelled-exit-zero exit-unavailable failure-unavailable failure-zero failure-no-exit "
            "nonterminal profile-mode success-exit-null success-exit-nonzero success-failure-class "
            "success-logs success-mode-mismatch success-mode-unknown success-no-profile "
            "success-target-mismatch success-tests"
        ),
        "JobSpec": (
            "budget-calls-max budget-calls-min budget-memory-max budget-memory-min budget-timeout-max "
            "budget-timeout-min budget-tokens-max budget-tokens-min budget-type budget-missing "
            "credential-auth-header credential-key path-absolute path-backslash path-bidi path-case-collision "
            "path-control path-dot path-double-slash path-drive path-non-ascii path-device path-device-extension "
            "path-trailing-dot path-trailing-space path-traversal"
        ),
        "RepairCandidate": "create-checksum create-content delete-checksum delete-content delete-null replace-checksum replace-content",
        "RepairResult": (
            "allowlist-case allowlist-other checksum-input checksum-source edit-path evidence-empty "
            "evidence-contradicts evidence-other-target evidence-wrong-abi evidence-all-any "
            "evidence-outside-request no-candidate no-validation unsuccessful "
            "validation-empty validation-failed job-id requested-mode requested-target "
            "evidence-conflict-observed evidence-conflict-any"
        ),
        "TargetSpec": "abi-missing any-uppercase any-titlecase any-whitespace requested-unknown",
        "ValidationResult": "passing-with-failed-test passing-with-issue",
    }
    assert {path.name for path in EXAMPLES.iterdir()} == {
        *(f"{model.__name__}.valid.json" for model in FROZEN_MODELS),
        "CommandPlan.valid.none-detected.json",
        *VERIFIED_EVIDENCE_EXAMPLES,
        *(
            f"{model}.invalid.{rule}.json"
            for model, rules in broken_examples.items()
            for rule in rules.split()
        ),
    }


def test_command_plan_schema_reports_only_required_for_missing_status() -> None:
    def errors(schema: dict[str, Any], value: object) -> list[str]:
        # Evaluate the assertion keywords used by the CommandPlan schema.
        failures: list[str] = []
        types = {"object": dict, "array": list, "string": str}
        if "type" in schema and not isinstance(value, types[schema["type"]]):
            return ["type"]
        if "const" in schema and value != schema["const"]:
            failures.append("const")
        if "enum" in schema and value not in schema["enum"]:
            failures.append("enum")
        if isinstance(value, dict):
            failures.extend(
                "required" for name in schema.get("required", []) if name not in value
            )
            properties = schema.get("properties", {})
            if (
                schema.get("additionalProperties") is False
                and value.keys() - properties.keys()
            ):
                failures.append("additionalProperties")
            for name in value.keys() & properties.keys():
                failures.extend(errors(properties[name], value[name]))
        if isinstance(value, list):
            if "items" in schema:
                for item in value:
                    failures.extend(errors(schema["items"], item))
            if len(value) < schema.get("minItems", 0):
                failures.append("minItems")
            if len(value) > schema.get("maxItems", len(value)):
                failures.append("maxItems")
        if isinstance(value, str):
            if len(value) < schema.get("minLength", 0):
                failures.append("minLength")
            if len(value) > schema.get("maxLength", len(value)):
                failures.append("maxLength")
        if "if" in schema:
            branch = "else" if errors(schema["if"], value) else "then"
            failures.extend(errors(schema.get(branch, {}), value))
        return failures

    schema = json.loads((SCHEMAS / "CommandPlan.schema.json").read_bytes())
    fixture = EXAMPLES / "CommandPlan.invalid.missing-test-status.json"
    payload = json.loads(fixture.read_bytes())["input"]
    assert errors(schema, payload) == ["required"]
    assert errors(schema, {**payload, "test": example("CommandPlan")["test"]}) == [
        "required"
    ]


def test_nested_models_are_frozen() -> None:
    job = JobSpec.model_validate_json(json.dumps(example("JobSpec")))
    with pytest.raises(ValidationError, match="frozen"):
        setattr(job, "job_id", "another-job")  # noqa: B010
    with pytest.raises(ValidationError, match="frozen"):
        setattr(job.target, "abi", "other")  # noqa: B010


@pytest.mark.parametrize(
    "field", ["provider_credentials", "api_key", "token", "secrets"]
)
def test_job_rejects_credential_fields(field: str) -> None:
    assert field not in JobSpec.model_json_schema()["properties"]
    with pytest.raises(ValidationError, match="Extra inputs"):
        JobSpec.model_validate_json(
            json.dumps({**example("JobSpec"), field: "synthetic"})
        )


@pytest.mark.parametrize(
    "field", ["job_id", "os", "cpu", "runtime", "abi", "allowed_edits"]
)
def test_job_rejects_key_shapes_in_free_form_fields(field: str) -> None:
    data = example("JobSpec")
    key = "gsk_" + "a" * 25
    if field in data["target"]:
        data["target"][field] = key
    elif field == "allowed_edits":
        data[field] = [f"manifest/{key}.txt"]
    else:
        data[field] = key
    with pytest.raises(ValidationError, match="cannot contain credentials"):
        JobSpec.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    "metadata",
    [
        b"Bearer " + b"synthetic-token",
        rb'{"data":"B\u0065arer synthetic-token"}',
        b"metadata: " + b"AIza" + b"a" * 35,
        b"sk-ant-" + b"a" * 25,
        b"sk-proj-" + b"a" * 25,
        b"ghp_" + b"a" * 25,
        b"github_pat_" + b"a" * 25,
        b"AKIA" + b"A" * 16,
        b"xoxb-" + b"123456-abcdef",
        b"xoxp-" + b"123456-abcdef",
    ],
)
def test_dispatch_checks_credential_shapes(metadata: bytes) -> None:
    data = example("JobSpec")
    data["input_sha256"] = hashlib.sha256(metadata).hexdigest()
    job = JobSpec.model_validate_json(json.dumps(data))
    validate_dispatch_input(job, metadata)
    with pytest.raises(CredentialRejected):
        validate_dispatch_input(job, metadata, metadata=metadata)


@pytest.mark.parametrize(
    "field,value",
    [
        ("job_id", "a" * 65),
        ("job_id", "-invalid"),
        ("runtime", "a" * 129),
        ("runtime", "bad?runtime"),
        ("cpu", "a" * 65),
        ("os", "linux/arm64"),
        ("abi", "glibc:2"),
    ],
)
def test_job_and_target_character_and_length_bounds(field: str, value: str) -> None:
    data = example("JobSpec")
    (data if field == "job_id" else data["target"])[field] = value
    with pytest.raises(ValidationError):
        JobSpec.model_validate_json(json.dumps(data))
    assert TargetSpec(
        os="linux", cpu="arm64", runtime="java 8 (maven 3.9.16)", abi="any"
    ).runtime.startswith("java")


@pytest.mark.parametrize(
    "field,value",
    [
        ("runtime", "go1.22.12 linux/arm64"),
        ("runtime", "rust:1.100.1-slim-bookworm"),
        ("runtime", "python 3.12, glibc 2.41"),
        ("cpu", "arm/v7"),
    ],
)
def test_job_accepts_runtime_and_cpu_descriptions(field: str, value: str) -> None:
    data = example("JobSpec")
    data["target"][field] = value
    assert getattr(JobSpec.model_validate_json(json.dumps(data)).target, field) == value


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "source/../escape",
        "/abs",
        "C:/abs",
        "C:drive",
        r"src\file",
        "./file",
        "a//b",
        "src/name.",
        "src/name ",
        "CON",
        "prn.txt",
        "aux/run",
        "NUL.bin",
        "com9.log",
        "LPT1.zip",
        "non-ascii-é",
        "bad\u202ename",
        "control\x01",
    ],
)
def test_allowlist_rejects_nonportable_paths(path: str) -> None:
    assert not is_project_path(path)
    with pytest.raises(ValidationError):
        JobSpec.model_validate_json(
            json.dumps({**example("JobSpec"), "allowed_edits": [path]})
        )


def test_allowlist_rejects_case_collisions() -> None:
    with pytest.raises(ValidationError, match="ignoring case"):
        JobSpec.model_validate_json(
            json.dumps({**example("JobSpec"), "allowed_edits": ["go.mod", "Go.mod"]})
        )


def test_requested_and_observed_wildcards() -> None:
    profile = EnvironmentProfile.model_validate_json(
        json.dumps(example("EnvironmentProfile"))
    )
    observed = ObservedTarget(
        os=profile.observed.os,
        cpu=profile.observed.cpu,
        runtime=profile.observed.runtime,
        abi=UNKNOWN,
    )
    assert profile.requested.accepts(observed)
    known = TargetSpec(
        os=observed.os, cpu=observed.cpu, runtime=observed.runtime, abi="glibc"
    )
    assert not known.accepts(observed)
    with pytest.raises(ValidationError):
        TargetSpec.model_validate({"os": "linux", "cpu": "arm64", "runtime": "test"})
    with pytest.raises(ValidationError):
        TargetSpec(os="unknown", cpu="arm64", runtime="test", abi="any")
    with pytest.raises(ValidationError):
        ObservedTarget(os="any", cpu="arm64", runtime="test", abi="unknown")


@pytest.mark.parametrize(
    "field,value",
    [
        ("timeout_seconds", 86401),
        ("memory_mb", 262145),
        ("max_provider_calls", 1001),
        ("max_tokens", 10000001),
    ],
)
def test_budget_rejects_values_over_schema_bounds(field: str, value: int) -> None:
    data = example("JobSpec")
    data["budget"][field] = value
    with pytest.raises(ValidationError):
        JobSpec.model_validate_json(json.dumps(data))


def test_budget_accepts_schema_ceilings() -> None:
    assert (
        JobBudget(
            timeout_seconds=86_400,
            memory_mb=262_144,
            max_provider_calls=1_000,
            max_tokens=10_000_000,
        ).max_tokens
        == 10_000_000
    )


@pytest.mark.parametrize(
    "model, data",
    [
        (Manifest, {"path": "a" * 4097}),
        (RunnerCapabilities, {"backend": "a" * 4097, "targets": []}),
        (
            CommandPlan,
            {"install": [["a" * 4097]], "test": [["test"]], "test_status": "declared"},
        ),
    ],
)
def test_interface_strings_are_bounded(
    model: type[ContractModel], data: dict[str, object]
) -> None:
    with pytest.raises(ValidationError, match="4096 characters"):
        model.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    "failure",
    [
        "GoVersionTooOld",
        "JavaVersionTooOld",
        "ConanInvalidPackage",
        "FutureAdapterFailure",
    ],
)
def test_failure_classes_are_open_strings(failure: str) -> None:
    data = example("ExecutionResult")
    data.update(state="failure", exit_code=None, failure_class=failure)
    result = ExecutionResult.model_validate_json(json.dumps(data))
    assert result.failure_class == failure


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "unavailable", "failure_class": "Outage", "exit_code": None},
        {"state": "cancelled", "failure_class": "Outage"},
        {"state": "failure", "exit_code": 0, "failure_class": None},
        {"state": "success", "tests": [{"name": "failed", "passed": False}]},
        {"state": "success", "requested_execution": "emulated"},
        {"state": "success", "logs": " "},
    ],
)
def test_execution_rejects_inconsistent_results(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ExecutionResult.model_validate_json(
            json.dumps({**example("ExecutionResult"), **changes})
        )


@pytest.mark.parametrize("exit_code", [None, 137, 143])
def test_cancelled_result_accepts_null_or_nonzero_exit_code(
    exit_code: int | None,
) -> None:
    data = example("ExecutionResult")
    data.update(state="cancelled", exit_code=exit_code)
    assert ExecutionResult.model_validate_json(json.dumps(data)).exit_code == exit_code


def test_verified_repair_accepts_concrete_support_with_a_wildcard_request() -> None:
    data = example("RepairResult")
    result = RepairResult.model_validate_json(json.dumps(data))
    assert result.verified
    assert result.job.target.abi == "any"
    assert result.execution.environment is not None
    assert (
        result.evidence[0].target.abi
        == result.execution.environment.observed.abi
        == "glibc"
    )


@pytest.mark.parametrize(
    "target_changes",
    [{}, dict.fromkeys(("os", "cpu", "runtime", "abi"), "any")],
    ids=["observed-target", "all-any"],
)
def test_matching_contradiction_blocks_verification(
    target_changes: dict[str, str],
) -> None:
    data = example("RepairResult")
    support = data["evidence"][0]
    data["evidence"].insert(
        0,
        {
            **support,
            "verdict": "contradicts",
            "target": {**support["target"], **target_changes},
        },
    )
    with pytest.raises(ValidationError, match="Evidence contradicts the repair"):
        RepairResult.model_validate_json(json.dumps(data))
    data["verified"] = False
    assert not RepairResult.model_validate_json(json.dumps(data)).verified


@pytest.mark.parametrize(
    "verdict,target_changes",
    [
        ("contradicts", {"abi": "musl"}),
        ("contradicts", {"cpu": "amd64"}),
        ("contradicts", {"os": "windows"}),
        ("contradicts", {"runtime": "go1.23 linux/arm64"}),
        ("inconclusive", {}),
    ],
    ids=["other-abi", "other-cpu", "other-os", "other-runtime", "inconclusive"],
)
def test_nonblocking_evidence_still_allows_verification(
    verdict: str, target_changes: dict[str, str]
) -> None:
    data = example("RepairResult")
    support = data["evidence"][0]
    data["evidence"].append(
        {
            **support,
            "verdict": verdict,
            "target": {**support["target"], **target_changes},
        }
    )
    assert RepairResult.model_validate_json(json.dumps(data)).verified


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"abi": "musl"}, "matching the observed and requested targets"),
        ({"cpu": "any"}, "matching the observed and requested targets"),
        (
            dict.fromkeys(("os", "cpu", "runtime", "abi"), "any"),
            "any for every target field",
        ),
    ],
)
def test_verified_repair_requires_support_within_both_targets(
    overrides: dict[str, str], match: str
) -> None:
    data = example("RepairResult")
    data["evidence"][0]["target"].update(overrides)
    with pytest.raises(ValidationError, match=match):
        RepairResult.model_validate_json(json.dumps(data))


@pytest.mark.parametrize("rule", ["credential-auth-header", "credential-key"])
def test_credential_examples_match_only_after_json_decoding(rule: str) -> None:
    source = (EXAMPLES / f"JobSpec.invalid.{rule}.json").read_text(encoding="utf-8")
    assert not contains_credentials(source)
    assert contains_credentials(json.loads(source)["input"])


@pytest.mark.parametrize(
    "problem", ["input_sha256", "source_tree_sha256", "checks", "evidence", "edit"]
)
def test_verified_repair_checks_traceability_and_evidence(problem: str) -> None:
    data = example("RepairResult")
    if problem.endswith("sha256"):
        data["execution"][problem] = "f" * 64
    elif problem == "checks":
        data["validation"]["tests"] = []
    elif problem == "evidence":
        data["evidence"] = []
    else:
        data["candidate"]["edits"][0]["path"] = "../outside"
    with pytest.raises(ValidationError):
        RepairResult.model_validate_json(json.dumps(data))


def test_complete_state_transition_table() -> None:
    expected = json.loads((SCHEMAS / "transitions.json").read_bytes())
    assert list(JobState) == [
        "queued",
        "running",
        "success",
        "failure",
        "unavailable",
        "cancelled",
    ]
    assert TRANSITIONS == {state: tuple(expected[state]) for state in JobState}
    assert set(expected) == set(JobState)
    for start in JobState:
        assert {end for end in JobState if can_transition(start, end)} == set(
            expected[start]
        )


def test_edit_operations_and_size_limits() -> None:
    digest = "a" * 64
    delete = ManifestEdit(path="go.mod", op="delete", before_sha256=digest)
    assert "replacement" not in delete.model_dump()
    assert ManifestEdit.model_validate_json(delete.model_dump_json()) == delete
    with pytest.raises(ValidationError):
        ManifestEdit(path="go.mod", op="delete", before_sha256=digest, replacement=None)
    with pytest.raises(ValidationError):
        ManifestEdit(
            path="go.mod", op="create", before_sha256=None, replacement="a" * 1_048_577
        )
    assert (
        ManifestEdit(
            path="go.mod", op="create", before_sha256=None, replacement=""
        ).replacement
        == ""
    )
    for field in ("logs", "diff"):
        with pytest.raises(ValidationError):
            ExecutionResult.model_validate_json(
                json.dumps({**example("ExecutionResult"), field: "a" * 1_048_577})
            )


@pytest.mark.parametrize("field", ["install", "build", "test"])
def test_commands_are_argument_vectors(field: str) -> None:
    data = example("CommandPlan")
    data[field] = ["echo shell string"]
    with pytest.raises(ValidationError, match="Input should be a valid array"):
        CommandPlan.model_validate_json(json.dumps(data))


def test_no_detected_tests_cannot_verify_repair_without_checks() -> None:
    plan = CommandPlan.model_validate_json(
        (EXAMPLES / "CommandPlan.valid.none-detected.json").read_bytes()
    )
    assert not plan.test
    repair = example("RepairResult")
    repair["validation"] = {"passed": True, "tests": []}
    with pytest.raises(
        ValidationError, match="passing validation with at least one check"
    ):
        RepairResult.model_validate_json(json.dumps(repair))


def test_status_uses_utc() -> None:
    status = {
        "job_id": "job",
        "state": "running",
        "progress_events": 3,
        "updated_utc": "2026-12-16T00:00:00Z",
    }
    assert JobStatus.model_validate_json(json.dumps(status)).progress_events == 3
    with pytest.raises(ValidationError):
        JobStatus.model_validate_json(
            json.dumps({**status, "updated_utc": "2026-12-16T00:00:00+01:00"})
        )
