"""Clean npm runs without Docker and without a network.

`LocalDocker` runs the real commands of a container on this computer: our own shell
script, our install check and the oracle. Only Docker and npm are replaced.
"""

import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from reproproof.adapters.node import NodeAdapter
from reproproof.contracts import ManifestEdit, RepairCandidate
from reproproof.environment import (
    CommandResult,
    ProbeUnavailable,
    probe_target,
)
from reproproof.execution import (
    STEP_OUTPUT_LIMIT,
    WORKDIR,
    step_subprocess_executor,
)
from reproproof.node_runtime import (
    INSTALL_CHECK,
    LOGS,
    NODE,
    NODE_CONTAINER,
    NPM_FOLDER,
    NPM_SETTINGS,
    PROVEN_STEP,
    REGISTRY,
    read_install_check,
)
from reproproof.npm_run import NpmRun, run_npm_project
from reproproof.repair import SuppliedValidation, oracle_passed_twice
from reproproof.targets import NODE_DIGESTS, resolve_node_target

SH, NODE_PROGRAM = shutil.which("sh"), shutil.which("node")
needs_tools = pytest.mark.skipif(
    SH is None or NODE_PROGRAM is None, reason="sh and Node are not on PATH"
)
TARGET, IMAGE = resolve_node_target("linux/arm64")
NAME, OPTIONAL = "sample-widget", "sample-extra"
HASH = "sha512-" + "A" * 86 + "=="
TEXTS = (
    b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock.",
    b"failed to connect to the docker API at npipe:////./pipe/docker_engine; check",
    b'error during connect: Get "http://127.0.0.1:1/v1.54/x": dial tcp 127.0.0.1:1',
)
LOADED = f"12 http fetch GET 200 {REGISTRY}{NAME} 20ms (cache miss)"
# The package is installed, and the log says that npm loaded it.
INSTALL = f"""\
mkdir -p node_modules/{NAME}
echo '{{"name": "{NAME}", "version": "2.0.0"}}' > node_modules/{NAME}/package.json
log '{LOADED}'
"""


def entry(name: str, version: str = "2.0.0", **more: object) -> dict[str, object]:
    return {
        "version": version,
        "resolved": f"{REGISTRY}{name}/-/{name}-{version}.tgz",
        "integrity": HASH,
        **more,
    }


def project(
    folder: Path,
    *,
    scripts: dict[str, str] | None = None,
    extra: dict[str, dict[str, object]] | None = None,
    locked: bool = True,
) -> Path:
    """Write a project. `extra` are more packages of the lockfile, by their path."""
    extra = extra or {}
    root: dict[str, object] = {
        "name": "made-up",
        "version": "1.0.0",
        "dependencies": {NAME: "2.0.0"},
        "optionalDependencies": {
            path.removeprefix("node_modules/"): "2.0.0"
            for path, data in extra.items()
            if data.get("optional") and path.count("node_modules/") == 1
        },
    }
    folder.mkdir(parents=True)
    (folder / "package.json").write_text(json.dumps({**root, "scripts": scripts or {}}))
    if locked:
        packages = {"": root, f"node_modules/{NAME}": entry(NAME), **extra}
        (folder / "package-lock.json").write_text(
            json.dumps({"lockfileVersion": 3, "packages": packages})
        )
    return folder


def real_semver() -> Path:
    """The `semver` of the npm on this computer, so that no test compares by itself."""
    node, npm = Path(NODE_PROGRAM or ""), Path(shutil.which("npm") or "")
    for folder in (
        node.parent / "node_modules" / "npm",
        node.resolve().parents[1] / "lib" / "node_modules" / "npm",
        npm.resolve().parents[1],
    ):
        if (found := folder / "node_modules" / "semver").is_dir():
            return found
    raise AssertionError("npm was not found beside Node")


class LocalDocker:
    def __init__(
        self,
        folder: Path,
        *,
        install: str = INSTALL,
        build: str = "exit 0",
        test: str = "exit 0",
        before: Callable[[str], CommandResult | None] = lambda step: None,
    ) -> None:
        self.folder = folder
        self.before = before
        self.calls: list[tuple[str, ...]] = []
        self.events: list[str] = []
        self.containers: dict[str, Path] = {}
        binaries = folder / "bin"
        binaries.mkdir(parents=True)
        npm = binaries / "npm"
        npm.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do case "$arg" in --logs-dir=*) logs=${arg#*=};; esac; done\n'
            'log() { mkdir -p "$logs"; printf "%s\\n" "$1" >> "$logs/a-debug-0.log"; }\n'
            'case "$1" in\n'
            f"ci|install)\n{install}\n;;\n"
            f"run)\nlog '0 info'\n{build}\n;;\n"
            f"test)\nlog '0 info'\n{test}\n;;\n"
            "esac\n",
            encoding="utf-8",
            newline="\n",
        )
        npm.chmod(0o755)
        semver = folder / "npm" / "node_modules" / "semver"
        semver.mkdir(parents=True)
        (semver / "index.js").write_text(
            f"module.exports = require({json.dumps(real_semver().as_posix())});\n"
        )
        (folder / "npm" / "package.json").write_text('{"version": "11.21.3"}')

    def step(self, command: Sequence[str]) -> str:
        if INSTALL_CHECK in command:
            return "check"
        if "npm" in command:
            word = command[command.index("npm") + 1]
            return {"ci": "install", "run": "build"}.get(word, word)
        return "oracle"

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append(tuple(argv))
        kind = argv[1]
        if kind == "run":
            name = argv[argv.index("--name") + 1]
            mount = argv[argv.index("--mount") + 1]
            self.events.append("start")
            if (result := self.before("start")) is not None:
                return result
            self.containers[name] = Path(
                mount.removeprefix("type=bind,source=").removesuffix(",target=/work")
            )
            return CommandResult(0)
        if kind == "rm":
            self.events.append("remove")
            if (result := self.before("remove")) is not None:
                return result
            self.containers.pop(argv[-1], None)
            return CommandResult(0, argv[-1].encode())
        if kind == "network":
            self.events.append(argv[2])
            return self.before(argv[2]) or CommandResult(0)
        assert kind == "exec"
        step = self.step(argv[3:])
        self.events.append(step)
        if (result := self.before(step)) is not None:
            return result
        workspace = self.containers[argv[2]]
        logs = self.folder / "logs" / argv[2]
        places = {
            LOGS: logs.as_posix(),
            NPM_FOLDER: (self.folder / "npm").as_posix(),
        }
        command = []
        for arg in argv[3:]:
            for old, new in places.items():
                arg = arg.replace(old, new)
            if arg == WORKDIR or arg.startswith(f"{WORKDIR}/"):
                arg = workspace.as_posix() + arg.removeprefix(WORKDIR)
            command.append(arg)
        program = shutil.which(command[0])
        assert program is not None
        here = Path.cwd()
        path = os.environ["PATH"]
        os.chdir(workspace)
        os.environ["PATH"] = f"{self.folder / 'bin'}{os.pathsep}{path}"
        try:
            return step_subprocess_executor(
                (program, *command[1:]), timeout=timeout, output_limit=output_limit
            )
        finally:
            os.chdir(here)
            os.environ["PATH"] = path


