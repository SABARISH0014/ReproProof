import ast
import json
import re
from pathlib import Path
from time import process_time
from typing import Any

import pytest

from reproproof.classifier import MAX_EXCERPT, MAX_LOG_BYTES, classify
from reproproof.contracts import ExecutionResult, JobState
from reproproof.credential_patterns import contains_credentials
from scripts.classify_log import main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures/classifier"
LABELS = json.loads((FIXTURES / "labels.json").read_bytes())
REQUIREMENT_MISS = (
    "ERROR: Could not find a version that satisfies the requirement Sample_Widget==1.2"
)
MISS = REQUIREMENT_MISS + " (from versions: 1.0)"


def failed(
    log: str, code: int | None, *, failure_class: str = "ProcessFailure"
) -> ExecutionResult:
    return ExecutionResult(
        job_id="synthetic",
        state=JobState.FAILURE,
        input_sha256="a" * 64,
        source_tree_sha256="b" * 64,
        requested_execution="any",
        execution="unknown",
        exit_code=code,
        failure_class=failure_class,
        logs=log,
    )


@pytest.mark.parametrize("label", LABELS, ids=lambda label: label["file"])
def test_labelled_logs(label: dict[str, Any]) -> None:
    raw = (FIXTURES / label["file"]).read_bytes()
    raw += b"WARNING: synthetic padding for bounded analysis\n" * label.get(
        "warning_padding", 0
    )
    source = failed(raw.decode(), label["exit_code"]) if "exit_code" in label else raw
    result = classify(source, "python")
    assert (result.category, result.confidence) == (
        label["category"],
        label["confidence"],
    )
    assert result.rule_id == label["rule_id"]
    if "assignment_value" in label:
        assert label["assignment_value"] not in result.excerpt
        assert "[redacted]" in result.excerpt
        assert "sample-token==1.0" in result.excerpt
    assert label["origin"] in {"real", "synthetic"}
    if label["origin"] == "real":
        assert isinstance(label["truncated"], bool)
        requirement = re.search(
            rb"^(?:Collecting |ERROR: .*?requirement )([a-zA-Z0-9._-]+)==",
            raw,
            re.MULTILINE,
        )
        assert requirement is not None
        assert (
            result.package
            == re.sub(r"[-_.]+", "-", requirement[1].decode("ascii")).lower()
        )


def test_every_fixture_has_a_label() -> None:
    assert {
        path.relative_to(FIXTURES).as_posix() for path in FIXTURES.rglob("*.log")
    } == {label["file"] for label in LABELS}


@pytest.mark.parametrize("package", ["sample-token", "sample-password"])
def test_excerpt_preserves_pins_ending_in_assignment_keywords(package: str) -> None:
    requirement = f"{package}==9.9"
    log = (
        f"ERROR: Could not find a version that satisfies the requirement {requirement}"
        " (from versions: 9.8)\n"
        f"ERROR: No matching distribution found for {requirement}"
    )
    result = classify(log, "python")
    assert result.package == package and result.category == "version"
    assert requirement in result.excerpt and "[redacted]" not in result.excerpt


def test_precedence_keeps_lower_specificity_matches() -> None:
    runtime = "ERROR: Package 'Sample_Widget' requires a different Python: 3.11.9 not in '>=3.12'"
    result = classify(f"{MISS}\n{runtime}", "python")
    assert result.category == "runtime"
    assert result.rule_id == "pip.python-incompatible"
    assert result.package == "sample-widget"
    assert result.other_candidates == ("version",)
    assert result.excerpt == runtime


def test_ambiguity_reports_both_categories_regardless_of_order() -> None:
    raw = (FIXTURES / "mixed.log").read_bytes().splitlines()
    results = []
    for log in (raw, raw[::-1]):
        result = classify(b"\n".join(log), "python")
        results.append(result)
        assert result.category == "unknown"
        assert result.confidence == "low"
        assert result.rule_id == "evidence.ambiguous"
        assert set(result.other_candidates) == {"platform", "runtime"}
        assert "supported wheel" in result.excerpt
        assert "requires a different Python" in result.excerpt
    assert results[0] == results[1]


def test_ignored_versions_without_resolver_miss_are_insufficient() -> None:
    log = "ERROR: Ignored the following versions that require a different python version: 1.0 Requires-Python >=3.12"
    assert classify(log, "python").rule_id == "evidence.insufficient"


