"""Check golden case pins, isolation, and coverage without running oracles."""

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from reproproof.cases import CaseSpec

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verify_case import PLATFORMS, pinned_image, snapshot, tree_hash

ROOT = Path(__file__).resolve().parents[1]
ECOSYSTEMS = {
    "python": "py",
    "node": "npm",
    "rust": "cargo",
    "go": "go",
    "maven": "maven",
    "cpp": "cpp",
}
REQUIRED = ("repair", "compatible")
SCAN_DIRS = ("benchmarks", "scripts", "tests", "docs")
PRIVATE_PATH = re.compile(rb"[a-z]:[/\\]+reproproof-[a-z0-9_-]+", re.IGNORECASE)
PRIVATE_DIRECTORY = re.compile(r"reproproof-(?:staging|golden)", re.IGNORECASE)
HASH = re.compile(r"[0-9a-f]{64}")


def cpu_arch(cpu: str) -> str:
    value = cpu.strip().lower()
    return PLATFORMS.get(value, value).removeprefix("linux/")


def is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def check_case(folder: Path, blocked: set[Path], errors: list[str]) -> CaseSpec | None:
    metadata = folder / "case.json"
    try:
        if is_link(metadata) or not metadata.is_file():
            raise ValueError("case.json must be a regular file")
        spec = CaseSpec.model_validate_json(metadata.read_bytes())
    except (OSError, ValueError) as error:
        errors.append(f"{folder.name}: invalid case.json ({error})")
        return None
    if spec.id != folder.name:
        errors.append(f"{folder.name}: case id does not match folder ({spec.id})")
    if spec.pins.dependency_artifacts:
        errors.append(f"{folder.name}: dependency_artifacts must be empty")
    if spec.outcome_class != "repair" and spec.negative_patch is not None:
        errors.append(
            f"{folder.name}: negative_patch must be null for {spec.outcome_class}"
        )
    project = folder / "project"
    if any(path == project or path.is_relative_to(project) for path in blocked):
        errors.append(
            f"{folder.name}: project tree contains a restricted file or directory"
        )
    else:
        try:
            source_hash = tree_hash(snapshot(project), spec.executable_files)
        except (OSError, ValueError):
            errors.append(f"{folder.name}: invalid or unreadable project tree")
        else:
            if source_hash != spec.pins.source_tree_sha256:
                errors.append(f"{folder.name}: project source-tree hash mismatch")
    try:
        if spec.target.label != f"{spec.target.os}/{spec.target.cpu}":
            raise ValueError("target label does not match OS/CPU")
        pinned_image(spec)
    except ValueError as error:
        detail = f" ({error})" if str(error) else ""
        errors.append(f"{folder.name}: pinned image does not resolve{detail}")
    for name in spec.oracle.files:
        oracle = folder / name
        try:
            if oracle in blocked or is_link(oracle) or not oracle.is_file():
                errors.append(
                    f"{folder.name}: oracle {name} is missing or not a regular file"
                )
            elif (
                hashlib.sha256(oracle.read_bytes()).hexdigest()
                != spec.pins.oracle_sha256[name]
            ):
                errors.append(f"{folder.name}: oracle {name} hash mismatch")
        except OSError:
            errors.append(f"{folder.name}: oracle {name} is unreadable")
    allowed = {"case.json", "project", *spec.oracle.files}
    try:
        for child in sorted(folder.iterdir()):
            if child.name not in allowed:
                errors.append(f"{folder.name}: undeclared case entry {child.name}")
    except OSError as error:
        errors.append(f"{folder.name}: unable to list case entries ({error})")
    return spec


def check_manifest(path: Path, cases: dict[str, CaseSpec], errors: list[str]) -> None:
    def manifest_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                errors.append(f"fixes-manifest.json: duplicate key {key}")
            result[key] = value
        return result

    try:
        if is_link(path):
            raise ValueError("manifest must be a regular file")
        manifest = json.loads(path.read_bytes(), object_pairs_hook=manifest_object)
        if not isinstance(manifest, dict):
            raise TypeError("manifest must be a JSON object")
    except (OSError, TypeError, ValueError) as error:
        errors.append(f"fixes-manifest.json: {error}")
        return
    repairs = {
        name: spec for name, spec in cases.items() if spec.outcome_class == "repair"
    }
    for name in sorted(manifest.keys() - repairs.keys()):
        errors.append(f"{name}: unexpected fixes-manifest.json entry")
    for name, spec in sorted(repairs.items()):
        if name not in manifest:
            errors.append(f"{name}: missing fixes-manifest.json entry")
            continue
        entry = manifest[name]
        if not isinstance(entry, dict):
            errors.append(f"{name}: patch manifest entry must be a JSON object")
            continue
        if set(entry) != {f"{spec.id}.patch", spec.negative_patch}:
            errors.append(
                f"{name}: patch names in fixes-manifest.json do not match case metadata"
            )
        for patch, digest in sorted(entry.items()):
            if not isinstance(digest, str) or not HASH.fullmatch(digest):
                errors.append(f"{name}: invalid SHA-256 for manifest patch {patch}")


