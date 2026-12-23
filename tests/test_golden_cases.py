import copy
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError

from reproproof.cases import CaseSpec
from reproproof.targets import PYTHON_DIGESTS
from scripts import find_wheel_gaps as finder
from scripts import verify_case as verifier

DIGEST = "sha256:" + "a" * 64
BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
PPC_REPAIR = "py-orjson-ppc64le-repair"
PPC_CASES = [
    PPC_REPAIR,
    "py-orjson-ppc64le-compatible",
    "py-pyyaml-ppc64le-unrepairable",
]
ARM_CASES = ["py-psutil-arm64-repair", "py-ormsgpack-arm64-repair"]
PYTHON_CASES = PPC_CASES + ARM_CASES


@pytest.mark.parametrize(
    ("case_id", "outcome", "cpu"),
    [
        (PPC_REPAIR, "repair", "ppc64le"),
        ("py-orjson-ppc64le-compatible", "compatible", "ppc64le"),
        ("py-pyyaml-ppc64le-unrepairable", "unrepairable", "ppc64le"),
        *((case_id, "repair", "arm64") for case_id in ARM_CASES),
    ],
)
def test_python_cases_load_and_verify_local_pins(
    case_id: str, outcome: str, cpu: str
) -> None:
    case = BENCHMARKS / "cases" / case_id
    spec = CaseSpec.model_validate_json((case / "case.json").read_bytes())
    project = case / "project"
    assert spec.id == case_id and spec.outcome_class == outcome
    assert spec.target.label == f"linux/{cpu}"
    assert verifier.pinned_image(spec) == (f"python:3.12.16-slim@{PYTHON_DIGESTS[cpu]}")
    assert (
        verifier.tree_hash(verifier.snapshot(project), spec.executable_files)
        == spec.pins.source_tree_sha256
    )
    for filename, digest in spec.pins.oracle_sha256.items():
        assert hashlib.sha256((case / filename).read_bytes()).hexdigest() == digest
        assert not (project / filename).exists()
    assert spec.oracle.expected_exit_status == 0
    assert spec.expected_failure_class == (
        None if outcome == "compatible" else "NoMatchingDistribution"
    )
    assert spec.allowed_edits == (["requirements.txt"] if outcome == "repair" else [])
    assert bool(spec.negative_patch) is (outcome == "repair")
    if outcome == "repair":
        assert spec.pins.dependency_artifacts == []


@pytest.mark.parametrize("case_id", [PPC_REPAIR, *ARM_CASES])
def test_python_manifest_lists_only_the_repair_patches(case_id: str) -> None:
    manifest = json.loads((BENCHMARKS / "fixes-manifest.json").read_bytes())
    spec = CaseSpec.model_validate_json(
        (BENCHMARKS / "cases" / case_id / "case.json").read_bytes()
    )
    assert spec.negative_patch is not None
    assert set(manifest[case_id]) == {f"{case_id}.patch", spec.negative_patch}
    assert all(
        re.fullmatch(r"[a-f0-9]{64}", digest) for digest in manifest[case_id].values()
    )
    assert "py-orjson-ppc64le-compatible" not in manifest
    assert "py-pyyaml-ppc64le-unrepairable" not in manifest


