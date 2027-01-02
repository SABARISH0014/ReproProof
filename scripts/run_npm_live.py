"""Try the npm adapter with real Node containers. Only the user runs this.

    python scripts/run_npm_live.py --platform linux/arm64 --output <new file>.json

It uses small made-up projects and packages from the public npm registry. It needs the
pinned Node and Python images on this computer and never loads them. It sends nothing to an AI. The
record holds no paths, no names of containers and no output of npm.
"""

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof.acquisition import acquire_local
from reproproof.cases import CaseSpec
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import Step, project_container, step_subprocess_executor
from reproproof.node_runtime import NO_LOCKFILE, NODE
from reproproof.npm_run import NpmRun, run_npm_project
from reproproof.repair import SuppliedValidation
from reproproof.targets import resolve_node_target, resolve_python_target

CASES = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
FAILURE_CLASS = re.compile(rb"^REPROPROOF_FAILURE_CLASS=([A-Za-z]+)\r?$", re.MULTILINE)
STEP_SECONDS = {"native": 60.0, "emulated": 120.0}
NAME, VERSION = "is-number", "7.0.0"
HASH = "sha512-41Cifkg6e8TylSpdtTpeLVMqvSBEVzTttHvERD741+pnZ8ANv0004MRL43QKPDlK9cGvNp6NZWZUBlbGXYxxng=="
ENTRY = {
    "version": VERSION,
    "resolved": f"https://registry.npmjs.org/{NAME}/-/{NAME}-{VERSION}.tgz",
    "integrity": HASH,
}
REGISTRY = "https://registry.npmjs.org/"
SEMVER: tuple[tuple[str, str, str, dict[str, object]], ...] = (
    (
        "semver",
        "7.6.0",
        "sha512-EnwXhrlwXMk9gKu5/flx5sv/an57AkRplG3hTK68W7FRDN+k+OWBj65M7719OkA82XLBxrcX0KSHj+X5COhOVg==",
        {"dependencies": {"lru-cache": "^6.0.0"}},
    ),
    (
        "lru-cache",
        "6.0.0",
        "sha512-Jo6dJ04CmSjuznwJSS3pUeWmd/H0ffTlkXXgwZi+eq1UCmqQwCh+eLsYOYCwY991i2Fah4h1BEMCx4qThGbsiA==",
        {"dependencies": {"yallist": "^4.0.0"}},
    ),
    (
        "yallist",
        "4.0.0",
        "sha512-3wdGidZyq5PB084XLES5TpOSRA3wjXAlIWMhum2kRcv/41Sn2emQ0dycQW4uZXLejwKvg6EsvbdlVL+FYEct7A==",
        {},
    ),
)
# This version does not exist, so npm cannot load it and says nothing.
ABSENT = {
    "version": "9.9.9",
    "resolved": "https://registry.npmjs.org/is-odd/-/is-odd-9.9.9.tgz",
    "integrity": HASH,
    "optional": True,
}
# This package fits only macOS, so npm leaves it out here for a good reason.
OTHER_SYSTEM = {
    "version": "2.3.3",
    "resolved": "https://registry.npmjs.org/fsevents/-/fsevents-2.3.3.tgz",
    "integrity": "sha512-5xoDfX+fL7faATnagmWPpbFtwh/R77WmMMqqHGS65C3vvB0YHrgF+B1YmZ3441tMj5n63k0212XNoJwzlhffQw==",
    "optional": True,
    "os": ["darwin"],
}
CHECK = f"if (!require('{NAME}')(42)) process.exit(1);"
NET = "fetch('https://registry.npmjs.org/').then(() => process.exit({0}), () => process.exit({1}))"
FILES = {
    "check.js": CHECK,
    "offline.js": NET.format(1, 0),
    "online.js": CHECK + NET.format(0, 1),
    # Shows whether a script ran that must not run.
    "never.js": "require('fs').writeFileSync('ran.txt', 'x'); process.exit(1);",
    "clean.js": CHECK + "if (require('fs').existsSync('ran.txt')) process.exit(1);",
}
NEVER = {
    name: "node never.js"
    for name in [
        "preinstall",
        "install",
        "postinstall",
        "prepare",
        "prebuild",
        "postbuild",
        "pretest",
        "posttest",
    ]
}
# Installs the packages itself, and refuses a project that holds anything else.
ORACLE = b"""
const { spawnSync } = require("node:child_process");
const { existsSync } = require("node:fs");
if (["node_modules", "built.txt", "ran.txt"].some((name) => existsSync(name))) process.exit(2);
const npm = spawnSync("npm", ["ci", "--ignore-scripts"], { encoding: "utf8" });
if (npm.status !== 0) { console.log("INFRASTRUCTURE_ERROR"); process.exit(75); }
process.exit(spawnSync(process.execPath, ["check.js"]).status);
"""