def scan_private_material(root: Path, errors: list[str]) -> set[Path]:
    def scan_error(error: OSError) -> None:
        errors.append(f"Unable to scan repository files ({error})")

    blocked = set()
    for name in SCAN_DIRS:
        directory = root / name
        if is_link(directory):
            errors.append(f"{name}: repository scan directory must not be a link")
            continue
        if not directory.exists():
            continue
        for current, dirs, files in os.walk(directory, onerror=scan_error):
            for child in sorted([*dirs, *files]):
                path = Path(current) / child
                relative = path.relative_to(root).as_posix()
                if child.lower().startswith(".env"):
                    blocked.add(path)
                    if child in dirs:
                        dirs.remove(child)
                    continue
                if PRIVATE_DIRECTORY.fullmatch(child):
                    blocked.add(path)
                    errors.append(f"{relative}: private patch directory name")
                    if child in dirs:
                        dirs.remove(child)
                    continue
                if child.lower().endswith(".patch"):
                    blocked.add(path)
                    errors.append(
                        f"{relative}: patch files must be kept outside the repository"
                    )
                    if child in dirs:
                        dirs.remove(child)
                    continue
                if is_link(path):
                    if child in dirs:
                        dirs.remove(child)
                    continue
                if child in files and path.is_file():
                    try:
                        if PRIVATE_PATH.search(path.read_bytes()):
                            errors.append(
                                f"{relative}: contains a private patch-folder path"
                            )
                    except OSError as error:
                        scan_error(error)
    return blocked


def check_repository(root: Path, host_arch: str = "arm64") -> dict[str, Any]:
    errors: list[str] = []
    blocked = scan_private_material(root, errors)
    cases_root = root / "benchmarks" / "cases"
    cases: dict[str, CaseSpec] = {}
    if is_link(root / "benchmarks") or is_link(cases_root):
        errors.append("benchmarks/cases: case directory must not be a link")
    else:
        try:
            for folder in sorted(cases_root.iterdir()):
                if is_link(folder) or not folder.is_dir():
                    errors.append(f"{folder.name}: expected a golden case directory")
                elif folder in blocked:
                    continue
                elif (spec := check_case(folder, blocked, errors)) is not None:
                    cases[folder.name] = spec
            check_manifest(root / "benchmarks" / "fixes-manifest.json", cases, errors)
        except OSError as error:
            errors.append(f"benchmarks/cases: {error}")
    architecture = cpu_arch(host_arch)
    architectures = sorted({cpu_arch(spec.target.cpu) for spec in cases.values()})
    if len(architectures) < 2:
        errors.append("Coverage requires at least two distinct CPU architectures")
    counts = Counter(
        (
            ECOSYSTEMS[spec.ecosystem],
            spec.outcome_class,
            spec.target.label,
            "native" if cpu_arch(spec.target.cpu) == architecture else "emulated",
        )
        for spec in cases.values()
    )
    for ecosystem in ECOSYSTEMS.values():
        for outcome in REQUIRED:
            if not any(key[:2] == (ecosystem, outcome) for key in counts):
                errors.append(f"Coverage missing {ecosystem} {outcome}")
    return {
        "passed": not errors,
        "host_arch": architecture,
        "cpu_architectures": architectures,
        "cases_checked": len(cases),
        "coverage": [
            {
                "ecosystem": ecosystem,
                "outcome_class": outcome,
                "platform": platform,
                "execution": execution,
                "cases": count,
            }
            for (ecosystem, outcome, platform, execution), count in sorted(
                counts.items()
            )
        ],
        "errors": sorted(errors),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-arch", default="arm64")
    parser.add_argument(
        "--output", type=Path, help="write JSON to a file instead of stdout"
    )
    args = parser.parse_args(argv)
    report = check_repository(ROOT, args.host_arch)
    print(
        f"{'Ecosystem':<10} {'Outcome':<14} {'Platform':<17} {'Execution':<10} Cases",
        file=sys.stderr,
    )
    for row in report["coverage"]:
        print(
            f"{row['ecosystem']:<10} {row['outcome_class']:<14} {row['platform']:<17} "
            f"{row['execution']:<10} {row['cases']}",
            file=sys.stderr,
        )
    for error in report["errors"]:
        print(error, file=sys.stderr)
    output = json.dumps(report, indent=2) + "\n"
    if args.output is None:
        print(output, end="")
    else:
        try:
            args.output.write_text(output, encoding="utf-8", newline="\n")
        except OSError:
            print("Could not write the JSON report.", file=sys.stderr)
            return 1
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