def test_benchmark_patches_are_untracked() -> None:
    git = shutil.which("git")
    assert git is not None
    root = BENCHMARKS.parent
    tracked = subprocess.run(
        [git, "ls-files", "--", ":(glob)**/*.patch"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert tracked.stdout == ""


@pytest.mark.parametrize("case_id", PYTHON_CASES)
@pytest.mark.parametrize(
    "requirement",
    ["-r external.txt", "demo @ https://example.test/demo", "../demo.whl"],
)
def test_oracle_rejects_unsafe_requirements(
    case_id: str,
    requirement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main = runpy.run_path(str(BENCHMARKS / "cases" / case_id / "oracle.py"))["main"]
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text(requirement, encoding="utf-8")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    assert main() == 2
    assert (
        capsys.readouterr().out.strip() == "REPROPROOF_FAILURE_CLASS=InvalidRequirement"
    )
    run.assert_not_called()


@pytest.mark.parametrize("case_id", PYTHON_CASES)
@pytest.mark.parametrize("connected", [True, False])
def test_oracle_precheck_and_bytecode_policy(
    case_id: str,
    connected: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main = runpy.run_path(str(BENCHMARKS / "cases" / case_id / "oracle.py"))["main"]
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text("demo==1.0", encoding="utf-8")
    expected = '{"ok":true}' if case_id == ARM_CASES[0] else '{"answer":42}'
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0 if connected else 1, "", ""),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, expected + "\n", ""),
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)
    assert main() == (0 if connected else 75)
    precheck = run.call_args_list[0].args[0]
    assert precheck[1:6] == [
        "-m",
        "pip",
        "download",
        "--only-binary=:all:",
        "--no-deps",
    ]
    assert "--no-cache-dir" in precheck and "--dest" in precheck
    if connected:
        assert len(run.call_args_list) == 3
        assert run.call_args_list[1].args[0][1:] == [
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "-r",
            "requirements.txt",
        ]
        assert run.call_args.args[0] == [sys.executable, "-I", "-B", "app.py"]
        assert run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        assert capsys.readouterr().out.strip() == expected
    else:
        assert run.call_count == 1
        assert capsys.readouterr().out.strip() == "INFRASTRUCTURE_ERROR"


@pytest.mark.parametrize("case_id", ARM_CASES)
@pytest.mark.parametrize("wheel_missing", [True, False])
def test_arm64_oracle_rejects_missing_wheel_or_wrong_output(
    case_id: str,
    wheel_missing: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = BENCHMARKS / "cases" / case_id
    main = runpy.run_path(str(case / "oracle.py"))["main"]
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_bytes(
        (case / "project/requirements.txt").read_bytes()
    )
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess(
                [],
                int(wheel_missing),
                "",
                "ERROR: No matching distribution found for demo"
                if wheel_missing
                else "",
            ),
            subprocess.CompletedProcess([], 0, '{"wrong":true}\n', ""),
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)
    assert main() == 1
    assert capsys.readouterr().out == (
        "REPROPROOF_FAILURE_CLASS=NoMatchingDistribution\n" if wheel_missing else ""
    )
    assert run.call_count == (2 if wheel_missing else 3)


@pytest.mark.parametrize(
    ("cpus", "pid_matches"), [(1, True), (None, True), (0, True), (1, False)]
)
def test_psutil_app_checks_cpu_count_and_current_pid(
    cpus: int | None,
    pid_matches: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = os.getpid() if pid_matches else os.getpid() + 1
    monkeypatch.setitem(
        sys.modules,
        "psutil",
        SimpleNamespace(
            cpu_count=lambda: cpus, Process=lambda: SimpleNamespace(pid=pid)
        ),
    )
    main = runpy.run_path(str(BENCHMARKS / "cases" / ARM_CASES[0] / "project/app.py"))[
        "main"
    ]
    if cpus and pid_matches:
        main()
        assert capsys.readouterr().out == '{"ok":true}\n'
    else:
        with pytest.raises(ValueError, match="CPU or process check failed"):
            main()
        assert capsys.readouterr().out == ""


@pytest.mark.parametrize("round_trips", [True, False])
def test_ormsgpack_app_checks_round_trip(
    round_trips: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack = Mock(return_value=b"packed")
    unpack = Mock(return_value={"answer": 42 if round_trips else 0})
    monkeypatch.setitem(
        sys.modules, "ormsgpack", SimpleNamespace(packb=pack, unpackb=unpack)
    )
    main = runpy.run_path(str(BENCHMARKS / "cases" / ARM_CASES[1] / "project/app.py"))[
        "main"
    ]
    if round_trips:
        main()
        assert capsys.readouterr().out == '{"answer":42}\n'
    else:
        with pytest.raises(ValueError, match="Dictionary changed"):
            main()
        assert capsys.readouterr().out == ""
    pack.assert_called_once_with({"answer": 42})
    unpack.assert_called_once_with(b"packed")


def case_data() -> dict[str, object]:
    return {
        "id": "sample-case",
        "ecosystem": "python",
        "outcome_class": "repair",
        "target": {
            "os": "linux",
            "cpu": "ppc64le",
            "runtime": "3.12",
            "label": "linux/ppc64le",
            "image": "python:3.12.16-slim",
        },
        "failure_description": "No compatible wheel",
        "expected_failure_class": "NoWheel",
        "allowed_edits": ["requirements.txt"],
        "executable_files": [],
        "oracle": {
            "files": ["oracle.py"],
            "command": ["python", "{oracle}/oracle.py"],
            "expected_exit_status": 0,
        },
        "pins": {
            "source_tree_sha256": "0" * 64,
            "oracle_sha256": {"oracle.py": hashlib.sha256(b"independent").hexdigest()},
            "dependency_artifacts": [{"filename": "example.whl", "sha256": None}],
            "runner_image_digest": DIGEST,
        },
        "negative_patch": "negative.patch",
        "synthetic": True,
        "notes": "",
    }


def test_case_requires_every_field() -> None:
    data = case_data()
    assert CaseSpec.model_validate(data).synthetic
    for field in data:
        with pytest.raises(ValidationError):
            CaseSpec.model_validate(
                {key: value for key, value in data.items() if key != field}
            )
    for key in ("target", "oracle", "pins"):
        nested = data[key]
        assert isinstance(nested, dict)
        for field in nested:
            incomplete = copy.deepcopy(data)
            incomplete[key] = {
                name: value for name, value in nested.items() if name != field
            }
            with pytest.raises(ValidationError):
                CaseSpec.model_validate(incomplete)
    for field, invalid in (
        ("id", "../sample"),
        ("outcome_class", "unknown"),
        ("synthetic", "true"),
    ):
        with pytest.raises(ValidationError):
            CaseSpec.model_validate({**data, field: invalid})


def test_product_source_cannot_reference_known_fixes() -> None:
    root = Path(__file__).resolve().parents[1]
    exempt = {Path(verifier.__file__).resolve(), Path(__file__).resolve()}
    offenders = [
        path.relative_to(root).as_posix()
        for directory in ("src", "tests", "scripts")
        for path in (root / directory).rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.resolve() not in exempt
        and any(
            needle in path.read_bytes().lower()
            for needle in (b"golden_fixes", b"fixes-dir")
        )
    ]
    assert offenders == []


@pytest.mark.parametrize(
    ("target", "platform"),
    [
        ("linux ppc64le", "manylinux2014_ppc64le"),
        ("linux s390x", "manylinux_2_17_s390x"),
        ("linux riscv64", "manylinux_2_31_riscv64"),
        ("linux armv7", "manylinux_2_17_armv7l"),
        ("windows arm64", "win_arm64"),
        ("macos x86_64", "macosx_10_9_x86_64"),
        ("macos arm64", "macosx_10_9_universal2"),
        ("linux x86_64", "manylinux1_x86_64"),
        ("linux aarch64", "manylinux_2_17_aarch64"),
    ],
)
def test_compatible_wheel_tags(target: str, platform: str) -> None:
    assert finder.wheel_matches(f"demo-1.0-cp312-cp312-{platform}.whl", target, "cp312")
    assert finder.wheel_matches(f"demo-1.0-cp310-abi3-{platform}.whl", target, "cp312")
    assert finder.wheel_matches("demo-1.0-py3-none-any.whl", target, "cp312")
    assert not finder.wheel_matches(
        f"demo-1.0-cp313-cp313-{platform}.whl", target, "cp312"
    )


def test_manylinux_legacy_policy_and_cpu_edges() -> None:
    target = "linux ppc64le"
    assert not finder.wheel_matches(
        "demo-1.0-cp312-cp312-manylinux2010_ppc64le.whl", target, "cp312"
    )
    assert not finder.wheel_matches(
        "demo-1.0-cp312-cp312-manylinux_2_16_ppc64le.whl", target, "cp312"
    )
    assert not finder.wheel_matches(
        "demo-1.0-cp312-cp312-manylinux_2_17_x86_64.whl", target, "cp312"
    )
    assert not finder.wheel_matches(
        "demo-1.0-cp312-cp312-win_amd64.whl", "windows arm64", "cp312"
    )


def artifact(filename: str, *, yanked: bool = False) -> dict[str, object]:
    return {
        "packagetype": "bdist_wheel",
        "filename": filename,
        "digests": {"sha256": "a" * 64},
        "yanked": yanked,
    }


def test_rank_candidates_uses_latest_and_newest_older_compatible_release() -> None:
    old = artifact("demo-1.9-cp312-cp312-manylinux2014_ppc64le.whl")
    latest = artifact("demo-1.11-cp312-cp312-win_amd64.whl")
    candidates = finder.rank_candidates(
        {
            "one-gap": {
                "info": {"version": "1.11"},
                "releases": {"1.11": [latest], "1.9": [old]},
            },
            "two-gaps": {
                "info": {"version": "1.11"},
                "releases": {
                    "1.8": [artifact("demo-1.8-py3-none-any.whl")],
                    "1.9": [old],
                    "1.10": [
                        artifact("demo-1.10-py3-none-any.whl", yanked=True),
                        {"packagetype": "sdist"},
                    ],
                    "1.11": [latest],
                },
            },
            "compatible": {"info": {"version": "1.9"}, "releases": {"1.9": [old]}},
            "no-old-wheel": {
                "info": {"version": "1.11"},
                "releases": {"1.11": [latest]},
            },
        },
        "linux ppc64le",
        "cp312",
    )
    assert [item["package"] for item in candidates] == ["two-gaps", "one-gap"]
    first = candidates[0]
    assert first["newest_older_version_with_wheel"] == "1.9"
    assert first["versions_in_gap"] == ["1.10", "1.11"]
    assert first["gap_range"] == ">1.9,<=1.11"
    assert first["older_compatible_wheels"] == [
        {"filename": old["filename"], "sha256": "a" * 64}
    ]
    assert "latest_wheels" not in first
    assert (
        first["latest_wheel_count"] == first["latest_other_platform_wheel_count"] == 1
    )


def test_latest_count_omits_other_platform_field_for_abi_only_gap() -> None:
    releases = {
        "1.0": [artifact("demo-1.0-py3-none-any.whl")],
        "2.0": [artifact("demo-2.0-cp313-cp313-manylinux_2_17_ppc64le.whl")],
    }
    (candidate,) = finder.rank_candidates(
        {"demo": {"releases": releases}}, "linux ppc64le", "cp312"
    )
    assert candidate["latest_wheel_count"] == 1
    assert "latest_other_platform_wheel_count" not in candidate


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (
            finder.WheelPolicy(),
            {"other-cpu": 2, "yanked": 1, "prerelease": 1, "none-eligible": 0},
        ),
        (
            finder.WheelPolicy(include_yanked=True),
            {"other-cpu": 2, "prerelease": 1, "none-eligible": 0},
        ),
        (finder.WheelPolicy(include_prereleases=True), {"other-cpu": 2, "yanked": 1}),
    ],
)
def test_never_available_uses_the_candidate_release_policy(
    policy: finder.WheelPolicy, expected: dict[str, int]
) -> None:
    stable = {"2.0": [artifact("demo-2.0-cp312-cp312-manylinux_2_17_x86_64.whl")]}
    prerelease = {"1.5rc1": [artifact("demo-1.5rc1-py3-none-any.whl")]}
    packages = {
        "other-cpu": {
            "releases": {
                **stable,
                "1.0": [artifact("demo-1.0-cp312-cp312-manylinux_2_17_aarch64.whl")],
            }
        },
        "yanked": {
            "releases": {
                **stable,
                "1.0": [artifact("demo-1.0-py3-none-any.whl", yanked=True)],
            }
        },
        "prerelease": {"releases": {**stable, **prerelease}},
        "none-eligible": {"releases": prerelease},
        "available": {"releases": {"2.0": [artifact("demo-2.0-py3-none-any.whl")]}},
    }
    unavailable: list[dict[str, object]] = []
    candidates = finder.rank_candidates(
        packages, "linux ppc64le", "cp312", policy, never_available=unavailable
    )
    assert unavailable == [
        {
            "package": name,
            "releases_checked": count,
            "latest_version": "2.0" if count else None,
        }
        for name, count in expected.items()
    ]
    assert {candidate["package"] for candidate in candidates} == (
        ({"yanked"} if policy.include_yanked else set())
        | ({"prerelease"} if policy.include_prereleases else set())
    )


def test_packages_file_combines_names_and_cli_reports_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "packages list.txt"
    path.write_text(
        "# packages\n\nPyYAML # platform dependency\nnumpy\n", encoding="utf-8-sig"
    )
    assert finder.package_names([], None) == list(finder.DEFAULT_PACKAGES)
    assert finder.package_names([], path) == ["PyYAML", "numpy"]
    fetch = Mock(
        return_value=({"numpy": {"releases": {"2.0": [{"packagetype": "sdist"}]}}}, {})
    )
    monkeypatch.setattr(finder, "read_metadata", fetch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "find_wheel_gaps.py",
            "cffi",
            "--packages-file",
            str(path),
            "scipy",
            "--target",
            "linux ppc64le",
        ],
    )

    finder.main()

    fetch.assert_called_once_with(["cffi", "scipy", "PyYAML", "numpy"])
    report = json.loads(capsys.readouterr().out)
    assert report["candidates"] == []
    assert report["never_available"] == [
        {"package": "numpy", "releases_checked": 1, "latest_version": "2.0"},
    ]