@dataclass(frozen=True)
class Try:
    name: str
    scripts: dict[str, str]
    expected: dict[str, object]
    dependencies: dict[str, str] | None = None
    locked: bool = True
    absent: bool = False
    other_system: bool = False
    oracle: bool = False
    offline: bool = False


PASSED, FAILED, OUTAGE = "success", "failure", "unavailable"
TRIES = (
    Try(
        "correct project with build, test and oracle",
        {
            **NEVER,
            "build": "node offline.js && echo x > built.txt",
            "test": "node online.js && node clean.js",
        },
        {"state": PASSED, "test": "passed", "validation": "supplied-oracle"},
        oracle=True,
    ),
    Try(
        "no lockfile, and npm's default text instead of a test",
        {"test": 'echo "Error: no test specified" && exit 1'},
        {"state": PASSED, "test": "not declared", "validation": "install-only"},
        locked=False,
    ),
    Try(
        "no lockfile, and every package is there",
        {"test": "node check.js"},
        {"state": PASSED, "test": "passed", "validation": "declared-tests"},
        locked=False,
    ),
    Try(
        "no lockfile, and an optional package for another system",
        {"test": "node -e \"require('chokidar')\""},
        {
            "state": OUTAGE,
            "step": "install",
            "test": "not run",
            "needs_lockfile": True,
        },
        dependencies={"chokidar": "3.6.0"},
        locked=False,
    ),
    Try(
        "lockfile, and an optional package for another system",
        {"test": "node check.js"},
        {"state": PASSED, "test": "passed", "validation": "declared-tests"},
        other_system=True,
    ),
    Try(
        "failing test",
        {"test": "node -e 'process.exit(3)'"},
        {"state": FAILED, "test": "failed", "exit_code": 3},
    ),
    Try(
        "missing test tool, exit code 127",
        {"test": "no-such-tool"},
        {"state": FAILED, "test": "failed", "exit_code": 127},
    ),
    Try(
        "test that may not be run, exit code 126",
        {"test": "./node_modules"},
        {"state": FAILED, "test": "failed", "exit_code": 126},
    ),
    Try(
        "no network",
        {"test": "node check.js"},
        {"state": OUTAGE, "step": "install", "test": "not run"},
        offline=True,
    ),
    Try(
        "no network and no lockfile",
        {"test": "node check.js"},
        {"state": OUTAGE, "step": "install", "test": "not run"},
        locked=False,
        offline=True,
    ),
    Try(
        "optional package that npm leaves out silently",
        {"test": "node check.js"},
        {"state": OUTAGE, "step": "install", "test": "not run"},
        absent=True,
    ),
    Try(
        "package for another system",
        {"test": "node check.js"},
        {"state": FAILED, "step": "install", "rule": "npm.bad-platform"},
        dependencies={"fsevents": "2.3.3"},
        locked=False,
    ),
    Try(
        "version that does not exist",
        {"test": "node check.js"},
        {"state": FAILED, "step": "install", "rule": "npm.no-version"},
        dependencies={NAME: "7.999.0"},
        locked=False,
    ),
)


def write_project(folder: Path, item: Try) -> None:
    wanted = item.dependencies or {NAME: VERSION}
    optional = {"is-odd": "9.9.9"} if item.absent else {}
    if item.other_system:
        optional["fsevents"] = "2.3.3"
    root: dict[str, object] = {
        "name": "made-up-project",
        "version": "1.0.0",
        "dependencies": wanted,
        **({"optionalDependencies": optional} if optional else {}),
    }
    files = dict(FILES)
    files["package.json"] = json.dumps({**root, "scripts": item.scripts}, indent=2)
    if item.locked:
        packages = {"": root, f"node_modules/{NAME}": ENTRY}
        if item.absent:
            packages["node_modules/is-odd"] = ABSENT
        if item.other_system:
            packages["node_modules/fsevents"] = OTHER_SYSTEM
        files["package-lock.json"] = json.dumps(
            {
                "name": "made-up-project",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": packages,
            },
            indent=2,
        )
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text + "\n", encoding="utf-8", newline="\n")


def entry(name: str, version: str, integrity: str, **more: object) -> dict[str, object]:
    return {
        "version": version,
        "resolved": f"{REGISTRY}{name}/-/{name}-{version}.tgz",
        "integrity": integrity,
        **more,
    }


