"""The npm adapter reads projects without a container and refuses what it cannot check."""

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from reproproof.adapters.node import NodeAdapter, NpmProjectError, declares_test
from reproproof.cases import CaseSpec
from reproproof.conformance import AdapterFixture, check_adapter
from reproproof.contracts import (
    EnvironmentProfile,
    EvidenceRef,
    ObservedTarget,
    TargetSpec,
)
from reproproof.npm_lockfile import MAX_BYTES

CASES = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
TARGET = TargetSpec(os="linux", cpu="arm64", runtime="node 26", abi="any")
HASH = "sha512-" + "Ab3/" * 21 + "Ag=="
REGISTRY = "https://registry.npmjs.org/"
NAME = "sample-widget"
ENTRY = {
    "version": "2.0.0",
    "resolved": f"{REGISTRY}{NAME}/-/{NAME}-2.0.0.tgz",
    "integrity": HASH,
}
Change = Callable[[dict[str, Any], dict[str, Any]], object]


def manifest(**more: object) -> dict[str, Any]:
    return {"name": "made-up", "version": "1.0.0", "dependencies": {NAME: "2.0.0"}} | (
        more
    )


def lockfile() -> dict[str, Any]:
    return {
        "name": "made-up",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {
            "": manifest(),
            f"node_modules/{NAME}": dict(ENTRY),
            "node_modules/@scope/part": {
                "version": "1.0.0-beta.1",
                "resolved": f"{REGISTRY}@scope/part/-/part-1.0.0-beta.1.tgz",
                "integrity": HASH,
                "optional": True,
                "dependencies": {"OldName": "^1.2.3 || >=2 <3"},
            },
            "node_modules/@scope/part/node_modules/OldName": {
                "version": "1.2.3",
                "resolved": f"{REGISTRY}OldName/-/OldName-1.2.3.tgz",
                "integrity": HASH,
            },
        },
    }


def write(
    folder: Path, data: dict[str, Any], lock: dict[str, Any] | None = None
) -> Path:
    folder.mkdir(exist_ok=True)
    (folder / "package.json").write_text(json.dumps(data), encoding="utf-8")
    if lock is not None:
        (folder / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    "case", sorted(CASES.glob("npm-*/case.json")), ids=lambda path: path.parent.name
)
def test_the_full_kit_on_every_npm_baseline(case: Path, tmp_path: Path) -> None:
    spec = CaseSpec.model_validate_json(case.read_bytes())
    target = TargetSpec(os="linux", cpu=spec.target.cpu, runtime="node 26", abi="any")

    def probe(target: TargetSpec) -> EnvironmentProfile:
        return EnvironmentProfile(
            requested=target,
            observed=ObservedTarget(
                os="linux", cpu=target.cpu, runtime="node 26", abi="node-147"
            ),
            execution="native",
            provenance=(
                EvidenceRef(
                    source="test fixture",
                    reference="offline://conformance",
                    subject="fixture",
                    target=target,
                    verdict="supports",
                ),
            ),
        )

    baseline = tmp_path / "baseline"
    shutil.copytree(case.parent / "project", baseline)
    wanted = json.loads((baseline / "package.json").read_bytes())["dependencies"]
    fixture = AdapterFixture(
        "package.json", tuple(wanted.items()), target, tuple(spec.allowed_edits)
    )
    for adapter in (NodeAdapter(), NodeAdapter(probe)):
        check_adapter(adapter, baseline, fixture)
    locked = (baseline / "package-lock.json").exists()
    plan = NodeAdapter().commands(baseline, target)
    assert plan.install == (
        ("npm", "ci") if locked else ("npm", "install", "--no-package-lock"),
    )
    assert plan.test_status == "none_detected" and not plan.build


def test_a_project_without_a_manifest_is_not_detected(tmp_path: Path) -> None:
    assert NodeAdapter().detect(tmp_path) is None
    (tmp_path / "package.json").mkdir()
    assert NodeAdapter().detect(tmp_path) is None


def test_a_usual_lockfile_is_accepted(tmp_path: Path) -> None:
    project = write(tmp_path, manifest(), lockfile())
    assert NodeAdapter().commands(project, TARGET).install == (("npm", "ci"),)