def test_ignored_unrelated_versions_do_not_explain_a_missing_pin() -> None:
    log = "ERROR: Ignored the following versions that require a different python version: 9.1 Requires-Python >=3.12"
    result = classify(
        f"{log}\n{MISS}\nERROR: No matching distribution found for sample-widget==1.2",
        "python",
    )
    assert result.category == "version"
    assert result.other_candidates == ()


def test_ignored_pin_must_match_both_resolver_package_names() -> None:
    ignored = "ERROR: Ignored the following versions that require a different python version: 1.2 Requires-Python >=3.12"
    log = f"{ignored}\n{REQUIREMENT_MISS} (from versions: none)\nERROR: No matching distribution found for other-widget==1.2"
    result = classify(log, "python")
    assert result.rule_id == "evidence.no-distributions"
    assert result.other_candidates == ("version", "platform")


@pytest.mark.parametrize("filename", ["compiler-probe.log", "linker-probe.log"])
def test_final_resolver_miss_keeps_earlier_probe_only_as_candidate(
    filename: str,
) -> None:
    result = classify((FIXTURES / filename).read_bytes(), "python")
    assert (result.category, result.confidence, result.other_candidates) == (
        "version",
        "medium",
        ("build",),
    )


def test_final_build_wrapper_corroborates_real_compiler_diagnostic() -> None:
    log = "src/core.c:7:11: fatal error: optional.h: No such file or directory\nerror: subprocess-exited-with-error"
    result = classify(log, "python")
    assert (result.category, result.confidence, result.rule_id) == (
        "build",
        "high",
        "pip.compiler-fatal",
    )


def test_final_unrelated_failure_leaves_compiler_body_as_weak_candidate() -> None:
    log = "src/core.c:7:11: fatal error: optional.h: No such file or directory\nERROR: Unrecognised application failure"
    result = classify(log, "python")
    assert (result.category, result.confidence, result.other_candidates) == (
        "unknown",
        "low",
        ("build",),
    )


@pytest.mark.parametrize(
    "summary",
    [
        "error: subprocess-exited-with-error",
        "ERROR: Failed building wheel for sample-widget",
    ],
)
def test_later_resolver_error_outweighs_earlier_build_summary(summary: str) -> None:
    log = f"src/core.c:7:11: fatal error: optional.h: No such file or directory\n{summary}\n{MISS}"
    result = classify(log, "python")
    assert (result.category, result.confidence, result.other_candidates) == (
        "version",
        "medium",
        ("build",),
    )


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("docker: Error response from daemon: no such image", "execution.environment"),
        (
            "qemu: uncaught target signal 11 (Segmentation fault) - core dumped",
            "execution.environment",
        ),
        ("exec format error: binfmt emulator not registered", "execution.environment"),
        ("Killed", "execution.interrupted"),
        ("Fatal Python error: Segmentation fault", "execution.interrupted"),
        ("OOMKilled", "execution.oom"),
        ("Read timed out.", "execution.timeout"),
        ("exec format error", "execution.ambiguous-architecture"),
        ("Illegal instruction", "execution.ambiguous-architecture"),
    ],
)
def test_infrastructure_or_ambiguous_execution_overrides_resolver_log(
    line: str, rule: str
) -> None:
    result = classify(f"{MISS}\n{line}", "python")
    assert (result.category, result.rule_id) == ("unknown", rule)
    assert "version" in result.other_candidates


def test_explicit_architecture_mismatch_can_classify_exec_format_error() -> None:
    assert (
        classify(
            "cannot execute binary file: exec format error: architecture mismatch",
            "python",
        ).category
        == "platform"
    )
    log = "docker: Error response from daemon: exec format error\narchitecture mismatch"
    assert classify(log, "python").category == "unknown"


@pytest.mark.parametrize("code", [None, -9, 137, 0xC0000005, 0xC000001D, -1073741819])
def test_execution_exit_metadata_overrides_log(code: int | None) -> None:
    result = classify(failed(MISS, code), "python")
    assert (result.category, result.rule_id) == ("unknown", "execution.interrupted")


def test_execution_failure_class_overrides_log_for_infrastructure() -> None:
    result = classify(failed(MISS, 1, failure_class="InfrastructureError"), "python")
    assert (result.category, result.rule_id) == ("unknown", "execution.environment")


