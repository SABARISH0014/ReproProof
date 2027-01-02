"""The live script for npm, without Docker."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from reproproof.adapters.node import NodeAdapter
from reproproof.cases import CaseSpec
from reproproof.contracts import JobState
from reproproof.environment import CommandResult
from reproproof.node_runtime import read_install_check
from reproproof.npm_run import NpmRun
from reproproof.repair import Attempt
from reproproof.targets import resolve_node_target
from scripts.run_npm_live import (
    CASES,
    TRIES,
    FailureClass,
    as_expected,
    baseline_expected,
    main,
    outcome,
    write_correct_project,
    write_project,
)

TARGET, _ = resolve_node_target("linux/arm64")


def lost(argv: Sequence[str], *, timeout: float, output_limit: int) -> CommandResult:
    return CommandResult(1, b"", b"failed to connect to the docker API at npipe")


def options(output: Path) -> list[str]:
    return ["--platform", "linux/arm64", "--output", str(output)]


def test_without_docker_nothing_is_written(tmp_path: Path) -> None:
    output = tmp_path / "record.json"
    assert main(options(output), execute=lost, probe=lost, left=list) == 2
    assert not output.exists()


def test_an_old_record_is_never_replaced(tmp_path: Path) -> None:
    output = tmp_path / "record.json"
    output.write_text("old")
    with pytest.raises(SystemExit):
        main(options(output), execute=lost, probe=lost, left=list)
    assert output.read_text() == "old"


@pytest.mark.parametrize(
    "path", sorted(CASES.glob("npm-*/case.json")), ids=lambda path: path.parent.name
)
def test_a_baseline_must_end_for_the_right_reason(path: Path) -> None:
    spec = CaseSpec.model_validate_json(path.read_bytes())
    locked = (path.parent / "project" / "package-lock.json").exists()
    expected = baseline_expected(spec, locked)
    install = {"state": "failure", "step": "install", "rule": "npm.bad-platform"}
    rows: dict[str, dict[str, object]] = {
        "EBADPLATFORM": install | {"failure_class": None},
        "another install error": install
        | {"rule": "npm.no-version", "failure_class": None},
        **{
            name: {
                "state": "failure",
                "step": "oracle",
                "rule": "validation.oracle",
                "failure_class": name,
            }
            for name in ("NativeBindingMissing", "AppFailure")
        },
        # A lost network must not count as the expected end of a case.
        "outage": {"state": "unavailable", "step": "install"},
        "no lockfile": {
            "state": "unavailable",
            "step": "install",
            "needs_lockfile": True,
        },
        "None": {
            "state": "success",
            "validation": "supplied-oracle",
            "test": "not declared",
        },
    }
    good = [
        name
        for name, got in rows.items()
        if as_expected(
            {"validation": "", "test": "", "step": "", "needs_lockfile": False} | got,
            expected,
        )
    ]
    wanted = str(spec.expected_failure_class)
    if wanted == "NativeBindingMissing":
        assert baseline_expected(spec, True)["failure_class"] == wanted
        wanted = wanted if locked else "no lockfile"
    assert good == [wanted]


@pytest.mark.parametrize(
    ("found", "expected"),
    [({"missing": 1}, True), ({"missing": 1, "network": 1}, False), ({}, False)],
)
def test_only_a_missing_lockfile_ends_a_baseline_as_expected(
    found: dict[str, int], expected: bool
) -> None:
    """The real messages of the check, also after a network that was partly lost."""
    kinds = ("network", "unclear", "missing", "lost")
    answer: dict[str, object] = {f"{kind}Count": found.get(kind, 0) for kind in kinds}
    data = json.dumps(answer | {kind: ["x"] for kind in found}).encode()
    reason = read_install_check(CommandResult(0, data)) or "The step took too long"
    run = NpmRun(
        Attempt("baseline", JobState.UNAVAILABLE, "install", None, reason), "not run"
    )
    case = CASES / "npm-lightningcss-ppc64le-unrepairable" / "case.json"
    spec = CaseSpec.model_validate_json(case.read_bytes())
    wanted = baseline_expected(spec, locked=False)
    assert as_expected(outcome(run, None), wanted) is expected


@pytest.mark.parametrize(
    ("text", "name"),
    [
        (b"x\nREPROPROOF_FAILURE_CLASS=AppFailure\n", "AppFailure"),
        (b"nothing", None),
        (b"REPROPROOF_FAILURE_CLASS=A\nREPROPROOF_FAILURE_CLASS=B\n", None),
    ],
)
def test_the_failure_that_an_oracle_names(text: bytes, name: str | None) -> None:
    def answer(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        return CommandResult(1, text)

    seen = FailureClass(answer)
    seen(("docker", "exec", "x", "npm", "ci"), timeout=1, output_limit=1)
    assert seen.name is None
    seen(
        ("docker", "exec", "x", "node", "/work/y/oracle.js"), timeout=1, output_limit=1
    )
    assert seen.name == name


def test_the_adapter_accepts_every_made_up_project(tmp_path: Path) -> None:
    for number, item in enumerate(TRIES):
        folder = tmp_path / str(number)
        write_project(folder, item)
        plan = NodeAdapter().commands(folder, TARGET)
        assert (plan.install == (("npm", "ci"),)) is item.locked
        data = json.loads((folder / "package.json").read_bytes())
        declared = item.expected.get("test") != "not declared"
        assert (plan.test_status == "declared") is declared, data
    write_correct_project(tmp_path / "correct")
    plan = NodeAdapter().commands(tmp_path / "correct", TARGET)
    assert plan.install == (("npm", "ci"),) and plan.test_status == "none_detected"