def test_all_lists_of_dependencies_are_read(tmp_path: Path) -> None:
    data = manifest(
        devDependencies={"checker": "~1.0.0", "twice": "1.0.0"},
        optionalDependencies={"twice": "2.0.0"},
        peerDependencies={"host": ""},
    )
    project = write(tmp_path, data)
    adapter = NodeAdapter()
    found = adapter.detect(project)
    assert found is not None
    graph = adapter.parse_constraints(project, found)
    assert {(x.name, x.constraint, x.kind) for x in graph.dependencies} == {
        (NAME, "2.0.0", "runtime"),
        ("checker", "~1.0.0", "dev"),
        ("twice", "2.0.0", "runtime"),
        ("host", "*", "runtime"),
    }


@pytest.mark.parametrize(
    ("script", "declared"),
    [
        ('echo "Error: no test specified" && exit 1', False),
        ("echo 'Error: no test specified' && exit 1", False),
        ("echo Error: no test specified; exit 1", False),
        ('echo "no tests yet"', False),
        ("exit 0", False),
        ("echo 'no test' 1>&2 && exit 0", False),
        ("echo none >&2; exit 1", False),
        ('printf "no tests"', False),
        ("echo a\necho b", False),
        ("echo a\nnode check.js", True),
        ("echo a > /dev/null && node check.js", True),
        ("true", False),
        (":", False),
        ("", False),
        ("echo start && node check.js", True),
        ("node --test", True),
        ("exit 0 || node check.js", True),
        ("true && runner", True),
        ("echo $(node check.js)", True),
        ("echoes", True),
    ],
)
def test_when_a_test_counts_as_declared(
    tmp_path: Path, script: str, declared: bool
) -> None:
    assert declares_test(script) is declared
    project = write(tmp_path, manifest(scripts={"test": f" {script} "}))
    plan = NodeAdapter().commands(project, TARGET)
    assert plan.test == ((("npm", "test"),) if declared else ())
    assert plan.test_status == ("declared" if declared else "none_detected")


def test_only_the_build_and_the_test_script_are_planned(tmp_path: Path) -> None:
    names = "preinstall install postinstall prepare prebuild postbuild pretest posttest"
    project = write(tmp_path, manifest(scripts=dict.fromkeys(names.split(), "node x")))
    plan = NodeAdapter().commands(project, TARGET)
    assert plan.install == (("npm", "install", "--no-package-lock"),)
    assert not plan.build and not plan.test
    write(tmp_path, manifest(scripts={"build": "node build.js", "test": "node t.js"}))
    plan = NodeAdapter().commands(project, TARGET)
    assert plan.build == (("npm", "run", "build"),)


@pytest.mark.parametrize(
    "name",
    [
        ".npmrc",
        ".NPMRC",
        "Yarn.lock",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "bun.lockb",
    ],
)
def test_files_that_change_the_source_of_packages_are_refused(
    tmp_path: Path, name: str
) -> None:
    project = write(tmp_path, manifest())
    (project / name).touch()
    with pytest.raises(NpmProjectError, match="not supported"):
        NodeAdapter().commands(project, TARGET)


@pytest.mark.parametrize(
    "spec",
    [
        "git+https://example.invalid/a.git",
        "https://example.invalid/a.tgz",
        "file:../a",
        "link:../a",
        "npm:other@1.0.0",
        "workspace:*",
        "user/repository",
        "github:user/repository",
        "./local",
        "local.tgz",
        "local.tar.gz ",
        "1.0.0\n",
        1,
        None,
        "1" * 2000,
    ],
)
@pytest.mark.parametrize("section", ["dependencies", "devDependencies"])
def test_dependencies_from_elsewhere_are_refused(
    tmp_path: Path, spec: object, section: str
) -> None:
    project = write(tmp_path, manifest(**{section: {NAME: spec}}))
    with pytest.raises(NpmProjectError, match="Git, files, addresses"):
        NodeAdapter().commands(project, TARGET)


@pytest.mark.parametrize(
    "more",
    [
        {"workspaces": ["a"]},
        {"overrides": {NAME: "1.0.0"}},
        {"dependencies": [NAME]},
        {"dependencies": {"../escape": "1.0.0"}},
        {"dependencies": {"@scope/node_modules": "1.0.0"}},
        {"scripts": ["node x"]},
        {"scripts": {"test": ["node x"]}},
        {"scripts": {"build": 1}},
    ],
)
def test_other_unsupported_manifests(tmp_path: Path, more: dict[str, object]) -> None:
    with pytest.raises(NpmProjectError):
        NodeAdapter().commands(write(tmp_path, manifest(**more)), TARGET)