def test_killed_failure_class_is_interrupted_with_nonzero_exit() -> None:
    result = classify(failed(MISS, 1, failure_class="Killed"), "python")
    assert (result.category, result.rule_id) == ("unknown", "execution.interrupted")


def test_zero_exit_result_is_not_a_failure() -> None:
    with pytest.raises(ValueError, match="not a failure"):
        classify(failed(MISS, 0), "python")


def test_unconfigured_ecosystem_does_not_run_python_rules() -> None:
    assert classify(MISS, "rust").rule_id == "evidence.insufficient"
    assert (
        classify("docker: Error response from daemon: no such image", "rust").category
        == "unknown"
    )


@pytest.mark.parametrize(
    "name",
    [
        "sample\x00widget",
        "sample\u202ewidget",
        "sample\x7fwidget",
        "a" * 129,
        "sample/widget",
        "-sample",
    ],
)
def test_package_extraction_drops_unsafe_names(name: str) -> None:
    result = classify(
        f"ERROR: Could not find a version that satisfies the requirement {name}==1.2 (from versions: 1.0)",
        "python",
    )
    assert result.category == "version"
    assert result.package is None


def test_colour_and_tabs_preserve_safe_package_extraction() -> None:
    log = (
        "\x1b[31m"
        + REQUIREMENT_MISS.replace("requirement ", "requirement\t")
        + "\x1b[0m (from versions: 1.0)"
    )
    assert classify(log, "python").package == "sample-widget"


def test_colour_inside_wheel_diagnostic_preserves_package_extraction() -> None:
    log = "ERROR: \x1b[31msample_widget\x1b[0m-2.1-py3-none-any.whl is not a supported wheel on this platform"
    diagnosis = classify(log, "python")
    assert (diagnosis.category, diagnosis.package) == ("platform", "sample-widget")


def test_output_is_bounded_sanitized_and_redacted_before_truncation() -> None:
    secret = "ghp_" + "a" * 36
    header = "Bearer" + " " + "synthetic-token"
    line = (
        f"\x1b[31m{REQUIREMENT_MISS}\x1b[0m\x00 {header} {secret} "
        + "x" * 500
        + " (from versions: 1.0)"
    )
    result = classify(line, "python")
    assert result.category == "version"
    assert len(result.excerpt) == MAX_EXCERPT
    assert result.excerpt.startswith(REQUIREMENT_MISS)
    assert result.excerpt.count("[redacted]") == 2
    assert not contains_credentials(result.excerpt)
    assert not any(char in result.excerpt for char in ("\x1b", "\x00"))


@pytest.mark.parametrize(
    "raw",
    [
        b"x" * (8 * 1024 * 1024),
        b"x\n" * 1_000_000,
        (
            b"ERROR: Could not find a version that satisfies the requiremen"
            + b"x" * 240
            + b"\n"
        )
        * 800,
        (("\x9d\x90" * 500 + "\n") * 120).encode(),
    ],
    ids=[
        "8-mib-line",
        "million-lines",
        "repeated-near-matches",
        "repeated-unterminated-escapes",
    ],
)
def test_hostile_logs_finish_quickly(raw: bytes) -> None:
    started = process_time()
    assert classify(raw, "python").category == "unknown"
    assert process_time() - started < 0.5


def test_truncated_tail_preserves_real_fatal_error_and_caps_confidence() -> None:
    log = b"x" * MAX_LOG_BYTES + b"\r" + b"gcc " + b"-DVALUE=1 " * 500 + b"\r"
    log += b"src/core.c:7:11: fatal error: optional.h: No such file or directory\r"
    result = classify(log, "python")
    assert (result.category, result.rule_id, result.confidence) == (
        "build",
        "pip.compiler-fatal",
        "medium",
    )
    assert "truncated" in result.reason


def test_carriage_return_progress_lines_preserve_final_resolver_error() -> None:
    result = classify(f"Downloading 10%\rDownloading 100%\r{MISS}\r", "python")
    assert result.rule_id == "pip.no-version"


def test_classification_is_deterministic_and_compatible_with_frozen_failure_class() -> (
    None
):
    source = failed(MISS, 1)
    first = classify(source, "python")
    assert first == classify(source, "python") == classify(MISS.encode(), "python")
    assert first.package == "sample-widget"
    frozen = ExecutionResult.model_validate_json(
        json.dumps({**source.model_dump(mode="json"), "failure_class": first.category})
    )
    assert frozen.failure_class == "version"