def run(
    docker: LocalDocker,
    source: Path,
    *,
    remaining: Callable[[], float] = lambda: 600.0,
    **more: Any,
) -> NpmRun:
    result = run_npm_project(
        "baseline",
        source,
        TARGET,
        IMAGE,
        executor=docker,
        timeout=30,
        remaining=remaining,
        **more,
    )
    # Whatever happened, every container is removed by its own name.
    started = [c[c.index("--name") + 1] for c in docker.calls if c[1] == "run"]
    removed = [call for call in docker.calls if call[1] == "rm"]
    assert removed == [("docker", "rm", "--force", name) for name in started]
    assert not docker.containers
    return result


def oracle(text: str) -> SuppliedValidation:
    return SuppliedValidation(
        (("node", "{oracle}/oracle.js"),), 0, (("oracle.js", text.encode()),)
    )


CLEAN = """
const names = require("node:fs").readdirSync(".").filter((x) => !x.startsWith(".reproproof-oracle-"));
process.exit(names.sort().join() === "package-lock.json,package.json" ? 0 : 2);
"""


@needs_tools
def test_the_oracle_gets_a_fresh_copy_in_its_own_container(tmp_path: Path) -> None:
    source = project(
        tmp_path / "source", scripts={"build": "node b.js", "test": "node t.js"}
    )
    docker = LocalDocker(
        tmp_path / "docker",
        build="echo x > built.txt",
        test=f"test -f built.txt && test -d node_modules/{NAME}",
    )
    result = run(docker, source, validation=oracle(CLEAN))
    assert result.attempt.state == "success", result.attempt.logs
    assert (result.test, result.validation) == ("passed", "supplied-oracle")
    assert result.test_declared and result.oracle_passed
    assert docker.events == [
        *("start", "install", "check", "disconnect", "build", "connect", "test"),
        *("remove", "start", "oracle", "remove"),
    ]
    assert sorted(x.name for x in source.iterdir()) == [
        "package-lock.json",
        "package.json",
    ]


@needs_tools
def test_what_a_container_and_a_command_may_do(tmp_path: Path) -> None:
    docker = LocalDocker(tmp_path / "docker")
    run(docker, project(tmp_path / "source", scripts={"test": "node t.js"}))
    start = next(call for call in docker.calls if call[1] == "run")
    text = " ".join(start)
    for part in (
        *("--rm", "--cap-drop=ALL", "no-new-privileges", "--pids-limit"),
        *("--memory", "--cpus", "--pull=never", IMAGE),
    ):
        assert part in text or part.replace("=", " ") in text, part
    assert all(value in start for value in NPM_SETTINGS)
    settings = dict(value.split("=", 1) for value in NPM_SETTINGS)
    assert settings["npm_config_ignore_scripts"] == "true"
    assert settings["npm_config_fetch_retries"] == "1"
    assert settings["npm_config_userconfig"] != settings["npm_config_globalconfig"]
    commands = [call for call in docker.calls if "npm" in call]
    assert len(commands) == 2
    tokens = set()
    for call in commands:
        assert call[3:6] == ("sh", "-c", PROVEN_STEP)
        assert "--allow-git=none" in call and "--allow-remote=none" in call
        assert "--ignore-scripts" in call and f"--registry={REGISTRY}" in call
        tokens.add(call[7])
    assert len(tokens) == 2


@needs_tools
def test_a_project_without_a_test_does_not_look_tested(tmp_path: Path) -> None:
    source = project(
        tmp_path / "source",
        scripts={"test": 'echo "Error: no test specified" && exit 1'},
    )
    docker = LocalDocker(tmp_path / "docker")
    result = run(docker, source)
    assert result.attempt.state == "success" and "test" not in docker.events
    assert (result.test, result.validation) == ("not declared", "install-only")
    assert not result.test_declared and not result.oracle_passed
    assert "declares no test" in result.attempt.logs
    assert "declares no test" in result.test_note
    checked = run(docker, source, validation=oracle(CLEAN))
    assert (checked.test, checked.validation) == ("not declared", "supplied-oracle")
    assert "declares no test" in checked.attempt.logs