def write_correct_project(folder: Path) -> None:
    """A made-up project for the oracle of a golden case. It is no repair of it."""
    root = {
        "name": "made-up-project",
        "version": "1.0.0",
        "dependencies": {"semver": "7.6.0"},
    }
    packages = {"": root} | {
        f"node_modules/{name}": entry(name, version, integrity, **more)
        for name, version, integrity, more in SEMVER
    }
    lock = {**root, "lockfileVersion": 3, "requires": True, "packages": packages}
    del lock["dependencies"]
    app = "if (require('semver').major('42.0.0') === 42) console.log('42');"
    folder.mkdir()
    for name, text in {
        "package.json": json.dumps(root, indent=2),
        "package-lock.json": json.dumps(lock, indent=2),
        "app.js": app,
    }.items():
        (folder / name).write_text(text + "\n", encoding="utf-8", newline="\n")


def python_steps(folder: Path, platform: str, execute: CommandExecutor) -> list[str]:
    """Run a made-up Python project as before, and return what every step did."""
    target, image = resolve_python_target(platform)
    folder.mkdir()
    (folder / "requirements.txt").write_text("six==1.17.0\n")
    (folder / "check.py").write_text(
        "import sys, six\n"
        "from urllib.request import urlopen\n"
        "try:\n    urlopen('https://pypi.org/simple/six/', timeout=20)\n    online = True\n"
        "except OSError:\n    online = False\n"
        "sys.exit(online != (sys.argv[1] == 'online'))\n"
    )
    pip = ("python", "-m", "pip", "install", "-r", "requirements.txt")
    steps: tuple[tuple[Step, tuple[str, ...]], ...] = (
        ("install", pip),
        ("build", ("python", "check.py", "offline")),
        ("test", ("python", "check.py", "online")),
    )
    copy = acquire_local(folder)
    try:
        with project_container(
            execute, image, target, copy, timeout=60, lifetime=400
        ) as container:
            return [
                f"{step} {container.run_step(step, command, timeout=120).exit_code}"
                for step, command in steps
            ]
    finally:
        copy.cleanup()


def without_network(execute: CommandExecutor) -> CommandExecutor:
    """Start every container as usual, and take its network away at once."""

    def run(argv: Sequence[str], *, timeout: float, output_limit: int) -> CommandResult:
        result = execute(argv, timeout=timeout, output_limit=output_limit)
        if "--detach" in argv and result.exit_code == 0:
            name = argv[argv.index("--name") + 1]
            execute(
                ("docker", "network", "disconnect", "bridge", name),
                timeout=timeout,
                output_limit=output_limit,
            )
        return result

    return run


