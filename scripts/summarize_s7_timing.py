"""Summarize saved verification timings and project S7 evaluation hours."""

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Any

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"
PATTERNS = (
    "s5b_verify_*.json",
    "s7_verify_npm-*.json",
    "cargo_verify_*.json",
    "go_verify_*.json",
    "maven_verify_*.json",
    "conan_verify_*.json",
)
ECOSYSTEMS = ("py", "npm", "cargo", "go", "maven", "conan")
ARCH_ALIASES = {
    "aarch64": "arm64",
    "arm64v8": "arm64",
    "x86_64": "amd64",
    "x64": "amd64",
    "ppc64el": "ppc64le",
}
NO_PAIR = "No matched native/emulated pair in the supplied evidence."
AI_BUDGET = {
    "average_calls_per_job": 5,
    "average_tokens_per_job": 12_000,
    "hard_calls_per_job": 8,
    "hard_tokens_per_job": 30_000,
}


def arch(value: str) -> str:
    value = value.strip().lower()
    return ARCH_ALIASES.get(value, value)


def seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if value >= 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Run:
    label: str
    duration: float


@dataclass(frozen=True)
class Case:
    case_id: str
    ecosystem: str
    outcome: str
    platform: str
    os: str
    cpu: str
    runtime: str
    image: str | None

    def match_key(self) -> tuple[str, str, str, str, str | None]:
        names = {
            self.cpu,
            *(
                name
                for name, normalized in ARCH_ALIASES.items()
                if normalized == self.cpu
            ),
        }
        # Cases for different CPUs can encode that CPU as a hyphen-delimited slug.
        case_id = "-".join(
            part for part in self.case_id.split("-") if part not in names
        )
        return case_id, self.outcome, self.os, self.runtime, self.image


@dataclass(frozen=True)
class Plan:
    cases: int = 24
    strategies: int = 3
    repeats: int = 3
    oracle_runs_per_job: int = 3
    ai_calls_per_job: int = 5
    ai_capable_fraction: float = 2 / 3
    workers: int = 1


def read_case(path: Path) -> tuple[Case, list[Run]]:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not all(
        nonempty(data.get(field))
        for field in ("case_id", "outcome_class", "result", "timestamp_utc")
    ):
        raise ValueError("missing verification fields")
    if data["result"] != "passed":
        raise ValueError("verification result is not passed")
    ecosystem = data["case_id"].partition("-")[0]
    if ecosystem not in ECOSYSTEMS:
        raise ValueError("unrecognized case ecosystem")
    target = data.get("target")
    if (
        not isinstance(target, dict)
        or not all(
            nonempty(target.get(field)) for field in ("os", "cpu", "runtime", "label")
        )
        or "image" not in target
        or (target["image"] is not None and not nonempty(target["image"]))
        or "runner_image" not in data
        or (data["runner_image"] is not None and not nonempty(data["runner_image"]))
    ):
        raise ValueError("invalid verification target or image")
    raw_runs = data.get("runs")
    if not isinstance(raw_runs, list) or not raw_runs:
        raise ValueError("missing verification runs")
    runs = []
    for run in raw_runs:
        if (
            not isinstance(run, dict)
            or not nonempty(run.get("label"))
            or type(run.get("exit_code")) is not int
            or "failure_class" not in run
            or (run["failure_class"] is not None and not nonempty(run["failure_class"]))
            or "cleanup_confirmed" not in run
            or (
                run["cleanup_confirmed"] is not None
                and not isinstance(run["cleanup_confirmed"], bool)
            )
            or (duration := seconds(run.get("duration_seconds"))) is None
        ):
            raise ValueError("invalid verification run")
        runs.append(Run(run["label"], duration))
    return Case(
        data["case_id"],
        ecosystem,
        data["outcome_class"],
        target["label"],
        target["os"],
        arch(target["cpu"]),
        target["runtime"],
        target["image"],
    ), runs


def load_cases(paths: list[Path]) -> dict[Case, list[Run]]:
    cases: dict[Case, list[Run]] = defaultdict(list)
    for path in sorted({path.resolve() for path in paths}):
        try:
            case, runs = read_case(path)
        except (OSError, ValueError) as error:
            print(f"Skipping {path}: {error}", file=sys.stderr)
        else:
            cases[case].extend(runs)
    return cases


def read_ai_latency(
    path: Path, fallback: float | None
) -> tuple[float | None, str | None]:
    try:
        data = json.loads(path.read_bytes())
        if (
            isinstance(data, dict)
            and (value := seconds(data.get("median_latency_seconds"))) is not None
        ):
            return value, "gemini_evidence"
    except (OSError, ValueError):
        pass
    if fallback is not None:
        return fallback, "cli_fallback"
    return None, None