def test_metadata_fetch_uses_one_get_per_normalized_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"info": {"version": "1.0"}, "releases": {}})

    real_client = httpx.Client
    monkeypatch.setattr(
        finder.httpx,
        "Client",
        lambda **kwargs: real_client(
            **{**kwargs, "transport": httpx.MockTransport(respond)}
        ),
    )
    packages, errors = finder.read_metadata(["PyYAML", "pyyaml", "numpy"])
    assert set(packages) == {"pyyaml", "numpy"} and not errors
    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", "https://pypi.org/pypi/pyyaml/json"),
        ("GET", "https://pypi.org/pypi/numpy/json"),
    ]


def test_case_requires_negative_patch_digest_and_isolated_oracle() -> None:
    data = case_data()
    with pytest.raises(ValidationError, match="exclude oracle"):
        CaseSpec.model_validate({**data, "allowed_edits": ["ORACLE.py"]})
    with pytest.raises(ValidationError, match="distinct negative patch"):
        CaseSpec.model_validate({**data, "negative_patch": "sample-case.patch"})
    pins = data["pins"]
    assert isinstance(pins, dict)
    with pytest.raises(ValidationError, match="image digest"):
        CaseSpec.model_validate({**data, "pins": {**pins, "runner_image_digest": None}})


def test_libc_and_system_version_caps() -> None:
    musl = "demo-1.0-cp312-cp312-musllinux_1_2_aarch64.whl"
    gnu = "demo-1.0-cp312-cp312-manylinux_2_36_aarch64.whl"
    target = "linux aarch64"
    assert not finder.wheel_matches(musl, target, "cp312")
    assert finder.wheel_matches(musl, target, "cp312", finder.WheelPolicy(libc="musl"))
    assert finder.wheel_matches(gnu, target, "cp312")
    assert not finder.wheel_matches(
        gnu, target, "cp312", finder.WheelPolicy(libc="musl")
    )
    assert not finder.wheel_matches(gnu.replace("_36_", "_37_"), target, "cp312")
    assert not finder.wheel_matches(
        "demo-1.0-cp312-cp312-macosx_16_0_arm64.whl", "macos arm64", "cp312"
    )
    assert finder.wheel_matches(
        "demo-1.0-cp312-cp312-macosx_16_0_arm64.whl",
        "macos arm64",
        "cp312",
        finder.WheelPolicy(max_macos=(16, 0)),
    )


