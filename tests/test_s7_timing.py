import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts import summarize_s7_timing as timing


def document(
    case_id: str, cpu: str, runs: Sequence[tuple[str, float]], result: str = "passed"
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "outcome_class": "repair",
        "result": result,
        "target": {
            "os": "linux",
            "cpu": cpu,
            "runtime": "test runtime",
            "label": f"linux/{cpu}",
            "image": "test-image:1",
        },
        "runner_image": "test-image:1",
        "timestamp_utc": "2026-01-01T00:00:00+00:00",
        "runs": [
            {
                "label": label,
                "exit_code": 1 if label == "negative" else 0,
                "failure_class": "ExpectedFailure" if label == "negative" else None,
                "duration_seconds": duration,
                "cleanup_confirmed": True,
                "extra": "ignored",
            }
            for label, duration in runs
        ],
        "legacy_field": "ignored",
    }


def write_json(path: Path, contents: object) -> Path:
    path.write_text(json.dumps(contents), encoding="utf-8")
    return path


def test_load_skips_failed_and_malformed_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    valid = write_json(
        tmp_path / "valid.json",
        document("py-demo-ppc64le-repair", "ppc64le", [("baseline-1", 4)]),
    )
    failed = write_json(
        tmp_path / "failed.json",
        document("go-demo-arm64-repair", "arm64", [("baseline-1", 4)], "failed"),
    )
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    other = write_json(tmp_path / "other.json", {"provider": "gemini"})
    records = timing.load_cases([valid, valid, failed, bad, other])
    assert len(records) == 1
    case, runs = next(iter(records.items()))
    assert (case.ecosystem, case.cpu, runs) == (
        "py",
        "ppc64le",
        [timing.Run("baseline-1", 4)],
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert all(path.name in captured.err for path in (failed, bad, other))
    assert "verification result is not passed" in captured.err


@pytest.mark.parametrize("value", [-1, True, float("inf"), float("nan"), "1", None])
def test_rejects_invalid_durations(tmp_path: Path, value: object) -> None:
    data = document("go-demo-arm64-repair", "arm64", [("baseline-1", 4)])
    data["runs"][0]["duration_seconds"] = value
    path = write_json(tmp_path / "case.json", data)
    with pytest.raises(ValueError, match="invalid verification run"):
        timing.read_case(path)


def test_summaries_classification_and_medians(tmp_path: Path) -> None:
    native = write_json(
        tmp_path / "native.json",
        document(
            "cargo-demo-arm64-repair",
            "aarch64",
            [
                ("baseline-1", 10),
                ("baseline-2", 6),
                ("fix-1", 20),
                ("fix-2", 40),
                ("negative", 4),
            ],
        ),
    )
    emulated = write_json(
        tmp_path / "emulated.json",
        document(
            "py-demo-ppc64le-repair",
            "ppc64le",
            [("baseline-1", 12)],
        ),
    )
    report = timing.summarize(
        timing.load_cases([native, emulated]),
        "arm64",
        timing.Plan(),
        2.0,
        "cli_fallback",
    )
    emulated_row, native_row = report["cases"]
    assert emulated_row["execution"] == "emulated"
    assert emulated_row["fix_median_seconds"] is None
    assert emulated_row["negative_seconds"] is None
    assert native_row == {
        "case_id": "cargo-demo-arm64-repair",
        "ecosystem": "cargo",
        "platform": "linux/aarch64",
        "execution": "native",
        "baseline_median_seconds": 8,
        "baseline_max_seconds": 10,
        "fix_median_seconds": 30,
        "fix_max_seconds": 40,
        "negative_seconds": 4,
        "runs": 5,
    }
    assert report["ecosystems"]["cargo"]["median_oracle_seconds"] == 10
    assert report["ecosystems"]["cargo"]["emulation_factor"] is None
    assert report["emulation_note"] == timing.NO_PAIR
    assert timing.NO_PAIR in timing.render_markdown(report)


def test_emulation_uses_only_matched_case_and_run_labels(tmp_path: Path) -> None:
    specs = (
        ("go-demo-arm64-repair", "arm64", [("baseline-1", 4), ("fix-1", 8)]),
        ("go-demo-amd64-repair", "amd64", [("baseline-1", 12), ("fix-2", 100)]),
        ("go-other-ppc64le-repair", "ppc64le", [("baseline-1", 500)]),
    )
    paths = [
        write_json(tmp_path / f"{index}.json", document(name, cpu, runs))
        for index, (name, cpu, runs) in enumerate(specs)
    ]
    _, ecosystems = timing.timing_rows(timing.load_cases(paths), "arm64")
    assert ecosystems["go"]["emulation_factor"] == 3
    assert ecosystems["go"]["matched_run_labels"] == 1
    assert ecosystems["go"]["median_oracle_seconds"] == 12


def test_projection_arithmetic_weights_and_workers() -> None:
    ecosystems = {
        "py": {"median_oracle_seconds": 10, "emulated_case_fraction": 1},
        "go": {"median_oracle_seconds": 20, "emulated_case_fraction": 0},
    }
    plan = timing.Plan(
        cases=4, strategies=3, repeats=3, ai_capable_fraction=0.5, workers=4
    )
    estimate = timing.projection(
        ecosystems, plan, latency=2, weights={"py": 1, "go": 3}
    )
    assert estimate["jobs"] == 36 and estimate["ai_jobs"] == 18
    assert estimate["emulated_jobs_percent"] == 25
    assert estimate["per_ecosystem"] == {
        "py": {
            "job_fraction": 0.25,
            "jobs": 9,
            "non_ai_job_seconds": 30,
            "ai_job_seconds": 40,
            "mean_job_seconds": 35,
        },
        "go": {
            "job_fraction": 0.75,
            "jobs": 27,
            "non_ai_job_seconds": 60,
            "ai_job_seconds": 70,
            "mean_job_seconds": 65,
        },
    }
    # 9 x 35 + 27 x 65 = 2070 seconds.
    assert estimate["sequential_hours"] == pytest.approx(0.575)
    assert estimate["hours_by_workers"] == pytest.approx(
        {
            "1": 0.575,
            "2": 0.2875,
            "3": 0.575 / 3,
            "4": 0.14375,
            "5": 0.115,
        }
    )
    assert estimate["parallel_hours"] == pytest.approx(0.14375)
    even = timing.projection(ecosystems, plan, latency=2)
    assert even["sequential_hours"] == pytest.approx(0.5)
    assert even["emulated_jobs_percent"] == 50


def test_cli_deterministic_outputs_and_throughput(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verify = write_json(
        tmp_path / "go_verify_demo.json",
        document("go-demo-arm64-repair", "arm64", [("baseline-1", 9), ("fix-1", 11)]),
    )
    throughput = write_json(
        tmp_path / "throughput_gemini.json", {"median_latency_seconds": 4}
    )
    write_json(tmp_path / "other.json", {"ignored": True})
    before = set(tmp_path.iterdir())
    options = ["--evidence-dir", str(tmp_path), "--ai-seconds-per-call", "99"]
    assert timing.main(options) == 0
    stdio = capsys.readouterr()
    assert set(tmp_path.iterdir()) == before
    assert stdio.err == ""
    report = json.loads(stdio.out)
    assert report["projection"]["jobs"] == 216
    assert report["projection"]["ai_jobs"] == 144
    assert report["projection"]["ai_seconds_per_call"] == 4
    assert report["projection"]["ai_latency_source"] == "gemini_evidence"
    out, markdown = tmp_path / "result.json", tmp_path / "result.md"
    paths = [str(verify), "--output", str(out), "--markdown", str(markdown)]
    assert timing.main([*options, *paths]) == 0
    assert capsys.readouterr().out == ""
    assert out.read_bytes() == stdio.out.encode()
    report_markdown = markdown.read_bytes()
    assert b"| go-demo-arm64-repair |" in report_markdown
    assert b"## Assumptions and limits" in report_markdown
    assert b"| 5 |" in report_markdown
    assert timing.main([*paths, *options]) == 0
    assert markdown.read_bytes() == report_markdown
    throughput.unlink()
    assert timing.main([*options, "--ai-capable-fraction", "1/3"]) == 0
    fallback = json.loads(capsys.readouterr().out)["projection"]
    assert fallback["ai_seconds_per_call"] == 99
    assert fallback["ai_latency_source"] == "cli_fallback"
    assert fallback["ai_jobs"] == 72


def test_weight_cli_syntax_and_missing_evidence(tmp_path: Path) -> None:
    write_json(
        tmp_path / "go_verify_demo.json",
        document("go-demo-arm64-repair", "arm64", [("baseline-1", 9)]),
    )
    options = ["--evidence-dir", str(tmp_path), "--ai-seconds-per-call", "2"]
    assert timing.parse_weights("go=1, py=3") == {"go": 1, "py": 3}
    with pytest.raises(SystemExit) as error:
        timing.main([*options, "--ecosystem-weights", "py=1"])
    assert error.value.code == 2