def containers() -> list[str]:
    """The names of our containers that exist now."""
    result = subprocess.run(
        ["docker", "ps", "--all", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [name for name in result.stdout.split() if name.startswith("reproproof-")]


def case_validation(case: str) -> SuppliedValidation:
    folder = CASES / case
    spec = CaseSpec.model_validate_json((folder / "case.json").read_bytes())
    return SuppliedValidation(
        (tuple(spec.oracle.command),),
        spec.oracle.expected_exit_status,
        tuple((name, (folder / name).read_bytes()) for name in spec.oracle.files),
    )


def baseline_expected(spec: CaseSpec, locked: bool) -> dict[str, object]:
    """What the unchanged project of a case must do, with the reason of a failure."""
    if spec.outcome_class == "compatible":
        return {
            "state": PASSED,
            "validation": "supplied-oracle",
            "test": "not declared",
        }
    if spec.expected_failure_class == "EBADPLATFORM":
        return {"state": FAILED, "step": "install", "rule": "npm.bad-platform"}
    if spec.expected_failure_class == "NativeBindingMissing" and not locked:
        # npm leaves out the binding. Without a lockfile the reason is not known, so the
        # product stops before the oracle that proves it (decisions.md, Day 32, part 2).
        return {"state": OUTAGE, "step": "install", "needs_lockfile": True}
    return {
        "state": FAILED,
        "step": "oracle",
        "failure_class": spec.expected_failure_class,
    }


def outcome(run: NpmRun, failure_class: str | None) -> dict[str, object]:
    attempt = run.attempt
    return {
        "state": attempt.state.value,
        "step": attempt.step,
        "exit_code": attempt.exit_code,
        "rule": attempt.classification and attempt.classification.rule_id,
        "failure_class": failure_class,
        # Another outage does not ask for a lockfile.
        "needs_lockfile": NO_LOCKFILE in attempt.logs,
        "test": run.test,
        "validation": run.validation,
    }


def as_expected(got: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    return all(got[key] == value for key, value in expected.items())


class FailureClass:
    """Remember which failure an oracle named. A run itself does not keep its output."""

    def __init__(self, execute: CommandExecutor) -> None:
        self.execute = execute
        self.name: str | None = None

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        result = self.execute(argv, timeout=timeout, output_limit=output_limit)
        if argv[1] == "exec" and argv[-1].endswith("/oracle.js"):
            names = FAILURE_CLASS.findall(result.stdout)
            self.name = names[0].decode() if len(names) == 1 else None
        return result


def main(
    argv: Sequence[str] | None = None,
    *,
    execute: CommandExecutor = step_subprocess_executor,
    probe: CommandExecutor = subprocess_executor,
    left: Callable[[], list[str]] = containers,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--platform", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    target, image = resolve_node_target(args.platform)
    if args.output.exists():
        parser.error("The output file already exists")
    before = set(left())
    try:
        profile = probe_target(probe, image, target, NODE)
    except ProbeUnavailable as error:
        print(f"The Node container is not available: {error}", file=sys.stderr)
        return 2
    confirmed = (
        target.accepts(profile.observed)
        and profile.execution != "unknown"
        and all(item.verdict == "supports" for item in profile.provenance)
    )
    print(f"probe: {profile.observed.model_dump()} {profile.execution}")
    timeout = STEP_SECONDS.get(profile.execution, 60.0)
    rows: list[dict[str, object]] = []

    def one(
        name: str,
        source: Path,
        expected: dict[str, object],
        validation: SuppliedValidation | None,
        offline: bool,
    ) -> None:
        started = monotonic()
        copy = acquire_local(source)
        seen = FailureClass(execute)
        try:
            run: NpmRun = run_npm_project(
                name,
                copy.workspace,
                target,
                image,
                executor=without_network(seen) if offline else seen,
                timeout=timeout,
                remaining=lambda: 600 - (monotonic() - started),
                validation=validation,
            )
        finally:
            copy.cleanup()
        attempt = run.attempt
        got = outcome(run, seen.name)
        ok = as_expected(got, expected)
        rows.append(
            {
                "name": name,
                "as_expected": ok,
                **got,
                "seconds": round(monotonic() - started, 1),
            }
        )
        print(f"{'ok   ' if ok else 'WRONG'} {name}: {got}")
        if not ok:
            print(f"      {attempt.logs}")

    # The golden cases of this platform, with their own unchanged oracles.
    cases = [
        spec
        for path in sorted(CASES.glob("npm-*/case.json"))
        if (spec := CaseSpec.model_validate_json(path.read_bytes())).target.label
        == args.platform
    ]
    with TemporaryDirectory(prefix="reproproof-npm-live-") as folder:
        for number, item in enumerate(TRIES):
            source = Path(folder) / str(number)
            write_project(source, item)
            validation = (
                SuppliedValidation(
                    (("node", "{oracle}/oracle.js"),), 0, (("oracle.js", ORACLE),)
                )
                if item.oracle
                else None
            )
            one(item.name, source, item.expected, validation, item.offline)
        # Only an oracle that installs a lockfile fits this project.
        for spec in cases:
            if (CASES / spec.id / "project" / "package-lock.json").exists():
                source = Path(folder) / spec.id
                write_correct_project(source)
                one(
                    f"made-up correct project with the oracle of {spec.id}",
                    source,
                    {"state": PASSED, "validation": "supplied-oracle"},
                    case_validation(spec.id),
                    False,
                )
        started = monotonic()
        steps = python_steps(Path(folder) / "python", args.platform, execute)
        good_python = steps == ["install 0", "build 0", "test 0"]
        rows.append(
            {
                "name": "Python project",
                "as_expected": good_python,
                "steps": steps,
                "seconds": round(monotonic() - started, 1),
            }
        )
        print(f"{'ok   ' if good_python else 'WRONG'} Python project: {steps}")
    for spec in cases:
        one(
            f"baseline of {spec.id}",
            CASES / spec.id / "project",
            baseline_expected(
                spec, (CASES / spec.id / "project" / "package-lock.json").exists()
            ),
            case_validation(spec.id),
            False,
        )
    remaining = sorted(set(left()) - before)
    good = confirmed and not remaining and all(row["as_expected"] for row in rows)
    record = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "platform": args.platform,
        "image": image,
        "observed": profile.observed.model_dump(),
        "execution": profile.execution,
        "tries": rows,
        "containers_left": len(remaining),
        "passed": good,
    }
    args.output.write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"containers left: {len(remaining)}")
    print("PASSED" if good else "FAILED")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
