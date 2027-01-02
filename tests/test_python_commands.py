"""Python jobs give Docker exactly the commands of before the npm adapter.

`tests/fixtures/python_commands.json` was recorded on `main` at a3982b7, before any code
of the npm adapter existed. It must not be recorded again to make a test pass.
"""

import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from test_repair import (
    FAILED,
    IMAGE,
    MANIFEST,
    OBSERVATION,
    TARGET,
    FakeDocker,
    FakeIndex,
    supplied_oracle,
)

from reproproof.contracts import TargetSpec
from reproproof.environment import CommandResult
from reproproof.fixed_versions import FixedVersions, SavedIndex
from reproproof.repair import repair_project
from reproproof.search_loop import DEFAULT_LIMITS

RECORD = Path(__file__).parent / "fixtures" / "python_commands.json"
PASSED = CommandResult(0)
OLD_TEXT = b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock."
NEW_TEXT = b"failed to connect to the docker API at npipe:////./pipe/docker_engine"
TCP_TEXT = b'error during connect: Get "http://127.0.0.1:1/v1.57/containers/x/json"'
PPC64LE = {
    **OBSERVATION,
    "machine": "ppc64le",
    "soabi": "cpython-312-powerpc64le-linux-gnu",
    "platform_tags": ["linux_ppc64le"],
}
Answer = Callable[[tuple[str, ...]], CommandResult | None]


class Recorder(FakeDocker):
    """A fake Docker in which one command can get another answer."""

    def __init__(self, passing: str | None, answer: Answer | None, **options: object):
        super().__init__(passing, **options)  # type: ignore[arg-type]
        self.answer = answer

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
        changed = self.answer(tuple(argv)) if self.answer is not None else None
        return result if changed is None else changed


def answer(word: str, result: CommandResult) -> Answer:
    return lambda argv: result if word in argv else None


def text(code: int, stderr: bytes) -> CommandResult:
    return CommandResult(code, stderr=stderr)


# The version that passes, the answer to one command, and options of the job.
JOBS: dict[str, tuple[str | None, Answer | None, dict[str, object]]] = {
    "compatible": (None, None, {"baseline": PASSED}),
    "repair without tests": ("2.2", None, {}),
    "repair with tests": ("2.2", None, {"tests": True}),
    "repair with oracle": ("2.1", None, {"oracle": [PASSED] * 2}),
    "search with oracle": ("2.1", None, {"oracle": [PASSED] * 2, "search": True}),
    "search without oracle": ("2.2", None, {"search": True}),
    "upper limits": ("2.1", None, {"oracle": [PASSED] * 2, "fixed": True}),
    "source builds": ("2.1", None, {"policy": "allow-source"}),
    "emulated": ("2.1", None, {"cpu": "ppc64le"}),
    "nothing passes": (None, None, {}),
    "oracle rejects the baseline": (
        None,
        None,
        {"baseline": PASSED, "oracle": [FAILED]},
    ),
    "oracle rejects the candidate": ("2.1", None, {"oracle": [FAILED]}),
    "oracle has no network": (
        None,
        None,
        {"baseline": PASSED, "oracle": [CommandResult(75, b"INFRASTRUCTURE_ERROR\n")]},
    ),
    "a start is lost": (None, answer("--detach", text(125, OLD_TEXT)), {}),
    "an install is lost, old text": (None, answer("pip", text(1, OLD_TEXT)), {}),
    # Known errors of today. A branch of its own corrects them before Day 52.
    "an install is lost, new text": (None, answer("pip", text(1, NEW_TEXT)), {}),
    "an install is lost, TCP text": (None, answer("pip", text(1, TCP_TEXT)), {}),
    "a test ends with 126": (
        None,
        answer("pytest", text(126, b"denied")),
        {"baseline": PASSED, "tests": True},
    ),
    "a test ends with 127": (
        None,
        answer("pytest", text(127, b"not found")),
        {"baseline": PASSED, "tests": True},
    ),
    "a test fails": (
        None,
        answer("pytest", text(1, b"1 failed")),
        {"baseline": PASSED, "tests": True},
    ),
    "a step takes too long": (
        None,
        answer("pip", CommandResult(None, interruption="timeout")),
        {},
    ),
    "a cleanup fails": (None, answer("rm", text(1, b"busy")), {"baseline": PASSED}),
}