@needs_tools
@pytest.mark.parametrize("code", [1, 2, 126, 127])
@pytest.mark.parametrize("step", ["build", "test"])
def test_a_failure_counts_if_npm_is_proven_to_have_run(
    tmp_path: Path, step: str, code: int
) -> None:
    source = project(tmp_path / "source", scripts={step: "node x.js"})
    docker = LocalDocker(tmp_path / "docker", **{step: f"exit {code}"})  # type: ignore[arg-type]
    result = run(docker, source, validation=oracle(CLEAN))
    assert (result.attempt.state, result.attempt.step) == ("failure", step)
    assert result.attempt.exit_code == code
    assert result.validation == "not-run" and not result.oracle_passed
    assert result.test == ("failed" if step == "test" else "not declared")
    assert docker.events.count("start") == 1


@needs_tools
@pytest.mark.parametrize("code", [0, 1, 126, 127])
@pytest.mark.parametrize("step", ["install", "build", "test"])
def test_without_a_log_of_npm_it_is_an_outage(
    tmp_path: Path, step: str, code: int
) -> None:
    source = project(
        tmp_path / "source", scripts={"build": "node b.js", "test": "node t.js"}
    )
    body = f'rm -rf "$logs"; exit {code}'
    docker = LocalDocker(tmp_path / "docker", **{step: body})  # type: ignore[arg-type]
    result = run(docker, source)
    assert (result.attempt.state, result.attempt.step) == ("unavailable", step)
    assert result.test == "not run" and result.validation == "not-run"


OCI = CommandResult(
    127, b"OCI runtime exec failed: exec failed: unable to start container process"
)
LOSSES = [
    *(CommandResult(code, b"", text) for text in TEXTS for code in (1, 125)),
    OCI,
    # Docker was lost in the middle of the step, without any text.
    CommandResult(0, b"added 1 package"),
    CommandResult(1, b"", b"npm error code EBADPLATFORM\n"),
    CommandResult(137),
    CommandResult(None, interruption="timeout"),
]


@needs_tools
@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("step", ["install", "build", "test"])
def test_a_lost_docker_is_never_a_failed_project(
    tmp_path: Path, step: str, loss: CommandResult
) -> None:
    source = project(
        tmp_path / "source", scripts={"build": "node b.js", "test": "node t.js"}
    )
    docker = LocalDocker(
        tmp_path / "docker", before=lambda now: loss if now == step else None
    )
    result = run(docker, source, validation=oracle(CLEAN))
    assert (result.attempt.state, result.attempt.step) == ("unavailable", step)
    assert result.attempt.startup_failed is (loss.stderr in TEXTS)
    diagnosis = result.attempt.classification
    assert diagnosis is not None
    assert ("too long" in diagnosis.reason) is (loss.interruption == "timeout")
    assert docker.events.count("start") == 1


@pytest.mark.parametrize("text", TEXTS)
def test_every_docker_text_is_recognised_at_the_start_of_a_line(text: bytes) -> None:
    lost = NODE_CONTAINER.lost
    assert lost.search(text) and lost.search(b"first line\n" + text.upper())
    assert lost.search(b"docker: " + text) and not lost.search(b"it says: " + text)


@needs_tools
@pytest.mark.parametrize("step", ["install", "build", "test"])
def test_a_failure_after_the_end_of_the_time_is_not_a_failure(
    tmp_path: Path, step: str
) -> None:
    source = project(
        tmp_path / "source", scripts={"build": "node b.js", "test": "node t.js"}
    )
    body = "log '0 info'; echo 'npm error code EBADPLATFORM' >&2; exit 1"
    docker = LocalDocker(tmp_path / "docker", **{step: body})  # type: ignore[arg-type]
    result = run(
        docker, source, remaining=lambda: 0.0 if step in docker.events else 600.0
    )
    assert (result.attempt.state, result.attempt.step) == ("unavailable", step)
    assert result.test == ("failed" if step == "test" else "not run")


@needs_tools
@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("place", ["start", "check", "disconnect", "connect", "oracle"])
def test_a_docker_lost_between_the_steps(
    tmp_path: Path, place: str, text: bytes
) -> None:
    source = project(
        tmp_path / "source", scripts={"build": "node b.js", "test": "node t.js"}
    )
    docker = LocalDocker(
        tmp_path / "docker",
        before=lambda now: CommandResult(1, b"", text) if now == place else None,
    )
    result = run(docker, source, validation=oracle(CLEAN))
    assert result.attempt.state == "unavailable"
    assert result.validation == "not-run" and not result.oracle_passed


@needs_tools
def test_a_proof_with_another_code_or_token_does_not_count(tmp_path: Path) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"})
    calls: list[tuple[str, ...]] = []

    def answer(line: str) -> Callable[[str], CommandResult | None]:
        def reply(now: str) -> CommandResult | None:
            if now != "test":
                return None
            text = line.replace("TOKEN", calls[-1][7])
            return CommandResult(0, b"", f"\n{text}\n".encode())

        return reply

    lines = {
        "TOKEN yes 0": "success",
        "TOKEN yes 1": "unavailable",
        "TOKEN no 0": "unavailable",
        "reproproof-0 yes 0": "unavailable",
    }
    for number, (line, state) in enumerate(lines.items()):
        docker = LocalDocker(tmp_path / str(number), before=answer(line))
        docker.calls = calls
        calls.clear()
        assert run(docker, source).attempt.state == state, line


NOISE = f'i=0; while [ $i -lt 6000 ]; do echo "npm verbose {"x" * 60}" >&2; i=$((i+1)); done\n'
LOST_LINES = {
    "reify": f"verbose reify failed optional dependency /work/node_modules/{OPTIONAL}",
    "fetch": f"http fetch GET {REGISTRY}{OPTIONAL} attempt 2 failed with ENOTFOUND",
    "no such package": f"http fetch GET 404 {REGISTRY}{OPTIONAL} 20ms",
    "status": f"http fetch GET 503 {REGISTRY}{OPTIONAL} 20ms",
}


