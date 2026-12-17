import hashlib
import json
import os
import re
from pathlib import Path
from time import process_time

import pytest
from pydantic import ValidationError

from reproproof.acquisition import acquire_local
from reproproof.adapters.python import ManifestParseError, PythonAdapter, _case_conflict
from reproproof.conformance import AdapterFixture, check_adapter
from reproproof.contracts import ManifestEdit, RepairResult, TargetSpec
from reproproof.interfaces import EcosystemAdapter, EditRejected, Manifest
from scripts.parse_python import main

ROOT = Path(__file__).resolve().parents[1]
TARGET = TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any")


def test_requirements_preserve_physical_lines_and_parse_supported_syntax(
    tmp_path: Path,
) -> None:
    raw = (
        b"\xef\xbb\xbf# a comment\r\n"
        b"\tAcme_Pkg[fast, docs] >=1.2, \\\r\n"
        b"\t<2 ; (python_version >= '3.10' and sys_platform != \"win32\")  # note\r\n"
        b"acme.pkg==1.9\r\n"
        b"unconstrained\r\n"
        b"filter==2.*; os_name == 'x # y'\r\n"
        b"\r\n"
        b"  -r other.txt  # leave as written\r\n"
        b"thing==1 \\\r\n"
        b"  --hash=sha256:abcd\r\n"
    )
    (tmp_path / "requirements.txt").write_bytes(raw)
    adapter = PythonAdapter()
    report = adapter.parse(tmp_path, Manifest(path="requirements.txt"))
    assert [
        (item.name, item.constraint, item.kind) for item in report.graph.dependencies
    ] == [
        (
            "acme-pkg",
            "[fast,docs]>=1.2,<2; (python_version >= '3.10' and sys_platform != \"win32\")",
            "runtime",
        ),
        ("acme-pkg", "==1.9", "runtime"),
        ("unconstrained", "*", "runtime"),
        ("filter", "==2.*; os_name == 'x # y'", "runtime"),
    ]
    assert [item.line_number for item in report.requirements] == [2, 4, 5, 6]
    assert report.requirements[0].text == raw.decode("utf-8-sig").split("\r\n", 1)[
        1
    ].split("acme.pkg", 1)[0].removesuffix("\r\n")
    assert [(item.line_number, item.text) for item in report.unsupported] == [
        (8, "  -r other.txt  # leave as written"),
        (9, "thing==1 \\\r\n  --hash=sha256:abcd"),
    ]
    assert (
        adapter.parse_constraints(tmp_path, Manifest(path="requirements.txt"))
        == report.graph
    )


@pytest.mark.parametrize(
    "line",
    [
        "-c constraints.txt",
        "-e ../local",
        "--extra-index-url https://example.test/",
        "https://example.test/wheel.whl",
        "git+https://example.test/repo",
        "demo @ https://example.test/wheel.whl",
        "demo>=other",
        "demo; python_version",
        "demo; (python_version == '3.12'",
        "demo; invalid == 'yes'",
        "demo==1 \\",
        "demo>=1,",
        "demo>=1,,",
        "demo~=1",
    ],
)
def test_unsupported_requirements_are_retained_verbatim(
    tmp_path: Path, line: str
) -> None:
    (tmp_path / "requirements.txt").write_bytes(f"\n {line}\n".encode())
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert not report.graph.dependencies
    assert [(row.line_number, row.text) for row in report.unsupported] == [
        (2, f" {line}")
    ]


def test_pyproject_dependencies_and_optional_kinds(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """[project]
dependencies = ["Main_Pkg>=2", "plain", "wheel @ https://example.test/file.whl"]
[project.optional-dependencies]
tests = ["Test_Pkg>=3"]
docs = ["docs"]
build = ["build==1"]
tools = ["ruff"]
speed = ["fast"]
""",
        encoding="utf-8",
    )
    adapter = PythonAdapter()
    manifest = adapter.detect(tmp_path)
    assert manifest == Manifest(path="pyproject.toml")
    report = adapter.parse(tmp_path, manifest)
    assert [(item.name, item.kind) for item in report.graph.dependencies] == [
        ("main-pkg", "runtime"),
        ("plain", "runtime"),
        ("test-pkg", "dev"),
        ("docs", "dev"),
        ("build", "build"),
        ("ruff", "tool"),
        ("fast", "runtime"),
    ]
    assert [item.group for item in report.requirements] == [
        None,
        None,
        "tests",
        "docs",
        "build",
        "tools",
        "speed",
    ]
    assert report.unsupported[0].text == "wheel @ https://example.test/file.whl"
    assert report.unsupported[0].line_number is None
    (tmp_path / "requirements.txt").touch()
    assert adapter.detect(tmp_path) == Manifest(path="requirements.txt")