def test_cli_prints_json_and_bounds_the_file_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "input.log"
    log.write_text(MISS, encoding="utf-8")
    assert main([str(log), "--ecosystem", "python"]) == 0
    assert json.loads(capsys.readouterr().out)["category"] == "version"
    log.write_bytes(b"x" * (MAX_LOG_BYTES + 100))
    assert main([str(log)]) == 0
    assert "truncated" in json.loads(capsys.readouterr().out)["reason"]
    assert main([str(tmp_path / "missing.log")]) == 2
    assert "Could not read the log" in capsys.readouterr().err


@pytest.mark.parametrize("entry", ["directory", "CON"])
def test_cli_refuses_nonregular_paths_before_open(
    tmp_path: Path, entry: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / entry
    if entry == "directory":
        path.mkdir()
    assert main([str(path)]) == 2
    assert "regular file" in capsys.readouterr().err


def test_local_redactions_in_excerpt_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private = ("local-user:local-pass", "sample-password", "a" * 24, "b" * 24)
    log = (
        "ERROR: Could not install packages due to an OSError: Read timed out. "
        f"https://{private[0]}@example.test password={private[1]} "
        f"glpat-{private[2]} hf_{private[3]}"
    )
    excerpt = classify(log, "python").excerpt
    path = tmp_path / "input.log"
    path.write_text(log, encoding="utf-8")
    assert main([str(path)]) == 0
    output = capsys.readouterr().out
    assert excerpt.count("[redacted]") == 4
    for value in private:
        assert value not in excerpt
        assert value not in output
    for tail in (
        "https://local-user:private-value" + "a" * 600 + "@example.test",
        'password="private value ' + "z" * 600 + '"',
    ):
        assert (
            "private"
            not in classify("ERROR: Read timed out. " + tail, "python").excerpt
        )


def _literal_text(node: ast.AST) -> str | bytes | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal_text(node.left), _literal_text(node.right)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, bytes) and isinstance(right, bytes):
            return left + right
    return None


def _assert_no_case_leak(
    source: Path,
    forbidden: set[str],
    fixture_dir: Path,
    *,
    check_private: bool = True,
    verbatim: frozenset[Path] = frozenset(),
) -> None:
    # Real logs contain verbatim container output, including the package name.
    if (
        source in verbatim
        and source.is_relative_to(fixture_dir)
        and source.match("real-*.log")
    ):
        return
    private_reference = re.compile(
        r"reproproof-"
        + r"(?:staging|golden)|known[-_]fix|oracle[.](?:sh|js|py)\b"
        + r"|\."
        + r"patch\b",
        re.IGNORECASE,
    )
    content = source.read_text(encoding="utf-8")
    literals: tuple[str, ...] = ()
    if source.suffix == ".py":
        literals = tuple(
            value if isinstance(value, str) else value.decode("utf-8", errors="replace")
            for node in ast.walk(ast.parse(content, filename=str(source)))
            if (value := _literal_text(node)) is not None
        )
    inspected = "\n".join((source.name, content, *literals))
    for name in forbidden:
        assert not re.search(
            r"(?<![^\W_])" + re.escape(name) + r"(?![^\W_])", inspected, re.IGNORECASE
        ), source.name
    if check_private:
        assert not private_reference.search(content), source.name


def test_only_verbatim_log_fixtures_are_exempt(tmp_path: Path) -> None:
    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    forbidden = {"sample-forbidden-name"}
    real = fixture_dir / "real-output.log"
    for path in (
        real,
        fixture_dir / "synthetic.log",
        fixture_dir / "real-synthetic.log",
        tmp_path / "real-output.log",
        fixture_dir / "real-output.py",
    ):
        path.write_text("sample-forbidden-name\n", encoding="utf-8")
        if path == real:
            _assert_no_case_leak(
                path, forbidden, fixture_dir, verbatim=frozenset({real})
            )
        else:
            with pytest.raises(AssertionError, match=re.escape(path.name)):
                _assert_no_case_leak(
                    path, forbidden, fixture_dir, verbatim=frozenset({real})
                )


def _fixture_files(directory: Path) -> list[Path]:
    return [path for path in directory.rglob("*") if path.is_file()]