def test_release_policy_and_invalid_version_continue() -> None:
    metadata = {
        "info": {"version": "ignored-invalid-version"},
        "releases": {
            "1.0": [artifact("demo-1.0-py3-none-any.whl")],
            "1.1rc1": [artifact("demo-1.1rc1-py3-none-any.whl")],
            "1.2.dev1": [artifact("demo-1.2.dev1-py3-none-any.whl")],
            "1.5": [artifact("demo-1.5-py3-none-any.whl", yanked=True)],
            "2.0": [{"packagetype": "sdist"}],
            "3.0rc1": [{"packagetype": "sdist"}],
        },
    }
    errors: dict[str, str] = {}
    skipped: dict[str, list[str]] = {}
    releases = metadata["releases"]
    assert isinstance(releases, dict)
    releases["not-a-version"] = []
    result = finder.rank_candidates(
        {"good": metadata},
        "linux aarch64",
        "cp312",
        errors=errors,
        skipped_releases=skipped,
    )
    assert errors == {} and skipped == {"good": ["not-a-version"]}
    assert result[0]["package"] == "good" and result[0]["latest_version"] == "2.0"
    assert result[0]["newest_older_version_with_wheel"] == "1.0"
    assert result[0]["versions_in_gap"] == ["2.0"]
    opt_in = finder.rank_candidates(
        {"good": metadata},
        "linux aarch64",
        "cp312",
        finder.WheelPolicy(include_prereleases=True),
    )
    assert opt_in[0]["latest_version"] == "3.0rc1"
    assert opt_in[0]["newest_older_version_with_wheel"] == "1.2.dev1"
    yanked = finder.rank_candidates(
        {"good": metadata},
        "linux aarch64",
        "cp312",
        finder.WheelPolicy(include_yanked=True),
    )
    assert yanked[0]["latest_version"] == "2.0"
    assert yanked[0]["newest_older_version_with_wheel"] == "1.5"