@pytest.mark.parametrize(
    "data",
    [b"", b"[]", b"{", b'{"a": NaN}', b"\xff", b"[" * 100_000, b" " * (MAX_BYTES + 1)],
)
@pytest.mark.parametrize("name", ["package.json", "package-lock.json"])
def test_damaged_files(tmp_path: Path, data: bytes, name: str) -> None:
    project = write(tmp_path, manifest(), lockfile())
    (project / name).write_bytes(data)
    with pytest.raises(NpmProjectError, match=name):
        NodeAdapter().commands(project, TARGET)


@pytest.mark.parametrize("name", ["package-lock.json", "package.json"])
def test_another_spelling_of_a_file_name_is_refused(tmp_path: Path, name: str) -> None:
    project = write(tmp_path, manifest(), lockfile())
    (project / name).rename(project / "x")
    (project / "x").rename(project / name.title())
    with pytest.raises(NpmProjectError, match="small letters"):
        NodeAdapter().commands(project, TARGET)


def package(**more: object) -> Change:
    return lambda lock, entry: entry.update(more)


def without(key: str) -> Change:
    return lambda lock, entry: entry.pop(key)


def moved(path: str) -> Change:
    return lambda lock, entry: lock["packages"].update({path: entry})


LOCK_ERRORS: dict[str, Change] = {
    "version 1": lambda lock, entry: lock.update(lockfileVersion=1),
    "version 2": lambda lock, entry: lock.update(lockfileVersion=2),
    "version true": lambda lock, entry: lock.update(lockfileVersion=True),
    "version 3.0": lambda lock, entry: lock.update(lockfileVersion=3.0),
    "no packages": lambda lock, entry: lock.pop("packages"),
    "no root": lambda lock, entry: lock["packages"].pop(""),
    "workspaces": lambda lock, entry: lock["packages"][""].update(workspaces=["a"]),
    "root address": lambda lock, entry: lock["packages"][""].update(
        dependencies={NAME: "file:x"}
    ),
    "no hash": without("integrity"),
    "SHA-1": package(integrity="sha1-" + "A" * 27 + "="),
    "SHA-256": package(integrity="sha256-" + "A" * 43 + "="),
    "another kind of hash": package(integrity="sha384-" + HASH.partition("-")[2]),
    "two hashes": package(integrity=f"{HASH} {HASH}"),
    "SHA-1 and SHA-512": package(integrity=f"sha1-{'A' * 27}= {HASH}"),
    "short hash": package(integrity="sha512-AAAA"),
    "line after the hash": package(integrity=f"{HASH}\n"),
    "no address": without("resolved"),
    "other server": package(
        resolved=ENTRY["resolved"].replace("registry.npmjs.org", "example.invalid")
    ),
    "no TLS": package(resolved=ENTRY["resolved"].replace("https", "http")),
    "similar server": package(resolved=ENTRY["resolved"].replace(".org/", ".org.a/")),
    "address of another package": package(
        resolved=ENTRY["resolved"].replace(NAME, "other-widget")
    ),
    "address of another version": package(
        resolved=ENTRY["resolved"].replace("2.0.0", "2.0.1")
    ),
    "git": package(resolved="git+ssh://git@example.invalid/a.git#1"),
    "range": package(version="^2.0.0"),
    "no version": without("version"),
    "link": package(link=True),
    "alias": package(name="other-widget"),
    "bundled": package(inBundle=True),
    "bundles": package(bundleDependencies=["a"]),
    "own lockfile": package(hasShrinkwrap=True),
    "from another lockfile": package(inShrinkwrap=True),
    **{
        f"{section} with address": package(**{section: {"a": "https://x.invalid/a"}})
        for section in ("dependencies", "optionalDependencies", "peerDependencies")
    },
    "list as package": lambda lock, entry: lock["packages"].update(
        {"node_modules/a": []}
    ),
    "path outside": moved(f"../node_modules/{NAME}"),
    "path up": moved(f"node_modules/../{NAME}"),
    "absolute path": moved(f"/node_modules/{NAME}"),
    "workspace path": moved(f"packages/{NAME}"),
    "empty part": moved(f"node_modules//node_modules/{NAME}"),
    "backslash": moved(f"node_modules\\{NAME}"),
}


@pytest.mark.parametrize("name", LOCK_ERRORS)
def test_unsafe_lockfiles_are_refused(tmp_path: Path, name: str) -> None:
    lock = lockfile()
    LOCK_ERRORS[name](lock, lock["packages"][f"node_modules/{NAME}"])
    project = write(tmp_path, manifest(), lock)
    with pytest.raises(NpmProjectError, match=r"package-lock\.json"):
        NodeAdapter().commands(project, TARGET)