@needs_tools
@pytest.mark.parametrize("line", LOST_LINES.values(), ids=LOST_LINES)
@pytest.mark.parametrize("locked", [True, False])
def test_a_lost_package_is_found_behind_a_long_output(
    tmp_path: Path, line: str, locked: bool
) -> None:
    """The step keeps the last 256 KB, and the only hint is before them."""
    assert 6000 * 72 > STEP_OUTPUT_LIMIT
    install = f"echo '{line}' >&2\nlog '5 {line}'\n{INSTALL}{NOISE}"
    source = project(tmp_path / "source", scripts={"test": "node t.js"}, locked=locked)
    docker = LocalDocker(tmp_path / "docker", install=install)
    result = run(docker, source, validation=oracle(CLEAN))
    assert (result.attempt.state, result.attempt.step) == ("unavailable", "install")
    assert OPTIONAL in result.attempt.logs
    assert docker.events == ["start", "install", "check", "remove"]


@needs_tools
def test_a_long_output_alone_changes_nothing(tmp_path: Path) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"})
    docker = LocalDocker(tmp_path / "docker", install=INSTALL + NOISE, test=NOISE)
    assert run(docker, source).validation == "declared-tests"


@needs_tools
def test_a_package_that_was_loaded_at_the_second_try(tmp_path: Path) -> None:
    first = f"log '5 http fetch GET {REGISTRY}{NAME} attempt 1 failed with ENOTFOUND'\n"
    docker = LocalDocker(tmp_path / "docker", install=first + INSTALL)
    assert run(docker, project(tmp_path / "source")).attempt.state == "success"


PATH = f"node_modules/{OPTIONAL}"
GAPS: dict[str, tuple[dict[str, dict[str, object]], str]] = {
    "fits": ({PATH: entry(OPTIONAL, optional=True)}, "unavailable"),
    "another system": (
        {PATH: entry(OPTIONAL, optional=True, os=["no-such-system"])},
        "success",
    ),
    "not this processor": (
        {PATH: entry(OPTIONAL, optional=True, cpu=["!x64", "!arm64"])},
        "success",
    ),
    "another Node": (
        {PATH: entry(OPTIONAL, optional=True, engines={"node": "never"})},
        "success",
    ),
    "another npm": (
        {PATH: entry(OPTIONAL, optional=True, engines={"npm": "never"})},
        "success",
    ),
    "needs something for another system": (
        {
            PATH: entry(OPTIONAL, optional=True, dependencies={"part": "2.0.0"}),
            "node_modules/part": entry("part", optional=True, os=["no-such-system"]),
        },
        "success",
    ),
    "only for a package that is left out": (
        {
            PATH: entry(
                OPTIONAL,
                optional=True,
                os=["no-such-system"],
                dependencies={"part": "2.0.0"},
            ),
            f"{PATH}/node_modules/part": entry("part", optional=True),
        },
        "success",
    ),
    "for development": (
        {PATH: entry(OPTIONAL, devOptional=True, os=["no-such-system"])},
        "success",
    ),
    "inert": ({PATH: entry(OPTIONAL, inert=True, os=["no-such-system"])}, "success"),
    "another C library": (
        {PATH: entry(OPTIONAL, optional=True, libc=["no-such-library"])},
        "success" if sys.platform == "linux" else "unavailable",
    ),
    "needs itself": (
        {PATH: entry(OPTIONAL, optional=True, dependencies={OPTIONAL: "2.0.0"})},
        "unavailable",
    ),
    "not optional": ({PATH: entry(OPTIONAL)}, "unavailable"),
}


@needs_tools
@pytest.mark.parametrize(("extra", "state"), GAPS.values(), ids=GAPS)
def test_the_lockfile_is_compared_with_what_is_installed(
    tmp_path: Path, extra: dict[str, dict[str, object]], state: str
) -> None:
    """The log says nothing here. Only the missing folder shows it."""
    source = project(tmp_path / "source", extra=extra)
    docker = LocalDocker(tmp_path / "docker")
    result = run(docker, source)
    assert result.attempt.state == state, result.attempt.logs
    if state == "unavailable":
        assert OPTIONAL in result.attempt.logs


def installed(name: str, version: str = "2.0.0", **more: object) -> str:
    """The lines of the made-up npm that install one package."""
    data = json.dumps({"name": name, "version": version, **more})
    place = f"node_modules/{name}"
    return f"mkdir -p {place}\necho '{data}' > {place}/package.json\n"


NO_LOCKFILE = (
    "An optional package is missing, and without a lockfile the reason is not known. "
    "Create a package-lock.json with `npm install --package-lock-only`, then try again. "
    "Only lockfile version 3 is supported."
)


@needs_tools
def test_an_unrelated_version_explains_nothing(tmp_path: Path) -> None:
    """Codex, example 1: `part` 2 is lost, and only `part` 1 does not fit here."""
    source = project(tmp_path / "source", locked=False)
    install = (
        INSTALL
        + installed("asker", optionalDependencies={OPTIONAL: "^2.0.0"})
        + f"log '1 silly placeDep ROOT {OPTIONAL}@2.0.0 OK for: asker@2.0.0 want: 2'\n"
        + "log '2 silly placeDep ROOT part@1.0.0 OK for: other@1.0.0 want: ^1.0.0'\n"
    )
    docker = LocalDocker(tmp_path / "docker", install=install)
    assert run(docker, source).attempt.state == "unavailable"


@needs_tools
def test_an_older_version_further_up_replaces_nothing(tmp_path: Path) -> None:
    """Codex, example 2: Node would find `part` 1 instead of the missing `part` 2."""
    source = project(tmp_path / "source", locked=False)
    install = INSTALL + installed("part", "1.0.0")
    install += installed("asker", optionalDependencies={"part": "^2.0.0"})
    docker = LocalDocker(tmp_path / "docker", install=install)
    result = run(docker, source)
    assert result.attempt.state == "unavailable" and NO_LOCKFILE in result.attempt.logs