@pytest.fixture
def local_case(tmp_path: Path) -> tuple[CaseSpec, Path, Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "requirements.txt").write_text("old", encoding="utf-8")
    (tmp_path / "oracle.py").write_text("independent", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    patches = {"sample-case.patch": b"positive", "negative.patch": b"negative"}
    for filename, contents in patches.items():
        (private / filename).write_bytes(contents)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "sample-case": {
                    name: hashlib.sha256(content).hexdigest()
                    for name, content in patches.items()
                }
            }
        ),
        encoding="utf-8",
    )
    spec = CaseSpec.model_validate(case_data())
    spec.pins.source_tree_sha256 = verifier.tree_hash(
        verifier.snapshot(project), spec.executable_files
    )
    return spec, project, private, manifest


def test_patch_hash_or_missing_patch_rejected_before_docker(
    local_case: tuple[CaseSpec, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, project, private, manifest = local_case
    run = Mock()
    monkeypatch.setattr(verifier.subprocess, "run", run)
    (private / "negative.patch").write_bytes(b"tampered")
    assert (
        verifier.verify(spec, project, private, manifest, "docker")["error_class"]
        == "PatchHashMismatch"
    )
    (private / "negative.patch").unlink()
    assert (
        verifier.verify(spec, project, private, manifest, "docker")["error_class"]
        == "MissingPatch"
    )
    run.assert_not_called()


def test_modified_oracle_is_rejected_before_docker(
    local_case: tuple[CaseSpec, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, project, _, _ = local_case
    (project.parent / "oracle.py").write_bytes(b"changed")
    run = Mock()
    monkeypatch.setattr(verifier.subprocess, "run", run)
    assert verifier.verify(*local_case, "docker")["error_class"] == "OracleHashMismatch"
    run.assert_not_called()


def test_missing_oracle_pin_fails_validation() -> None:
    data = case_data()
    pins = data["pins"]
    assert isinstance(pins, dict)
    with pytest.raises(ValidationError, match="Pin exactly"):
        CaseSpec.model_validate({**data, "pins": {**pins, "oracle_sha256": {}}})


@pytest.mark.parametrize("source", ["argument", "environment", "missing"])
def test_verifier_requires_explicit_private_directory(
    source: str,
    local_case: tuple[CaseSpec, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spec, _, private, _ = local_case
    root = tmp_path / "repo"
    case = root / "benchmarks" / "cases" / spec.id
    case.mkdir(parents=True)
    (case / "case.json").write_text(spec.model_dump_json(), encoding="utf-8")
    argv = ["verify_case.py", spec.id]
    monkeypatch.delenv("REPROPROOF_GOLDEN_FIXES", raising=False)
    if source == "argument":
        argv.extend(["--fixes-dir", str(private)])
        monkeypatch.setenv("REPROPROOF_GOLDEN_FIXES", str(root / "must-not-use"))
    elif source == "environment":
        monkeypatch.setenv("REPROPROOF_GOLDEN_FIXES", str(private))
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(verifier, "ROOT", root)
    monkeypatch.setattr(verifier.shutil, "which", Mock(return_value="docker"))
    verify = Mock(return_value={"success": True})
    monkeypatch.setattr(verifier, "verify", verify)

    if source == "missing":
        with pytest.raises(SystemExit) as error:
            verifier.main()
        assert error.value.code == 2
        verify.assert_not_called()
    else:
        assert verifier.main() == 0
        verify.assert_called_once_with(
            spec,
            case / "project",
            private,
            root / "benchmarks" / "fixes-manifest.json",
            "docker",
        )


def test_internal_patch_directory_is_rejected(
    local_case: tuple[CaseSpec, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, project, private, manifest = local_case
    monkeypatch.setattr(verifier, "ROOT", private.parent)
    execute = Mock()
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    assert (
        verifier.verify(spec, project, private, manifest, "docker")["error_class"]
        == "MissingPatch"
    )
    execute.assert_not_called()


@pytest.mark.parametrize(
    ("outcome", "steps", "labels", "expected"),
    [
        (
            "repair",
            [(1, "NoWheel"), (1, "NoWheel"), (0, None), (0, None), (1, "NoWheel")],
            ["baseline-1", "baseline-2", "fix-1", "fix-2", "negative"],
            "passed",
        ),
        ("compatible", [(0, None), (0, None)], ["baseline-1", "baseline-2"], "passed"),
        (
            "unrepairable",
            [(1, "NoWheel"), (1, "NoWheel")],
            ["baseline-1", "baseline-2"],
            "passed",
        ),
        ("repair", [(75, None)], ["baseline-1"], "InfrastructureError"),
    ],
)
def test_verifier_stdout_json(
    outcome: str,
    steps: list[tuple[int, str | None]],
    labels: list[str],
    expected: str,
    local_case: tuple[CaseSpec, Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec, project, _, _ = local_case
    if outcome != "repair":
        spec = CaseSpec.model_validate(
            {**spec.model_dump(), "outcome_class": outcome, "allowed_edits": []}
        )
    root = tmp_path / "repo"
    case = root / "benchmarks" / "cases" / spec.id
    case.mkdir(parents=True)
    shutil.copytree(project, case / "project")
    shutil.copyfile(project.parent / "oracle.py", case / "oracle.py")
    (case / "case.json").write_text(spec.model_dump_json(), encoding="utf-8")
    private = tmp_path / "private-path-must-not-leak"
    argv = (
        ["verify_case.py", spec.id, "--fixes-dir", str(private)]
        if outcome == "repair"
        else ["verify_case.py", spec.id]
    )
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.delenv("REPROPROOF_GOLDEN_FIXES", raising=False)
    monkeypatch.setattr(verifier, "ROOT", root)
    monkeypatch.setattr(verifier.shutil, "which", Mock(return_value="docker"))
    monkeypatch.setattr(
        verifier,
        "authenticated_patches",
        Mock(return_value=(b"private patch", b"negative patch")),
    )
    monkeypatch.setattr(verifier, "apply_patch", Mock())
    monkeypatch.setattr(verifier.subprocess, "run", Mock())
    monkeypatch.setattr(
        verifier,
        "run_docker",
        Mock(
            side_effect=[
                verifier.Observation(
                    code,
                    failure,
                    1.25,
                    "InfrastructureError" if code == 75 else None,
                    True,
                )
                for code, failure in steps
            ]
        ),
    )

    assert verifier.main() == (0 if expected == "passed" else 1)
    stdout = capsys.readouterr().out
    result = json.loads(stdout)
    assert set(result) == {
        "case_id",
        "outcome_class",
        "result",
        "target",
        "runner_image",
        "timestamp_utc",
        "runs",
    }
    assert result["case_id"] == spec.id
    assert result["outcome_class"] == outcome and result["result"] == expected
    assert result["target"] == spec.target.model_dump()
    assert result["runner_image"] == f"{spec.target.image}@{DIGEST}"
    assert result["timestamp_utc"].endswith("+00:00")
    assert result["runs"] == [
        {
            "label": label,
            "exit_code": code,
            "failure_class": failure,
            "duration_seconds": 1.25,
            "cleanup_confirmed": True,
        }
        for label, (code, failure) in zip(labels, steps, strict=True)
    ]
    assert (
        private.name not in stdout
        and "private patch" not in stdout
        and ".patch" not in stdout
    )


def test_patch_touching_oracle_rejected_before_apply_or_docker(
    local_case: tuple[CaseSpec, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = Mock(
        return_value=subprocess.CompletedProcess([], 0, stdout=b"1\t1\toracle.py\0")
    )
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    assert verifier.verify(*local_case, "docker")["error_class"] == "DisallowedEdit"
    assert execute.call_count == 1
    assert "--numstat" in execute.call_args.args[0]


def test_source_hash_is_independent_of_host_permission_reporting() -> None:
    contents = hashlib.sha256(b"same\r\ncontent\n").hexdigest()
    windows = {"nested/script.sh": (contents, 0o666)}
    linux = {"nested/script.sh": (contents, 0o751)}
    executable = ["nested/script.sh"]
    expected = hashlib.sha256(
        f"{contents}  0755  nested/script.sh\n".encode()
    ).hexdigest()
    assert verifier.tree_hash(windows, executable) == expected
    assert verifier.tree_hash(linux, executable) == expected
    assert verifier.tree_hash(linux, []) != expected


@pytest.mark.parametrize(
    ("second", "positive", "negative", "error"),
    [
        (
            verifier.Observation(1, "NoWheel"),
            verifier.Observation(0),
            verifier.Observation(1, "NoWheel"),
            None,
        ),
        (
            verifier.Observation(1, "OtherClass"),
            verifier.Observation(0),
            verifier.Observation(1),
            "BaselineMismatch",
        ),
        (
            verifier.Observation(0),
            verifier.Observation(0),
            verifier.Observation(1),
            "BaselineMismatch",
        ),
        (
            verifier.Observation(1, "NoWheel"),
            verifier.Observation(2),
            verifier.Observation(1),
            "OracleMismatch",
        ),
        (
            verifier.Observation(1, "NoWheel"),
            verifier.Observation(0),
            verifier.Observation(0),
            "NegativeControlMismatch",
        ),
        (
            verifier.Observation(1, "NoWheel"),
            verifier.Observation(0),
            verifier.Observation(1, "OtherClass"),
            "NegativeControlMismatch",
        ),
        (
            verifier.Observation(1, "NoWheel"),
            verifier.Observation(0),
            verifier.Observation(75, error_class="InfrastructureError"),
            "InfrastructureError",
        ),
    ],
)
def test_verifier_uses_clean_copies_and_checks_both_oracle_results(
    local_case: tuple[CaseSpec, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    second: verifier.Observation,
    positive: verifier.Observation,
    negative: verifier.Observation,
    error: str | None,
) -> None:
    _, project, _, _ = local_case
    runs = iter(
        [
            verifier.Observation(1, "NoWheel"),
            second,
            verifier.Observation(0),
            positive,
            negative,
        ]
    )
    paths: list[Path] = []

    def run(
        _docker: str, case: CaseSpec, path: Path, oracle: Path, image: str
    ) -> verifier.Observation:
        paths.append(path)
        expected = ("old", "old", "positive", "positive", "negative")[len(paths) - 1]
        assert (path / "requirements.txt").read_text(encoding="utf-8") == expected
        assert not (path / "run-output").exists()
        (path / "run-output").touch()
        assert case.oracle.command == ["python", "{oracle}/oracle.py"]
        assert (oracle / "oracle.py").read_text(encoding="utf-8") == "independent"
        pull.assert_called_once()
        return next(runs)

    def apply(
        project: Path, patch: bytes, _allowed: list[str], _original: object
    ) -> None:
        path = project / "requirements.txt"
        assert path.read_text(encoding="utf-8") == "old"
        path.write_bytes(patch)

    pull = Mock()
    monkeypatch.setattr(verifier, "run_docker", run)
    monkeypatch.setattr(verifier, "apply_patch", apply)
    monkeypatch.setattr(verifier.subprocess, "run", pull)
    result = verifier.verify(*local_case, "docker")
    assert result["error_class"] == error
    assert result["success"] is (error is None)
    assert len(set(paths)) == {"BaselineMismatch": 2, "OracleMismatch": 4}.get(
        error or "", 5
    )
    assert (project / "requirements.txt").read_text(encoding="utf-8") == "old"
    assert pull.call_args.args[0] == [
        "docker",
        "pull",
        "--platform",
        "linux/ppc64le",
        f"python:3.12.16-slim@{DIGEST}",
    ]


@pytest.mark.parametrize(
    ("outcome", "observations", "error"),
    [
        ("compatible", [verifier.Observation(0), verifier.Observation(0)], None),
        (
            "compatible",
            [verifier.Observation(0), verifier.Observation(1, "NoWheel")],
            "BaselineMismatch",
        ),
        (
            "unrepairable",
            [verifier.Observation(1, "NoWheel"), verifier.Observation(1, "NoWheel")],
            None,
        ),
        (
            "unrepairable",
            [verifier.Observation(1, "NoWheel"), verifier.Observation(1, "Different")],
            "BaselineMismatch",
        ),
        (
            "compatible",
            [verifier.Observation(75, error_class="InfrastructureError")],
            "InfrastructureError",
        ),
    ],
)
def test_nonrepair_verification_never_reads_patches(
    local_case: tuple[CaseSpec, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["compatible", "unrepairable"],
    observations: list[verifier.Observation],
    error: str | None,
) -> None:
    spec, project, _, manifest = local_case
    spec.outcome_class = outcome
    spec.allowed_edits = []
    auth = Mock()
    run = Mock(side_effect=observations)
    monkeypatch.setattr(verifier, "authenticated_patches", auth)
    monkeypatch.setattr(verifier, "run_docker", run)
    monkeypatch.setattr(verifier.subprocess, "run", Mock())
    result = verifier.verify(spec, project, None, manifest, "docker")
    auth.assert_not_called()
    assert result["error_class"] == error
    assert result["success"] is (error is None)
    assert run.call_count == len(observations)
    assert result["repaired"] == [] and result["negative"] is None


def test_unrepairable_with_allowed_edits_is_rejected(
    local_case: tuple[CaseSpec, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, project, _, manifest = local_case
    spec.outcome_class = "unrepairable"
    run = Mock()
    monkeypatch.setattr(verifier.subprocess, "run", run)
    assert (
        verifier.verify(spec, project, None, manifest, "docker")["error_class"]
        == "DisallowedEdit"
    )
    run.assert_not_called()


def test_infrastructure_marker_is_not_an_oracle_failure_class() -> None:
    observed = verifier.parse_observation(
        "token INFRASTRUCTURE_ERROR\ntoken EXIT 75\n", "token"
    )
    assert observed.error_class == "InfrastructureError"
    assert observed.failure_class is None
    assert observed.exit_status == 75


def test_docker_copies_project_and_reads_only_tagged_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "a" * 32
    monkeypatch.setattr(verifier, "uuid4", Mock(return_value=Mock(hex=token)))
    execute = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout=""),
            subprocess.CompletedProcess([], 0, stdout=""),
            subprocess.CompletedProcess([], 0, stdout=""),
            subprocess.CompletedProcess(
                [], 0, stdout=f"EXIT 0\n{token} CLASS NoWheel\n{token} EXIT 1\n"
            ),
            subprocess.CompletedProcess([], 0),
        ]
    )
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    result = verifier.run_docker(
        "docker",
        CaseSpec.model_validate(case_data()),
        tmp_path,
        tmp_path / "oracle",
        f"python@{DIGEST}",
    )
    create, transfer, copy_oracle, start, cleanup = [
        call.args[0] for call in execute.call_args_list
    ]
    name = f"reproproof-s5-{token}"
    assert create == [
        "docker",
        "create",
        "--rm",
        "--name",
        name,
        "--platform",
        "linux/ppc64le",
        "--memory",
        "2g",
        "--memory-swap",
        "2g",
        "--cpus",
        "2",
        "--pids-limit",
        "256",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--pull=never",
        "--workdir",
        f"/tmp/{name}",
        "--entrypoint",
        "/bin/sh",
        f"python@{DIGEST}",
        "-c",
        verifier.WRAPPER,
        "reproproof-oracle",
        token,
        "python",
        f"/tmp/{name}-oracle/oracle.py",
    ]
    assert not {"-v", "--volume", "--mount", "--privileged", "--network"}.intersection(
        create
    )
    assert transfer == [
        "docker",
        "cp",
        f"{tmp_path}/.",
        f"reproproof-s5-{token}:/tmp/reproproof-s5-{token}",
    ]
    assert copy_oracle == [
        "docker",
        "cp",
        f"{tmp_path / 'oracle'}/.",
        f"{name}:/tmp/{name}-oracle",
    ]
    assert start == ["docker", "start", "-a", f"reproproof-s5-{token}"]
    assert cleanup == ["docker", "rm", "-f", f"reproproof-s5-{token}"]
    assert result.exit_status == 1 and result.failure_class == "NoWheel"
    assert result.error_class is None and result.seconds is not None
    assert result.cleanup_confirmed is True


def test_timed_out_container_records_failed_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    execute = Mock(
        side_effect=[
            subprocess.TimeoutExpired("docker", 600),
            subprocess.CompletedProcess([], 1, stderr="daemon unavailable"),
            subprocess.CompletedProcess([], 0, stderr=""),
        ]
    )
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    observed = verifier.run_docker(
        "docker",
        CaseSpec.model_validate(case_data()),
        tmp_path,
        tmp_path / "oracle",
        f"python@{DIGEST}",
    )
    assert observed.error_class == "TimeoutExpired"
    assert observed.cleanup_confirmed is False
    assert execute.call_args.args[0][1:3] == ["container", "inspect"]


@pytest.mark.parametrize(
    "message",
    [
        "Error response from daemon: removal of container test is already in progress",
        "Error response from daemon: No such container: test",
    ],
)
def test_cleanup_accepts_docker_removal_messages(
    monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    execute = Mock(return_value=subprocess.CompletedProcess([], 1, stderr=message))
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    assert verifier.cleanup_container("docker", "test")
    execute.assert_called_once()


def test_inspect_confirms_container_was_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 1, stderr="unknown failure"),
            subprocess.CompletedProcess([], 1, stderr="Error: No such object: test"),
        ]
    )
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    assert verifier.cleanup_container("docker", "test")
    assert [call.args[0] for call in execute.call_args_list] == [
        ["docker", "rm", "-f", "test"],
        ["docker", "container", "inspect", "test"],
    ]


def test_interrupt_removes_container_and_propagates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    execute = Mock(
        side_effect=[KeyboardInterrupt(), subprocess.CompletedProcess([], 0)]
    )
    monkeypatch.setattr(verifier.subprocess, "run", execute)
    with pytest.raises(KeyboardInterrupt):
        verifier.run_docker(
            "docker",
            CaseSpec.model_validate(case_data()),
            tmp_path,
            tmp_path / "oracle",
            f"python@{DIGEST}",
        )
    create, remove = [call.args[0] for call in execute.call_args_list]
    assert remove == ["docker", "rm", "-f", create[create.index("--name") + 1]]


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("passed_baselines", [0, 2])
def test_verification_stops_on_first_run_error_or_interrupt(
    local_case: tuple[CaseSpec, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
    passed_baselines: int,
) -> None:
    final = (
        KeyboardInterrupt()
        if interrupted
        else verifier.Observation(error_class="CleanupFailed")
    )
    run = Mock(
        side_effect=[verifier.Observation(1, "NoWheel")] * passed_baselines + [final]
    )
    monkeypatch.setattr(verifier, "run_docker", run)
    monkeypatch.setattr(verifier, "apply_patch", Mock())
    monkeypatch.setattr(verifier.subprocess, "run", Mock())
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            verifier.verify(*local_case, "docker")
    else:
        report = verifier.verify(*local_case, "docker")
        assert report["error_class"] == "CleanupFailed"
        assert report["negative"] is None
    assert run.call_count == passed_baselines + 1