def test_comment_backslash_does_not_continue_next_requirement(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "requests==2.0 # pinned \\\nnumpy==1.0\n", encoding="utf-8"
    )
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert [dep.name for dep in report.graph.dependencies] == ["requests", "numpy"]
    assert [row.line_number for row in report.requirements] == [1, 2]


@pytest.mark.parametrize(
    ("text", "construct"),
    [
        ('[project]\ndynamic = ["dependencies"]\n', 'dynamic includes "dependencies"'),
        ('[tool.poetry.dependencies]\nexample = "^1"\n', "[tool.poetry.dependencies]"),
        (
            '[build-system]\nrequires = ["backend"]\n',
            "[build-system] without [project]",
        ),
        ("[tool.example]\nvalue = 1\n", "missing [project]"),
        ('[project]\n[dependency-groups]\ntest = ["pytest"]\n', "[dependency-groups]"),
    ],
)
def test_pyproject_reports_unsupported_dependency_metadata(
    tmp_path: Path, text: str, construct: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(text, encoding="utf-8")
    adapter = PythonAdapter()
    manifest = Manifest(path="pyproject.toml")
    report = adapter.parse(tmp_path, manifest)
    assert not report.graph.dependencies
    assert any(construct in entry.text for entry in report.unsupported)
    with pytest.raises(ManifestParseError, match="Dependency metadata is unsupported"):
        adapter.parse_constraints(tmp_path, manifest)


@pytest.mark.parametrize(
    ("line", "name", "constraint"),
    [
        ("requests==2.0\t# pinned", "requests", "==2.0"),
        ("demo>=1,\t<2", "demo", ">=1,<2"),
        ("demo==1\t", "demo", "==1"),
        ("demo\t==1", "demo", "==1"),
    ],
)
def test_requirements_accept_tabs_as_whitespace(
    tmp_path: Path, line: str, name: str, constraint: str
) -> None:
    (tmp_path / "requirements.txt").write_bytes(f"{line}\n".encode())
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert [(dep.name, dep.constraint) for dep in report.graph.dependencies] == [
        (name, constraint)
    ]
    assert [row.text for row in report.requirements] == [line]
    assert not report.unsupported


def test_pyproject_dependencies_accept_tabs_as_whitespace(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["demo\\t>=1"]\n', encoding="utf-8"
    )
    report = PythonAdapter().parse(tmp_path, Manifest(path="pyproject.toml"))
    assert [(dep.name, dep.constraint) for dep in report.graph.dependencies] == [
        ("demo", ">=1")
    ]
    assert [row.text for row in report.requirements] == ["demo\t>=1"]
    assert not report.unsupported


@pytest.mark.parametrize("control", ["\r", "\0", "\v", "\f"])
def test_requirements_retain_other_control_characters_as_unsupported(
    tmp_path: Path, control: str
) -> None:
    line = f"demo{control}>=1"
    (tmp_path / "requirements.txt").write_bytes(f"{line}\n".encode())
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert not report.graph.dependencies
    assert [row.text for row in report.unsupported] == [line]


@pytest.mark.parametrize("control", ["\n", "\r", "\0", "\v", "\f", "\x7f", "\u0085"])
def test_pyproject_dependencies_with_control_characters_are_unsupported(
    tmp_path: Path,
    control: str,
) -> None:
    text = f"demo{control}>=1"
    literal = json.dumps(text)
    (tmp_path / "pyproject.toml").write_text(
        f"[project]\ndependencies = [{literal}]\n", encoding="utf-8"
    )
    report = PythonAdapter().parse(tmp_path, Manifest(path="pyproject.toml"))
    assert not report.graph.dependencies
    assert [entry.text for entry in report.unsupported] == [text]


def test_large_pyproject_dependency_with_escaped_newline_is_fast(
    tmp_path: Path,
) -> None:
    text = "demo" + " " * 16380 + "\n" + " " * 16382 + ">"
    assert len(text) == 32 * 1024
    (tmp_path / "pyproject.toml").write_text(
        f"[project]\ndependencies = [{json.dumps(text)}]\n", encoding="utf-8"
    )
    started = process_time()
    report = PythonAdapter().parse(tmp_path, Manifest(path="pyproject.toml"))
    assert process_time() - started < 0.5
    assert not report.graph.dependencies
    assert [entry.text for entry in report.unsupported] == [text]


def test_long_requirements_are_fast_and_unsupported(tmp_path: Path) -> None:
    oversized = "demo" + " " * 32768 + ">=1"
    malformed = "demo" + " " * 4085 + ";"
    (tmp_path / "requirements.txt").write_text(
        f"{oversized}\n{malformed}\ndemo~=1.2\n", encoding="utf-8"
    )
    started = process_time()
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert process_time() - started < 0.5
    assert [entry.text for entry in report.unsupported] == [oversized, malformed]
    assert [dep.constraint for dep in report.graph.dependencies] == ["~=1.2"]


def test_million_requirements_stop_at_graph_row_limit(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes(b"x\n" * 1_000_000)
    started = process_time()
    with pytest.raises(ManifestParseError, match="4096-row graph limit"):
        PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert process_time() - started < 0.5


def test_requirement_length_limit_is_4096_characters(tmp_path: Path) -> None:
    longest = "x" * 4096
    oversized = longest + "x"
    (tmp_path / "requirements.txt").write_text(
        f"{longest}\n{oversized}\n", encoding="utf-8"
    )
    report = PythonAdapter().parse(tmp_path, Manifest(path="requirements.txt"))
    assert [entry.name for entry in report.graph.dependencies] == [longest]
    assert [entry.text for entry in report.unsupported] == [oversized]


def test_uppercase_manifest_is_not_detected(tmp_path: Path) -> None:
    (tmp_path / "REQUIREMENTS.TXT").write_text("demo==1\n", encoding="utf-8")
    adapter = PythonAdapter()
    assert adapter.detect(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert adapter.detect(tmp_path) == Manifest(path="pyproject.toml")


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("requirements.txt", b"\xffinvalid"),
        ("pyproject.toml", b"[project\n"),
        ("pyproject.toml", b"[project]\ndependencies = [1]\n"),
        ("pyproject.toml", b"[project.optional-dependencies]\ndev = 'demo'\n"),
        ("pyproject.toml", b"project = 7\n"),
    ],
)
def test_unreadable_or_malformed_manifests_raise_typed_error(
    tmp_path: Path, name: str, data: bytes
) -> None:
    (tmp_path / name).write_bytes(data)
    with pytest.raises(ManifestParseError):
        PythonAdapter().parse(tmp_path, Manifest(path=name))


@pytest.mark.parametrize(
    "declaration",
    [
        "none",
        "ini",
        "toml",
        "test-file",
        "dependency",
        "optional",
        "dependency-group",
        "other-config",
    ],
)
def test_commands_use_argument_lists_and_detect_only_declared_tests(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    if declaration == "ini":
        (tmp_path / "pytest.ini").touch()
    elif declaration == "toml":
        (tmp_path / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\n", encoding="utf-8"
        )
    elif declaration == "test-file":
        (tmp_path / "tests" / "unit").mkdir(parents=True)
        (tmp_path / "tests" / "unit" / "test_sample.py").touch()
    elif declaration == "dependency":
        (tmp_path / "pyproject.toml").write_text(
            '[project]\ndependencies = ["PyTest>=8"]\n', encoding="utf-8"
        )
    elif declaration == "optional":
        (tmp_path / "pyproject.toml").write_text(
            '[project.optional-dependencies]\ntest = ["PyTest>=8"]\n', encoding="utf-8"
        )
    elif declaration == "dependency-group":
        (tmp_path / "pyproject.toml").write_text(
            '[project]\n[dependency-groups]\ntest = ["pytest"]\n', encoding="utf-8"
        )
    elif declaration == "other-config":
        (tmp_path / "setup.cfg").write_text("[tool:pytest]\n", encoding="utf-8")
        (tmp_path / "tox.ini").write_text("[pytest]\n", encoding="utf-8")
        (tmp_path / "conftest.py").touch()
    adapter = PythonAdapter()
    plan = adapter.commands(tmp_path, TARGET)
    assert plan.install == (("python", "-m", "pip", "install", "."),)
    declared = declaration in {"ini", "toml", "dependency"}
    assert plan.test == ((("python", "-m", "pytest"),) if declared else ())
    assert plan.test_status == ("declared" if declared else "none_detected")
    (tmp_path / "requirements.txt").touch()
    requirements_plan = adapter.commands(tmp_path, TARGET)
    assert requirements_plan.install == (
        ("python", "-m", "pip", "install", "-r", "requirements.txt"),
    )
    assert requirements_plan.test_status == (
        "declared" if declaration in {"ini", "toml"} else "none_detected"
    )


def test_requirements_pytest_dependency_declares_tests(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("pytest>=8\n", encoding="utf-8")
    assert PythonAdapter().commands(tmp_path, TARGET).test_status == "declared"


def test_invalid_sibling_pyproject_does_not_block_requirements_command_plan(
    tmp_path: Path,
) -> None:
    (tmp_path / "requirements.txt").write_text("demo>=1\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options\n", encoding="utf-8"
    )
    plan = PythonAdapter().commands(tmp_path, TARGET)
    assert plan.install == (
        ("python", "-m", "pip", "install", "-r", "requirements.txt"),
    )
    assert plan.test_status == "none_detected"
    assert plan.test == ()


@pytest.mark.parametrize("pytest_ini", [False, True])
def test_invalid_selected_pyproject_rejects_command_plan(
    tmp_path: Path, pytest_ini: bool
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project\n", encoding="utf-8")
    if pytest_ini:
        (tmp_path / "pytest.ini").touch()
    with pytest.raises(ManifestParseError, match="Invalid pyproject.toml"):
        PythonAdapter().commands(tmp_path, TARGET)


def test_unprobed_profile_cannot_verify_even_with_a_wildcard_job(
    tmp_path: Path,
) -> None:
    target = TargetSpec(os="any", cpu="any", runtime="any", abi="any")
    adapter = PythonAdapter()
    profile = adapter.probe_runtime(tmp_path, target)
    assert set(profile.observed.model_dump().values()) == {"unknown"}
    assert profile.execution == "unknown"
    assert all(item.verdict == "inconclusive" for item in profile.provenance)
    assert "static analysis only" in profile.provenance[0].reference
    assert "no registry queried" in profile.provenance[1].reference
    (tmp_path / "requirements.txt").touch()
    graph = adapter.parse_constraints(tmp_path, Manifest(path="requirements.txt"))
    assert adapter.registry_evidence(graph, target) == ()
    payload = json.loads(
        (ROOT / "docs/contracts/v1/examples/RepairResult.valid.json").read_bytes()
    )
    payload["job"].update(target=target.model_dump(), requested_execution="any")
    payload["execution"].update(
        requested_execution="any",
        execution=profile.execution,
        environment=profile.model_dump(mode="json"),
    )
    with pytest.raises(ValidationError, match="Success requires known execution"):
        RepairResult.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    ("names", "conflict"),
    [
        (["Requirements.txt", "requirements.txt"], False),
        (["Requirements.txt"], True),
        (["pyproject.toml"], False),
        (["requirements.txt"], False),
    ],
    ids=["exact-with-decoy", "variant-only", "available-for-create", "exact-only"],
)
def test_case_conflict_requires_an_absent_exact_name(
    names: list[str], conflict: bool
) -> None:
    assert _case_conflict(names, "requirements.txt") is conflict


def test_edit_exact_case_leaves_case_variant_decoy_untouched(tmp_path: Path) -> None:
    target = tmp_path / "requirements.txt"
    decoy = tmp_path / "Requirements.txt"
    original = b"demo==1\n"
    target.write_bytes(original)
    try:
        with decoy.open("xb") as stream:
            stream.write(b"decoy==1\n")
    except FileExistsError:
        pytest.skip("This filesystem treats case variants as the same file")

    edit = ManifestEdit(
        path=target.name,
        op="replace",
        before_sha256=hashlib.sha256(original).hexdigest(),
        replacement="demo==2\n",
    )
    PythonAdapter().apply_edit(tmp_path, edit, (target.name,))
    assert target.read_bytes() == b"demo==2\n"
    assert decoy.read_bytes() == b"decoy==1\n"


def test_apply_edits_preserve_original_and_reject_invalid_edits(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "requirements.txt").write_bytes(b"demo==1\n")
    copy = acquire_local(project)
    adapter = PythonAdapter()
    path = "requirements.txt"
    digest = hashlib.sha256(b"demo==1\n").hexdigest()
    replacement = ManifestEdit(
        path=path, op="replace", before_sha256=digest, replacement="demo==2\n"
    )
    invalid = (
        (replacement, ()),
        (
            replacement.model_copy(update={"path": "../requirements.txt"}),
            ("../requirements.txt",),
        ),
        (replacement.model_copy(update={"before_sha256": "0" * 64}), (path,)),
        (
            ManifestEdit(path=path, op="create", before_sha256=None, replacement=""),
            (path,),
        ),
    )
    try:
        for edit, allowed in invalid:
            with pytest.raises(EditRejected):
                adapter.apply_edit(copy.workspace, edit, allowed)
            assert (copy.workspace / path).read_bytes() == b"demo==1\n"
        adapter.apply_edit(copy.workspace, replacement, (path,))
        assert (copy.workspace / path).read_bytes() == b"demo==2\n"
        adapter.apply_edit(
            copy.workspace,
            ManifestEdit(
                path="new", op="create", before_sha256=None, replacement="new"
            ),
            ("new",),
        )
        added = copy.workspace / "new"
        assert added.read_bytes() == b"new"
        adapter.apply_edit(
            copy.workspace,
            ManifestEdit(
                path="new",
                op="delete",
                before_sha256=hashlib.sha256(b"new").hexdigest(),
            ),
            ("new",),
        )
        assert not added.exists()
        assert (project / path).read_bytes() == b"demo==1\n"
    finally:
        copy.cleanup()


@pytest.mark.parametrize(
    "case",
    sorted((ROOT / "benchmarks/cases").glob("py-*/case.json")),
    ids=lambda path: path.parent.name,
)
def test_python_adapter_passes_full_conformance(case: Path, tmp_path: Path) -> None:
    metadata = json.loads(case.read_bytes())
    baseline = acquire_local(case.parent / "project", workspace_parent=tmp_path)
    try:
        raw = (baseline.workspace / "requirements.txt").read_text(encoding="utf-8")
        expected: list[tuple[str, str]] = []
        for line in raw.splitlines():
            content = line.partition("#")[0].strip()
            if content:
                pinned = re.fullmatch(r"([a-z][a-z0-9-]*)(==[^\s]+)", content)
                assert pinned is not None
                expected.append((pinned[1], pinned[2]))
        assert expected
        target = metadata["target"]
        adapter: EcosystemAdapter = PythonAdapter()
        report = check_adapter(
            adapter,
            baseline.workspace,
            AdapterFixture(
                "requirements.txt",
                tuple(expected),
                TargetSpec(
                    os=target["os"],
                    cpu=target["cpu"],
                    runtime=target["runtime"],
                    abi="any",
                ),
                tuple(metadata["allowed_edits"]),
            ),
        )
        if os.name == "nt" and report.skipped_probes:
            assert report.skipped_probes == (
                "symlink: Windows denied symlink creation privilege",
            )
        else:
            assert report.skipped_probes == ()
    finally:
        baseline.cleanup()


def test_dev_script_emits_diagnostics_and_graph(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "requirements.txt").write_bytes(b"demo==1\n-r extra.txt\n")
    assert main([str(tmp_path)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["graph"]["dependencies"][0]["name"] == "demo"
    assert output["unsupported"][0] == {
        "text": "-r extra.txt",
        "line_number": 2,
        "group": None,
    }
    assert main([str(tmp_path / "missing")]) == 2
    assert capsys.readouterr().err