@needs_tools
@pytest.mark.parametrize("by", ["project", "package", "scope"])
@pytest.mark.parametrize("there", [True, False])
def test_without_a_lockfile_an_optional_package_must_be_there(
    tmp_path: Path, by: str, there: bool
) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"}, locked=False)
    install = INSTALL + (installed(OPTIONAL) if there else "")
    if by == "project":
        data = json.loads((source / "package.json").read_bytes())
        data["optionalDependencies"] = {OPTIONAL: "2"}
        (source / "package.json").write_text(json.dumps(data))
    else:
        asker = NAME if by == "package" else "@scope/part"
        install += installed(asker, optionalDependencies={OPTIONAL: "2"})
    # A package for another system is no excuse either: npm's log does not prove it.
    install += (
        f"log '28 silly placeDep ROOT {OPTIONAL}@2.0.0 OK for: x@1.0.0 want: 2'\n"
    )
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    if there:
        assert result.validation == "declared-tests", result.attempt.logs
    else:
        assert result.attempt.state == "unavailable"
        assert f"{NO_LOCKFILE} Missing: {OPTIONAL}" in result.attempt.logs


@needs_tools
@pytest.mark.parametrize(
    ("range_", "found", "optional", "needed"),
    [
        ("^2.0.0", "2.0.0", True, True),
        ("", "2.0.0", True, True),
        ("*", "2.0.0-beta.1", True, True),
        (">=1 <3 || ^5", "2.0.0", True, True),
        ("^2.0.0", "1.0.0", False, False),
        ("^2.0.0", "2.0.0-beta.1", False, False),
        ("^2.0.0", "newest", False, False),
        # npm itself stops if it cannot load a needed package.
        ("latest", "2.0.0", False, True),
        ("npm:other@^2.0.0", "2.0.0", False, True),
        ("one of them", "2.0.0", False, True),
    ],
)
def test_an_installed_package_must_match_its_request(
    tmp_path: Path, range_: str, found: str, optional: bool, needed: bool
) -> None:
    for kind, good in (("optionalDependencies", optional), ("dependencies", needed)):
        source = project(tmp_path / f"source-{kind}", locked=False)
        install = INSTALL + installed("asker", "2.0.0", **{kind: {"part": range_}})
        install += installed("part", found)
        result = run(LocalDocker(tmp_path / kind, install=install), source)
        assert result.attempt.state == ("success" if good else "unavailable"), kind


@needs_tools
def test_another_package_under_the_same_name_does_not_count(tmp_path: Path) -> None:
    source = project(tmp_path / "source", locked=False)
    install = INSTALL + installed("asker", optionalDependencies={"part": "^2.0.0"})
    install += installed("part").replace('"name": "part"', '"name": "other"')
    docker = LocalDocker(tmp_path / "docker", install=install)
    assert run(docker, source).attempt.state == "unavailable"


@needs_tools
@pytest.mark.parametrize(
    "meta", [{}, {"peerDependenciesMeta": {"part": {"optional": True}}}]
)
@pytest.mark.parametrize("version", [None, "1.0.0"])
def test_peers_without_a_lockfile(
    tmp_path: Path, meta: dict[str, object], version: str | None
) -> None:
    source = project(tmp_path / "source", locked=False)
    install = INSTALL + installed(
        "asker", "2.0.0", peerDependencies={"part": "^2.0.0"}, **meta
    )
    install += installed("part", version) if version else ""
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert (result.attempt.state == "success") is bool(meta or version)


@needs_tools
@pytest.mark.parametrize("there", [True, False])
def test_an_installed_package_is_never_the_reason(tmp_path: Path, there: bool) -> None:
    """The random trees: `part` is for another Node, but the project needs it itself."""
    other_node: dict[str, Any] = {"engines": {"node": "<1"}}
    source = project(
        tmp_path / "source",
        extra={
            PATH: entry(OPTIONAL, optional=True, dependencies={"part": "2.0.0"}),
            "node_modules/part": entry("part", optional=not there, **other_node),
        },
    )
    install = INSTALL + (installed("part", **other_node) if there else "")
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert result.attempt.state == ("unavailable" if there else "success")


@needs_tools
@pytest.mark.parametrize("version", [None, "1.0.0"])
def test_a_lockfile_without_the_optional_package(
    tmp_path: Path, version: str | None
) -> None:
    """npm is silent if the lockfile itself lacks the package, or has another version."""
    source = project(
        tmp_path / "source",
        extra={"node_modules/part": entry("part", version)} if version else {},
    )
    for name, root in (("package.json", None), ("package-lock.json", "packages")):
        data = json.loads((source / name).read_bytes())
        (data[root][""] if root else data)["optionalDependencies"] = {"part": "^2.0.0"}
        (source / name).write_text(json.dumps(data))
    install = INSTALL + (installed("part", version) if version else "")
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert result.attempt.state == "unavailable"


@needs_tools
@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("there", [True, False])
def test_only_the_installed_package_knows_what_it_needs(
    tmp_path: Path, locked: bool, there: bool
) -> None:
    """The fifth mistake: the registry, and so the lockfile, do not know the request."""
    source = project(tmp_path / "source", locked=locked)
    install = INSTALL + installed(NAME, optionalDependencies={"part": "^2.0.0"})
    install += installed("part") if there else ""
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert result.attempt.state == ("success" if there else "unavailable")
    if not there:
        assert "part" in result.attempt.logs
        assert (NO_LOCKFILE in result.attempt.logs) is not locked


@needs_tools
@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("kind", ["dependencies", "optionalDependencies"])
@pytest.mark.parametrize("version", ["2.0.0", "0.1.0"])
def test_an_old_copy_inside_a_package(
    tmp_path: Path, locked: bool, kind: str, version: str
) -> None:
    """Node finds this copy first. No lockfile lists it."""
    asks: dict[str, Any] = {kind: {"part": "^2.0.0"}}
    needed = {"node_modules/part": entry("part", optional=True)}
    source = project(tmp_path / "source", extra=needed, locked=locked)
    install = INSTALL + installed(NAME, "2.0.0", **asks) + installed("part")
    install += installed("part", version).replace(
        "node_modules/part", f"node_modules/{NAME}/node_modules/part"
    )
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    good = version == "2.0.0"
    assert result.attempt.state == ("success" if good else "unavailable")