def timing_rows(
    cases: dict[Case, list[Run]], host_arch: str
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    case_rows = []
    ecosystem_rows = {}
    for ecosystem in ECOSYSTEMS:
        records = sorted(
            (case for case in cases if case.ecosystem == ecosystem),
            key=lambda case: (
                case.case_id,
                case.platform,
                case.cpu,
                case.os,
                case.outcome,
                case.runtime,
                case.image or "",
            ),
        )
        if not records:
            continue
        paired: dict[
            tuple[str, str, str, str, str | None], dict[tuple[bool, str], list[float]]
        ] = defaultdict(lambda: defaultdict(list))
        for case in records:
            runs = cases[case]
            native = case.cpu == host_arch
            baseline = [
                run.duration for run in runs if run.label.startswith("baseline")
            ]
            fixes = [run.duration for run in runs if run.label.startswith("fix")]
            negatives = [run.duration for run in runs if run.label == "negative"]
            case_rows.append(
                {
                    "case_id": case.case_id,
                    "ecosystem": ecosystem,
                    "platform": case.platform,
                    "execution": "native" if native else "emulated",
                    "baseline_median_seconds": median(baseline) if baseline else None,
                    "baseline_max_seconds": max(baseline) if baseline else None,
                    "fix_median_seconds": median(fixes) if fixes else None,
                    "fix_max_seconds": max(fixes) if fixes else None,
                    "negative_seconds": median(negatives) if negatives else None,
                    "runs": len(runs),
                }
            )
            group = paired[case.match_key()]
            for run in runs:
                group[native, run.label].append(run.duration)
        ratios = []
        for group in paired.values():
            for (native, label), durations in group.items():
                if (
                    native
                    and (False, label) in group
                    and (native_median := median(durations)) > 0
                ):
                    ratios.append(median(group[False, label]) / native_median)
        durations = [run.duration for case in records for run in cases[case]]
        ecosystem_rows[ecosystem] = {
            "cases": len(records),
            "runs": len(durations),
            "median_oracle_seconds": median(durations),
            "emulated_case_fraction": sum(case.cpu != host_arch for case in records)
            / len(records),
            "emulation_factor": median(ratios) if ratios else None,
            "matched_run_labels": len(ratios),
            "emulation_note": None if ratios else NO_PAIR,
        }
    return case_rows, ecosystem_rows


def parse_weights(value: str) -> dict[str, float]:
    weights: dict[str, float] = {}
    for item in value.split(","):
        name, separator, amount = item.partition("=")
        name = name.strip()
        if not separator or name not in ECOSYSTEMS or name in weights:
            raise argparse.ArgumentTypeError(
                "Use comma-separated ecosystem=weight entries."
            )
        try:
            weight = seconds(float(amount))
        except ValueError:
            weight = None
        if weight is None:
            raise argparse.ArgumentTypeError(
                "Ecosystem weights must be finite and nonnegative."
            )
        weights[name] = weight
    if not any(weights.values()):
        raise argparse.ArgumentTypeError(
            "At least one ecosystem weight must be positive."
        )
    return weights


def projection(
    ecosystems: dict[str, dict[str, Any]],
    plan: Plan,
    latency: float,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    if weights is None:
        weights = dict.fromkeys(ecosystems, 1.0)
    absent = sorted(
        name for name, weight in weights.items() if weight and name not in ecosystems
    )
    if absent:
        raise ValueError(
            f"No timing evidence for positively weighted ecosystems: {', '.join(absent)}"
        )
    # Scaling relative to the maximum avoids overflow when normalizing weights.
    largest = max(weights.values())
    scaled = {name: weight / largest for name, weight in weights.items()}
    total_weight = sum(scaled.values())
    jobs = plan.cases * plan.strategies * plan.repeats
    ai_extra = plan.ai_calls_per_job * latency
    per_ecosystem = {}
    totals = []
    emulated_jobs = []
    for name, evidence in ecosystems.items():
        share = scaled.get(name, 0) / total_weight
        count = jobs * share
        non_ai = plan.oracle_runs_per_job * evidence["median_oracle_seconds"]
        average = non_ai + plan.ai_capable_fraction * ai_extra
        per_ecosystem[name] = {
            "job_fraction": share,
            "jobs": count,
            "non_ai_job_seconds": non_ai,
            "ai_job_seconds": non_ai + ai_extra,
            "mean_job_seconds": average,
        }
        totals.append(count * average)
        emulated_jobs.append(count * evidence["emulated_case_fraction"])
    sequential = math.fsum(totals) / 3600
    worker_hours = {
        str(workers): sequential / workers
        for workers in sorted({1, 2, 3, 5, plan.workers})
    }
    return {
        "plan": asdict(plan),
        "jobs": jobs,
        "ai_jobs": jobs * plan.ai_capable_fraction,
        "ai_seconds_per_call": latency,
        "ai_seconds_per_job": ai_extra,
        "ai_budget_guard": AI_BUDGET,
        "per_ecosystem": per_ecosystem,
        "sequential_hours": sequential,
        "parallel_hours": worker_hours[str(plan.workers)],
        "hours_by_workers": worker_hours,
        "emulated_jobs_percent": 100 * math.fsum(emulated_jobs) / jobs,
    }


def summarize(
    cases: dict[Case, list[Run]],
    host_arch: str,
    plan: Plan,
    latency: float,
    latency_source: str | None,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    host_arch = arch(host_arch)
    case_rows, ecosystems = timing_rows(cases, host_arch)
    estimate = projection(ecosystems, plan, latency, weights)
    estimate["ai_latency_source"] = latency_source
    has_pairs = any(row["matched_run_labels"] for row in ecosystems.values())
    pairing = (
        "Emulation factors use the median of ratios for matched case and run labels."
        if has_pairs
        else NO_PAIR
    )
    return {
        "host_arch": host_arch,
        "cases": case_rows,
        "ecosystems": ecosystems,
        "emulation_note": pairing,
        "projection": estimate,
        "assumptions_and_limits": [
            "Durations include container start and fresh tool or dependency downloads for Conan, Maven, and Go.",
            "Emulated timings represent the worst-case execution mode in the plan.",
            pairing,
            "AI latency uses synthetic tool loops or the supplied fallback and excludes provider throttling.",
            "Timings are machine-specific. Parallel hours assume ideal scaling without contention.",
            "Job shares use relative ecosystem weights, with equal shares across measured ecosystems by default.",
            "Within each ecosystem, emulated job share follows the proportion of measured cases marked emulated.",
            "Repeated records for the same case and target are pooled. Multiple negative runs are summarized by their median.",
        ],
    }


def markdown_table(headers: tuple[str, ...], rows: list[tuple[object, ...]]) -> str:
    def cell(value: object) -> str:
        if value is None:
            return "—"
        if isinstance(value, float):
            return f"{value:.3f}"
        return (
            str(value)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\n", " ")
            .replace("\r", " ")
        )

    return "\n".join(
        "| " + " | ".join(map(cell, row)) + " |"
        for row in (headers, ("---",) * len(headers), *rows)
    )


def render_markdown(report: dict[str, Any]) -> str:
    estimate = report["projection"]
    plan = estimate["plan"]
    case_fields = (
        "case_id",
        "ecosystem",
        "platform",
        "execution",
        "baseline_median_seconds",
        "baseline_max_seconds",
        "fix_median_seconds",
        "fix_max_seconds",
        "negative_seconds",
        "runs",
    )
    case_table = markdown_table(
        (
            "Case",
            "Ecosystem",
            "Platform",
            "Execution",
            "Baseline median (s)",
            "Baseline max (s)",
            "Fix median (s)",
            "Fix max (s)",
            "Negative (s)",
            "Runs",
        ),
        [tuple(row[field] for field in case_fields) for row in report["cases"]],
    )
    ecosystem_table = markdown_table(
        (
            "Ecosystem",
            "Cases",
            "Runs",
            "Oracle median (s)",
            "Emulation factor",
            "Non-AI job (s)",
            "AI job (s)",
            "Mean job (s)",
            "Projected jobs",
        ),
        [
            (
                name,
                row["cases"],
                row["runs"],
                row["median_oracle_seconds"],
                row["emulation_factor"],
                job["non_ai_job_seconds"],
                job["ai_job_seconds"],
                job["mean_job_seconds"],
                job["jobs"],
            )
            for name, row in report["ecosystems"].items()
            for job in [estimate["per_ecosystem"][name]]
        ],
    )
    worker_table = markdown_table(
        ("Workers", "Estimated hours"),
        list(estimate["hours_by_workers"].items()),
    )
    return (
        "\n\n".join(
            [
                "# S7 timing summary",
                f"Host architecture is `{report['host_arch']}`.",
                "## Per case",
                case_table,
                "## Per ecosystem",
                ecosystem_table,
                report["emulation_note"],
                "## Evaluation projection",
                (
                    f"{plan['cases']} cases × {plan['strategies']} strategies × {plan['repeats']} repeats "
                    f"produce {estimate['jobs']} jobs, including {estimate['ai_jobs']:.3g} AI jobs. "
                    f"Each job uses {plan['oracle_runs_per_job']} oracle runs. AI jobs add "
                    f"{plan['ai_calls_per_job']} calls at {estimate['ai_seconds_per_call']:.3f} seconds per call. "
                    f"{estimate['emulated_jobs_percent']:.2f}% of jobs are projected to be emulated."
                ),
                worker_table,
                f"The selected {plan['workers']} worker(s) give an estimate of {estimate['parallel_hours']:.3f} hours.",
                "## Assumptions and limits",
                "\n".join(f"- {line}" for line in report["assumptions_and_limits"]),
            ]
        )
        + "\n"
    )


def fraction(value: str) -> float:
    try:
        parsed = Fraction(value)
    except (ValueError, ZeroDivisionError):
        raise argparse.ArgumentTypeError(
            "Use a fraction or decimal between zero and one."
        ) from None
    if not 0 <= parsed <= 1:
        raise argparse.ArgumentTypeError(
            "Use a fraction or decimal between zero and one."
        )
    return float(parsed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, help="verification JSON files")
    parser.add_argument("--evidence-dir", type=Path, default=EVIDENCE)
    parser.add_argument("--host-arch", default="arm64")
    defaults = Plan()
    parser.add_argument("--cases", type=int, default=defaults.cases)
    parser.add_argument("--strategies", type=int, default=defaults.strategies)
    parser.add_argument("--repeats", type=int, default=defaults.repeats)
    parser.add_argument(
        "--oracle-runs-per-job", type=int, default=defaults.oracle_runs_per_job
    )
    parser.add_argument(
        "--ai-calls-per-job", type=int, default=defaults.ai_calls_per_job
    )
    parser.add_argument(
        "--ai-seconds-per-call",
        type=float,
        help="fallback if Gemini evidence is unavailable",
    )
    parser.add_argument(
        "--ai-capable-fraction", type=fraction, default=defaults.ai_capable_fraction
    )
    parser.add_argument("--workers", type=int, default=defaults.workers)
    parser.add_argument(
        "--ecosystem-weights",
        type=parse_weights,
        metavar="py=2,npm=1",
        help="relative weights, with omitted ecosystems weighted zero",
    )
    parser.add_argument(
        "--output", type=Path, help="write JSON to this file instead of stdout"
    )
    parser.add_argument(
        "--markdown", type=Path, help="write the Markdown report to this file"
    )
    args = parser.parse_intermixed_args(argv)
    plan = Plan(
        args.cases,
        args.strategies,
        args.repeats,
        args.oracle_runs_per_job,
        args.ai_calls_per_job,
        args.ai_capable_fraction,
        args.workers,
    )
    if (
        min(
            plan.cases,
            plan.strategies,
            plan.repeats,
            plan.oracle_runs_per_job,
            plan.workers,
        )
        < 1
    ):
        parser.error(
            "Cases, strategies, repeats, oracle runs and workers must be positive."
        )
    if plan.ai_calls_per_job < 0 or (
        args.ai_seconds_per_call is not None
        and seconds(args.ai_seconds_per_call) is None
    ):
        parser.error("AI calls and fallback seconds must be finite and nonnegative.")
    if not arch(args.host_arch):
        parser.error("--host-arch must be nonempty.")
    paths = args.paths or [
        path for pattern in PATTERNS for path in args.evidence_dir.glob(pattern)
    ]
    cases = load_cases(paths)
    if not cases:
        parser.error("No passed verification files with valid timing data.")
    throughput = args.evidence_dir / "throughput_gemini.json"
    latency, source = read_ai_latency(throughput, args.ai_seconds_per_call)
    if latency is None and plan.ai_calls_per_job and plan.ai_capable_fraction:
        parser.error(
            "Gemini latency evidence unavailable. Provide --ai-seconds-per-call."
        )
    try:
        destinations = [
            path.resolve() for path in (args.output, args.markdown) if path is not None
        ]
        if len(set(destinations)) != len(destinations):
            raise ValueError("JSON and Markdown output paths must differ.")
        if set(destinations) & {path.resolve() for path in [*paths, throughput]}:
            raise ValueError("Output paths must differ from the input evidence paths.")
        report = summarize(
            cases, args.host_arch, plan, latency or 0.0, source, args.ecosystem_weights
        )
        output = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.output is None:
            print(output, end="")
        else:
            args.output.write_text(output, encoding="utf-8", newline="\n")
        if args.markdown is not None:
            args.markdown.write_text(
                render_markdown(report), encoding="utf-8", newline="\n"
            )
    except (OSError, ValueError, OverflowError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