def test_real_label_does_not_exempt_a_synthetic_filename(tmp_path: Path) -> None:
    fixture = tmp_path / "synthetic-x.log"
    fixture.write_text("sample-forbidden-name\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=fixture.name):
        _assert_no_case_leak(
            fixture, {"sample-forbidden-name"}, tmp_path, verbatim=frozenset({fixture})
        )


def test_clean_fixture_content_does_not_exempt_its_filename(tmp_path: Path) -> None:
    case = next((ROOT / "benchmarks/cases").glob("py-*/case.json"))
    package = case.parent.name.split("-")[1]
    fixture = tmp_path / f"{package}.log"
    fixture.write_text("generic failure\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=re.escape(fixture.name)):
        _assert_no_case_leak(fixture, {package}, tmp_path)


@pytest.mark.parametrize(
    ("suffix", "content"),
    [
        (".log", "sample-name-wheel"),
        (".log", "SAMPLE-NAME_rs"),
        (".py", "pattern = r'^lib-sample-name-wheel'"),
        (".py", 'pattern = ("sample-" "na" "me")'),
        (".py", 'pattern = (b"sample-" b"na" b"me")'),
        (".py", 'pattern = ("sample-" + "na" + "me")'),
    ],
)
def test_leak_guard_finds_joined_and_split_names_in_subdirectories(
    tmp_path: Path,
    suffix: str,
    content: str,
) -> None:
    nested = tmp_path / "fixture-set"
    nested.mkdir()
    fixture = nested / f"synthetic{suffix}"
    fixture.write_text(content, encoding="utf-8")
    assert _fixture_files(tmp_path) == [fixture]
    with pytest.raises(AssertionError, match="synthetic"):
        for source in _fixture_files(tmp_path):
            _assert_no_case_leak(source, {"sample-name"}, tmp_path)


def test_classifier_sources_and_fixtures_have_no_case_or_patch_leaks() -> None:
    case_dirs = sorted((ROOT / "benchmarks/cases").glob("*/case.json"))
    forbidden = {path.parent.name for path in case_dirs}
    for path in case_dirs:
        package = re.split(
            r"-(?:arm64|ppc64le|amd64)-", path.parent.name.partition("-")[2]
        )[0]
        if len(package) > 2:
            normalized = package.replace("-", "_")
            forbidden.update((package, normalized, normalized.replace("_", "")))
            if package.startswith("py") and len(package) > 4:
                forbidden.add(package[2:])
    sources = [
        ROOT / "src/reproproof/classifier.py",
        ROOT / "src/reproproof/execution.py",
        ROOT / "src/reproproof/python_candidates.py",
        ROOT / "src/reproproof/python_index.py",
        ROOT / "src/reproproof/repair.py",
        ROOT / "scripts/classify_log.py",
        ROOT / "scripts/repair_python.py",
        ROOT / "tests/test_repair.py",
        ROOT / "tests/test_repair_index.py",
        Path(__file__),
    ]
    sources.extend(_fixture_files(FIXTURES))
    verbatim = frozenset(
        FIXTURES / label["file"] for label in LABELS if label["origin"] == "real"
    )
    for source in sources:
        _assert_no_case_leak(source, forbidden, FIXTURES, verbatim=verbatim)
    for source in (ROOT / "src").rglob("*.py"):
        if source not in sources:
            _assert_no_case_leak(source, forbidden, FIXTURES, check_private=False)


@pytest.mark.parametrize(
    "terminal",
    [
        "error: metadata-generation-failed",
        "error: subprocess-exited-with-error",
    ],
)
def test_metadata_failure_requires_terminal_corroboration(terminal: str) -> None:
    body = "Collecting sample_widget==2.0\nPreparing metadata (pyproject.toml) ... finished with status 'error'\n"
    result = classify(body + terminal, "python")
    assert (result.category, result.confidence, result.rule_id, result.package) == (
        "build",
        "medium",
        "pip.metadata-generation-failed",
        "sample-widget",
    )
    assert classify(body + terminal + "\n" + MISS, "python").category == "version"
    assert classify(body + "ERROR: unexpected failure", "python").category == "unknown"


def test_unresolved_distribution_exposes_only_a_safe_unambiguous_name() -> None:
    result = classify(REQUIREMENT_MISS + " (from versions: none)", "python")
    assert (result.category, result.rule_id, result.package) == (
        "unknown",
        "evidence.no-distributions",
        "sample-widget",
    )
    for log in (
        "ERROR: No matching distribution found for unsafe/name",
        "ERROR: No matching distribution found for one==2.0\nERROR: No matching distribution found for another==2.0",
    ):
        assert classify(log, "python").package is None