@needs_tools
@pytest.mark.parametrize("version", ["2.0.0", "2.1.0"])
def test_an_installed_version_must_be_that_of_the_lockfile(
    tmp_path: Path, version: str
) -> None:
    """Both versions fit the range, so only the lockfile shows the difference."""
    source = project(tmp_path / "source")
    for name in ("package.json", "package-lock.json"):
        text = (source / name).read_text()
        old = f'"dependencies": {{"{NAME}": "2.0.0"}}'
        assert text.count(old) == 1
        (source / name).write_text(text.replace(old, old.replace("2.0.0", "^2.0.0")))
    install = INSTALL + installed(NAME, version)
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert result.attempt.state == ("success" if version == "2.0.0" else "unavailable")


@needs_tools
@pytest.mark.parametrize("version", ["3.0.0", "2.0.0", None])
def test_a_wrong_installed_version_is_never_the_reason(
    tmp_path: Path, version: str | None
) -> None:
    """The missing package has the peer `part` 3. `part` is for another Node."""
    other: dict[str, Any] = {"engines": {"node": "<1"}}
    asks: dict[str, Any] = {"peerDependencies": {"part": "^3.0.0"}}
    there = version is not None
    source = project(
        tmp_path / "source",
        extra={
            PATH: entry(OPTIONAL, "2.0.0", optional=True, **asks),
            "node_modules/part": entry(
                "part", version or "3.0.0", peer=True, optional=not there, **other
            ),
        },
    )
    if not there:
        # Only the missing package asks for it.
        for name in ("package.json", "package-lock.json"):
            data = json.loads((source / name).read_bytes())
            root = data["packages"][""] if "packages" in data else data
            del root["optionalDependencies"]["part"]
            (source / name).write_text(json.dumps(data))
    install = INSTALL + (installed("part", version, **other) if version else "")
    result = run(LocalDocker(tmp_path / "docker", install=install), source)
    assert result.attempt.state == ("unavailable" if there else "success")
    assert not there or OPTIONAL in result.attempt.logs


@needs_tools
@pytest.mark.parametrize(
    "line",
    [
        f"http fetch GET {REGISTRY}{OPTIONAL} attempt 2 failed with ECONNRESET",
        f"http fetch GET 503 {REGISTRY}{OPTIONAL} 20ms",
        f"verbose reify failed optional dependency /work/{PATH}",
    ],
)
def test_after_a_lost_network_no_lockfile_is_asked_for(
    tmp_path: Path, line: str
) -> None:
    source = project(tmp_path / "source", locked=False)
    data = json.loads((source / "package.json").read_bytes())
    data["optionalDependencies"] = {OPTIONAL: "2"}
    (source / "package.json").write_text(json.dumps(data))
    docker = LocalDocker(tmp_path / "docker", install=INSTALL + f"log '9 {line}'\n")
    result = run(docker, source)
    assert result.attempt.state == "unavailable"
    assert "Check the network" in result.attempt.logs
    assert "lockfile" not in result.attempt.logs


# As every npm oracle, this one installs the packages itself.
NEEDS_OPTIONAL = f"""
const {{ execFileSync }} = require("node:child_process");
execFileSync("sh", ["-c", "npm ci --logs-dir=own-logs"]);
process.exit(require("node:fs").existsSync("{PATH}/package.json") ? 0 : 1);
"""


@needs_tools
@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("with_oracle", [True, False])
def test_a_gap_in_the_check_alone_never_makes_a_repair_verified(
    tmp_path: Path, there: bool, with_oracle: bool
) -> None:
    """The check is switched off here. `verified` needs two runs that the oracle passed."""
    fine = b'{"networkCount": 0, "missingCount": 0, "lostCount": 0, "unclearCount": 0}'
    source = project(tmp_path / "source", extra={PATH: entry(OPTIONAL, optional=True)})
    runs = [
        run(
            LocalDocker(
                tmp_path / f"docker-{number}",
                install=INSTALL + (installed(OPTIONAL) if there else ""),
                before=lambda now: CommandResult(0, fine) if now == "check" else None,
            ),
            source,
            validation=oracle(NEEDS_OPTIONAL) if with_oracle else None,
        )
        for number in range(3)
    ]
    verified = oracle_passed_twice([item.attempt for item in runs])
    assert verified is (there and with_oracle)
    if with_oracle and not there:
        assert {item.attempt.state for item in runs} == {"failure"}
    if not with_oracle:
        # This is what a gap in the check can still cause.
        assert {item.validation for item in runs} == {"install-only"}