def observe(name: str, folder: Path) -> dict[str, object]:
    passing, changed, options = JOBS[name]
    source = folder / "source"
    source.mkdir(parents=True)
    (source / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    if options.get("tests"):
        (source / "pytest.ini").touch()
    emulated = options.get("cpu") == "ppc64le"
    oracle = options.get("oracle", ())
    assert isinstance(oracle, Sequence)
    docker = Recorder(
        passing,
        changed,
        baseline=options.get("baseline", FAILED),
        observation=PPC64LE if emulated else OBSERVATION,
        oracle_results=oracle,
    )
    index = FakeIndex()
    fixed = (
        FixedVersions(
            b"sample-widget<2.3\n",
            "0" * 64,
            SavedIndex({"sample-widget": index.releases("sample-widget")}),
            {},
        )
        if options.get("fixed")
        else None
    )
    target: TargetSpec = (
        TARGET.model_copy(update={"cpu": "ppc64le"}) if emulated else TARGET
    )
    report = repair_project(
        source,
        target,
        IMAGE,
        (MANIFEST,),
        folder / "output",
        executor=docker,
        index=index,
        clock=lambda: 0.0,
        install_policy=(
            "allow-source" if options.get("policy") == "allow-source" else "wheel-only"
        ),
        supplied_validation=supplied_oracle() if oracle else None,
        search=replace(DEFAULT_LIMITS) if options.get("search") else None,
        fixed=fixed,
    )
    assert not docker.containers
    return {
        "commands": [
            [plain(list(argv)), timeout, limit] for argv, timeout, limit in docker.calls
        ],
        "outcome": report.outcome,
        "reason": report.reason,
        "verified": report.result.verified,
        "validation": report.validation_mode,
        "method": report.method,
        "attempts": [
            [
                item.label,
                item.state.value,
                item.step,
                item.exit_code,
                item.logs,
                item.interruption,
                item.startup_failed,
                item.classification and item.classification.rule_id,
            ]
            for item in report.attempts
        ],
    }


def plain(argv: list[str]) -> list[str]:
    """Replace what differs between two runs or two computers."""
    for option, value in (("--user", "USER"),):
        # In `pip install` this option has no value.
        if "--detach" in argv:
            argv[argv.index(option) + 1] = value
    return [
        re.sub(
            r"\.reproproof-oracle-\w+",
            "ORACLE",
            re.sub(
                r"type=bind,source=.*?,target",
                "type=bind,source=FOLDER,target",
                re.sub(r"(reproproof-[a-z]+-)[0-9a-f]{32}", r"\1NAME", arg),
            ),
        )
        for arg in argv
    ]


@pytest.mark.parametrize("name", JOBS)
def test_python_jobs_are_as_before(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fine clock, as on Linux and macOS, would turn 60.0 seconds into 59.9999996.
    monkeypatch.setattr("reproproof.execution.monotonic", lambda: 0.0)
    recorded = json.loads(RECORD.read_bytes())
    assert json.loads(json.dumps(observe(name, tmp_path))) == recorded[name]


def test_every_recorded_job_is_compared() -> None:
    assert json.loads(RECORD.read_bytes()).keys() == JOBS.keys()


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as temporary:
        jobs = {
            name: observe(name, Path(temporary) / str(number))
            for number, name in enumerate(JOBS)
        }
    # Only for a new file, so that no record is replaced by mistake.
    with open(sys.argv[1], "x", encoding="utf-8", newline="\n") as stream:
        json.dump(jobs, stream, indent=1)
        stream.write("\n")