@needs_tools
def test_an_oracle_without_a_command_never_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SuppliedValidation` refuses this already. This is the second protection."""
    with pytest.raises(ValueError):
        SuppliedValidation(())
    monkeypatch.setattr(SuppliedValidation, "stage", lambda self, workspace: ())
    docker = LocalDocker(tmp_path / "docker")
    source = project(tmp_path / "source", scripts={"test": "node t.js"})
    result = run(docker, source, validation=oracle(CLEAN))
    assert (result.attempt.state, result.attempt.step) == ("unavailable", "oracle")
    assert "no command" in result.attempt.logs
    assert result.test == "passed" and not result.oracle_passed
    assert result.validation == "not-run" and docker.events.count("start") == 1


@needs_tools
def test_the_oracle_waits_until_the_first_container_is_gone(tmp_path: Path) -> None:
    docker = LocalDocker(
        tmp_path / "docker",
        before=lambda now: CommandResult(1, b"", b"x") if now == "remove" else None,
    )
    result = run_npm_project(
        "baseline",
        project(tmp_path / "source", scripts={"test": "node t.js"}),
        TARGET,
        IMAGE,
        executor=docker,
        timeout=30,
        remaining=lambda: 600.0,
        validation=oracle(CLEAN),
    )
    assert (result.attempt.state, result.attempt.step) == ("unavailable", "oracle")
    assert result.test == "passed" and not result.oracle_passed
    assert docker.events.count("start") == 1 and "oracle" not in docker.events
    assert "cleanup was not confirmed" in result.attempt.logs


@needs_tools
def test_an_unconfirmed_cleanup_is_reported(tmp_path: Path) -> None:
    docker = LocalDocker(
        tmp_path / "docker",
        before=lambda now: CommandResult(1, b"", b"x") if now == "remove" else None,
    )
    result = run_npm_project(
        "baseline",
        project(tmp_path / "source"),
        TARGET,
        IMAGE,
        executor=docker,
        timeout=30,
        remaining=lambda: 600.0,
    )
    assert "Docker cleanup was not confirmed" in result.attempt.logs


@needs_tools
def test_the_install_check_needs_time_for_a_step(tmp_path: Path) -> None:
    docker = LocalDocker(tmp_path / "docker")
    result = run(
        docker,
        project(tmp_path / "source"),
        remaining=lambda: 29.0 if "install" in docker.events else 600.0,
    )
    assert result.attempt.state == "unavailable" and "check" not in docker.events


@pytest.mark.parametrize("text", TEXTS)
def test_a_lost_start_is_marked(tmp_path: Path, text: bytes) -> None:
    docker = LocalDocker(
        tmp_path / "docker",
        before=lambda now: CommandResult(1, b"", text) if now == "start" else None,
    )
    assert run(docker, project(tmp_path / "source")).attempt.startup_failed


def test_the_proof_line_is_not_in_the_log() -> None:
    argv = NODE_CONTAINER.prepare("test", ("npm", "test"), "wheel-only")
    stderr = f"text\n{argv[4]} yes 137\n".encode()
    killed = CommandResult(None, b"", stderr, "interrupted")
    assert argv[4].encode() not in NODE_CONTAINER.finish(argv, killed).stderr


UNCLEAR = {
    "another version": INSTALL.replace('"2.0.0"', '"2.0.1"'),
    "not installed": f"log '{LOADED}'",
    "damaged package": INSTALL + f"echo '{{' > node_modules/{NAME}/package.json",
    "too many log files": INSTALL
    + 'for n in 1 2 3 4; do echo "0 info" > "$logs/b-debug-$n.log"; done',
}


@needs_tools
@pytest.mark.parametrize("install", UNCLEAR.values(), ids=UNCLEAR)
def test_an_unclear_install_is_unavailable(tmp_path: Path, install: str) -> None:
    docker = LocalDocker(tmp_path / "docker", install=install)
    result = run(docker, project(tmp_path / "source"))
    assert (result.attempt.state, result.attempt.step) == ("unavailable", "install")


@pytest.mark.parametrize(
    "answer",
    [
        CommandResult(
            1,
            b'{"networkCount": 0, "missingCount": 0, "lostCount": 0, "unclearCount": 0}',
        ),
        CommandResult(None, interruption="timeout"),
        CommandResult(0),
        CommandResult(0, b"[]"),
        CommandResult(0, b"{}"),
        CommandResult(0, b'{"lostCount": 0, "unclearCount": 0}'),
        CommandResult(
            0,
            b'{"networkCount": 0, "missingCount": 0, "lostCount": false, "unclearCount": 0}',
        ),
        CommandResult(
            0,
            b'{"networkCount": 0, "missingCount": 0, "lostCount": -1, "unclearCount": 0}',
        ),
        CommandResult(
            0,
            b'{"networkCount": 0, "missingCount": 0, "lostCount": 1, "unclearCount": 0}',
        ),
    ],
)
def test_an_odd_answer_of_the_check_never_passes(answer: CommandResult) -> None:
    assert read_install_check(answer)


def test_the_good_answer_of_the_check() -> None:
    good = b'{"networkCount": 0, "missingCount": 0, "lostCount": 0, "unclearCount": 0}'
    assert read_install_check(CommandResult(0, good)) == ""


@needs_tools
def test_if_the_copies_differ_the_oracle_does_not_start(tmp_path: Path) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"})

    def change(step: str) -> None:
        if step == "test":
            (source / "new.js").write_text("x")

    docker = LocalDocker(tmp_path / "docker", before=change)
    result = run(docker, source, validation=oracle(CLEAN))
    assert (result.attempt.state, result.attempt.step) == ("unavailable", "oracle")
    assert "differs" in result.attempt.logs
    assert result.test == "passed" and not result.oracle_passed
    assert docker.events == ["start", "install", "check", "test", "remove"]


@needs_tools
@pytest.mark.parametrize(
    ("text", "state"),
    [
        ("process.exit(1)", "failure"),
        ("process.exit(126)", "unavailable"),
        ("console.log('INFRASTRUCTURE_ERROR'); process.exit(75)", "unavailable"),
    ],
)
def test_a_failing_oracle(tmp_path: Path, text: str, state: str) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"})
    docker = LocalDocker(tmp_path / "docker")
    result = run(docker, source, validation=oracle(text))
    assert (result.attempt.state, result.attempt.step) == (state, "oracle")
    assert result.validation == "not-run" and not result.oracle_passed


@needs_tools
def test_the_candidate_is_in_both_copies(tmp_path: Path) -> None:
    source = project(tmp_path / "source", locked=False)
    before = (source / "package.json").read_bytes()
    edit = ManifestEdit(
        path="package.json",
        op="replace",
        before_sha256=hashlib.sha256(before).hexdigest(),
        replacement=before.decode().replace("2.0.0", "2.1.0"),
    )
    candidate = RepairCandidate.model_construct(edits=(edit,))
    check = "const p = require(process.cwd() + '/package.json'); process.exit(p.dependencies['sample-widget'] === '2.1.0' ? 0 : 1);"
    installs = INSTALL.replace('"2.0.0"', '"2.1.0"')
    install = f"grep -q 2.1.0 package.json || exit 9\n{installs}"
    docker = LocalDocker(tmp_path / "docker", install=install)
    result = run(
        docker,
        source,
        candidate=candidate,
        allowed_edits=("package.json",),
        validation=oracle(check),
    )
    assert result.validation == "supplied-oracle", result.attempt.logs
    assert (source / "package.json").read_bytes() == before


@needs_tools
def test_npm_errors_reach_the_result(tmp_path: Path) -> None:
    for code, state in (("EBADPLATFORM", "failure"), ("EAI_AGAIN", "unavailable")):
        install = f"log '0 info'\necho 'npm error code {code}' >&2\nexit 1"
        docker = LocalDocker(tmp_path / code, install=install)
        result = run(docker, project(tmp_path / f"source-{code}"))
        assert (result.attempt.state, result.attempt.step) == (state, "install")


def test_no_container_starts_without_time_for_a_step(tmp_path: Path) -> None:
    docker = LocalDocker(tmp_path / "docker")
    result = run(docker, project(tmp_path / "source"), remaining=lambda: 29.0)
    assert result.attempt.state != "success" and not docker.calls


@needs_tools
@pytest.mark.parametrize("last", ["install", "check", "test", "oracle"])
def test_a_run_that_used_up_its_time_never_passes(tmp_path: Path, last: str) -> None:
    source = project(tmp_path / "source", scripts={"test": "node t.js"})
    docker = LocalDocker(tmp_path / "docker")
    result = run(
        docker,
        source,
        remaining=lambda: 0.0 if last in docker.events else 600.0,
        validation=oracle(CLEAN),
    )
    assert result.attempt.state != "success" and not result.oracle_passed
    assert docker.events[-2:] == [last, "remove"]
    assert result.test == ("passed" if last in ("test", "oracle") else "not run")


@pytest.mark.parametrize(
    ("step", "command", "policy"),
    [
        ("install", ("npm", "install"), "wheel-only"),
        ("install", ("npm", "ci", "--foreground-scripts"), "wheel-only"),
        ("build", ("npm", "test"), "wheel-only"),
        ("test", ("node", "t.js"), "wheel-only"),
        ("install", ("npm", "ci"), "allow-source"),
    ],
)
def test_other_commands_are_refused(
    step: Any, command: tuple[str, ...], policy: Any
) -> None:
    with pytest.raises(ValueError):
        NODE_CONTAINER.prepare(step, command, policy)


def test_the_plan_of_the_adapter_is_what_the_container_accepts(tmp_path: Path) -> None:
    scripts = {"build": "node b.js", "test": "node t.js"}
    for locked in (True, False):
        source = project(tmp_path / str(locked), scripts=scripts, locked=locked)
        plan = NodeAdapter().commands(source, TARGET)
        wanted = ("npm", "ci") if locked else ("npm", "install", "--no-package-lock")
        assert plan.install == (wanted,)
        NODE_CONTAINER.prepare("install", wanted, "wheel-only")
        NODE_CONTAINER.prepare("build", plan.build[0], "wheel-only")
        NODE_CONTAINER.prepare("test", plan.test[0], "wheel-only")


# What the pinned image printed on 2 January 2027.
ANSWER: dict[str, Any] = {
    "machine": "aarch64",
    "arch": "arm64",
    "uname": {
        "system": "Linux",
        "release": "6.6.87",
        "version": "#1 SMP",
        "machine": "aarch64",
    },
    "implementation": "node",
    "version": "v26.15.0",
    "modules": "147",
    "napi": "10",
    "libc": {"name": "glibc", "version": "2.36"},
}


def probe(platform: str, **changes: object) -> Any:
    target, image = resolve_node_target(platform)
    calls: list[tuple[str, ...]] = []

    def docker(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        calls.append(tuple(argv))
        if argv[1] == "version":
            return CommandResult(0, b"linux/arm64")
        if argv[1] == "run":
            return CommandResult(0, json.dumps({**ANSWER, **changes}).encode())
        return CommandResult(0, b"null")

    profile = probe_target(docker, image, target, NODE)
    start = next(call for call in calls if call[1] == "run")
    assert start[start.index("--entrypoint") + 1] == "node" and "none" in start
    return target, profile


def test_the_probe_of_both_platforms() -> None:
    target, profile = probe("linux/arm64")
    assert target.accepts(profile.observed) and profile.execution == "native"
    assert {x.verdict for x in profile.provenance} == {"supports"}
    assert profile.observed.abi == "node-147"
    target, profile = probe("linux/ppc64le", machine="ppc64le", arch="ppc64")
    assert target.accepts(profile.observed) and profile.execution == "emulated"


@pytest.mark.parametrize(
    "changes",
    [
        {"implementation": "other"},
        {"version": "26.15.0"},
        {"version": "v22.1.0"},
        {"machine": "x86_64", "arch": "x64"},
        {"arch": "x64"},
    ],
)
def test_a_wrong_runtime_is_not_accepted(changes: dict[str, object]) -> None:
    try:
        _, profile = probe("linux/arm64", **changes)
    except ProbeUnavailable:
        return
    assert {x.verdict for x in profile.provenance} != {"supports"}


def test_the_node_images_are_pinned_by_their_hash() -> None:
    for cpu, digest in NODE_DIGESTS.items():
        target, image = resolve_node_target(f"linux/{cpu}")
        assert target.cpu == cpu and image == f"node@{digest}"
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    for platform in ("linux/amd64", "windows/arm64", "arm64", ""):
        with pytest.raises(ValueError):
            resolve_node_target(platform)
