"""Validate the G1 acceptance receipts offline."""

import argparse
import hashlib
import json
import re
import stat
import sys
from collections.abc import Callable
from difflib import unified_diff
from io import BytesIO
from pathlib import Path
from typing import Literal, TypedDict
from zipfile import BadZipFile, ZipFile

from pydantic import BaseModel, ConfigDict, Field

from reproproof.cases import CaseSpec
from reproproof.contracts import SHA256
from reproproof.job_output import ARCHIVE, ReportBase
from reproproof.job_report_v1 import read_report
from reproproof.output_safety import credential_content
from reproproof.source_tree import is_link, read_regular_file, snapshot, tree_hash
from reproproof.targets import PYTHON_DIGESTS, PYTHON_RUNTIME

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_g0_signoff import has_ip_address
from scripts.report_schema import load_json, validate_report_schema

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence/g1"
RECEIPT_LIMIT = 64 * 1024
MANIFEST = "SHA256SUMS"
REPORT_ONLY = frozenset({"report.json", "logs.txt"})
REPAIRED = REPORT_ONLY | {ARCHIVE, "dependency.diff", "report.html", "RUN.txt"}
RECEIPT = "receipt.json"
CAPS = {
    ARCHIVE: 4 * 1024 * 1024,
    "report.json": 1024 * 1024,
    "dependency.diff": RECEIPT_LIMIT,
    MANIFEST: 4096,
    RECEIPT: RECEIPT_LIMIT,
}
EXPECTED = {
    "repair": (0, "repaired", True, REPAIRED),
    "compatible": (0, "compatible", False, REPORT_ONLY),
    "unrepairable": (1, "not_repaired", False, REPORT_ONLY),
}
PRIVATE = {
    "home path": r"(?:/(?:home|users|private/var/folders|var/folders)/|(?:^|[\s\"'])~/)",
    "drive path": r"(?<!\w)[a-z]:[/\\]",
    "UNC path": r"\\\\[^\\/\s\"']+[\\/][^\\/\s\"']+",
    "username": r"\b(?:user(?:name)?|login)[\"']?[ \t]*[:=][ \t]*[\"']?[\w.-]+",
    "email": r"[\w.+-]+@[\w.-]+\.[a-z]{2,}",
    "hostname": r"://|\blocalhost\b|\bhost(?:name)?[\"']?[ \t]*[:=][ \t]*[\"']?[\w.-]+",
    "account ID": r"(?<![\w.-])\d{12}(?![\w.-])",
}
DOTTED_HOST = re.compile(
    r"(?<![\w.-])(?:[\w-]+\.)+(?P<suffix>[a-z]{2,})(?![\w-]|\.[\w-])",
    re.IGNORECASE,
)
FILE_SUFFIXES = {
    "py",
    "pyc",
    "txt",
    "json",
    "zip",
    "diff",
    "html",
    "md",
    "toml",
    "yaml",
    "yml",
    "cfg",
    "ini",
    "log",
    "whl",
    "lock",
}
PIN = re.compile(rb"([A-Za-z0-9][A-Za-z0-9_.-]*==)([A-Za-z0-9][A-Za-z0-9.+!_-]*)(\n?)")


class GateError(ValueError):
    pass


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    os: Literal["linux"]
    cpu: Literal["amd64", "arm64", "ppc64le", "riscv64", "s390x"]
    runtime: str
    execution: Literal["native", "emulated"]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_version: Literal["1"] = "1"
    case_id: str
    command: list[str]
    exit_code: int
    outcome: Literal["repaired", "compatible", "not_repaired"]
    state: Literal["success", "failure"]
    elapsed_seconds: float = Field(gt=0, le=86400, allow_inf_nan=False)
    verified: bool
    observed: Observation
    image_digest: str
    artifact_sha256: dict[str, SHA256]
    original_before: SHA256
    original_after: SHA256


class Report(TypedDict):
    passed: bool
    pending: bool
    cases_checked: int
    errors: list[str]


def case_specs(root: Path) -> dict[Path, CaseSpec]:
    """Select the Python linux/ppc64le cases covered by G1."""
    result: dict[Path, CaseSpec] = {}
    for path in sorted((root / "benchmarks/cases").glob("py-*/case.json")):
        if is_link(path.parent.lstat()):
            raise GateError("Linked case directory")
        spec = CaseSpec.model_validate_json(read_regular_file(path, RECEIPT_LIMIT))
        if spec.id != path.parent.name or spec.ecosystem != "python":
            raise GateError("Invalid Python case metadata")
        if spec.target.label != f"{spec.target.os}/{spec.target.cpu}":
            raise GateError(f"{spec.id}: target label does not match OS/CPU")
        if spec.target.cpu == "ppc64le":
            result[path] = spec
    if (
        len(result) != len(EXPECTED)
        or {spec.outcome_class for spec in result.values()} != EXPECTED.keys()
    ):
        raise GateError("Expected one Python case per G1 outcome")
    return result


def recorded_command(spec: CaseSpec) -> list[str]:
    return [
        "reproproof",
        "repair",
        "--case",
        f"benchmarks/cases/{spec.id}/case.json",
        "--output-dir",
        f"<artifacts>/{spec.id}",
        "--json",
    ]


def checksum_lines(hashes: dict[str, str]) -> bytes:
    return "".join(
        f"{digest}  {name}\n" for name, digest in sorted(hashes.items())
    ).encode("ascii")


def manifest_matches(manifest: bytes, hashes: dict[str, str]) -> bool:
    # CLI artifacts are sorted by Path, whose ordering differs by operating system.
    records = manifest.splitlines()
    return len(records) == len(hashes) and set(records) == set(
        checksum_lines(hashes).splitlines()
    )


def scan_text(name: str, data: bytes) -> None:
    if b"\r" in data:
        raise GateError(f"{name}: CRLF or carriage return")
    try:
        content = data.decode("utf-8")
    except UnicodeError:
        raise GateError(f"{name}: expected UTF-8") from None
    if credential_content(data):
        raise GateError(f"{name}: Evidence contains private data (credential)")
    for kind, pattern in PRIVATE.items():
        if re.search(pattern, content, re.IGNORECASE):
            raise GateError(f"{name}: Evidence contains private data ({kind})")
    if any(
        match["suffix"].lower() not in FILE_SUFFIXES
        and not re.match(r"==[0-9]", content[match.end() :])
        for match in DOTTED_HOST.finditer(content)
    ):
        raise GateError(f"{name}: Evidence contains private data (hostname)")
    if has_ip_address(content, allow_release_versions=True):
        raise GateError(f"{name}: Evidence contains private data (IP address)")


def read_evidence(path: Path) -> bytes:
    try:
        data = read_regular_file(path, CAPS[path.name])
    except (OSError, ValueError):
        raise GateError(
            f"{path.name}: missing, linked, or oversized evidence file"
        ) from None
    if path.name != ARCHIVE:
        scan_text(path.name, data)
    if path.suffix == ".json":
        try:
            decoded = load_json(data)
        except ValueError:
            raise GateError(
                f"{path.name}: Invalid JSON or Duplicate JSON key"
            ) from None
        scan_text(path.name, json.dumps(decoded, ensure_ascii=False).encode())
    return data


def retained_names(spec: CaseSpec) -> frozenset[str]:
    return frozenset(
        {"report.json", MANIFEST}
        | ({ARCHIVE, "dependency.diff"} if spec.outcome_class == "repair" else set())
    )


def report_facts(report: ReportBase) -> tuple[str, bool, str, int, Observation]:
    result = report.result
    if (
        result is None
        or result.execution.environment is None
        or report.validation != "supplied-oracle"
        or report.test_oracle_existed is not True
    ):
        raise GateError("report.json: missing execution or supplied oracle")
    profile = result.execution.environment
    outcome = (
        "repaired"
        if result.verified
        else "compatible"
        if result.execution.state == "success"
        else "not_repaired"
    )
    state = "failure" if outcome == "not_repaired" else "success"
    if (
        report.outcome != outcome
        or report.state != state
        or result.execution.state != state
    ):
        raise GateError("report.json: inconsistent execution verdict")
    runtime_evidence = [item for item in profile.provenance if item.source == "docker"]
    if len(runtime_evidence) != 1:
        raise GateError("report.json: missing Docker target provenance")
    host = load_json(runtime_evidence[0].reference.encode())["host"]
    execution = "native" if host["cpu"] == profile.observed.cpu else "emulated"
    if host["cpu"] not in PYTHON_DIGESTS and host["cpu"] not in ("s390x", "riscv64"):
        raise GateError("report.json: unknown daemon architecture")
    if profile.execution != execution or not profile.requested.accepts(
        profile.observed
    ):
        raise GateError("report.json: inconsistent execution platform")
    observed = Observation.model_validate(
        {
            "os": profile.observed.os,
            "cpu": profile.observed.cpu,
            "runtime": profile.observed.runtime,
            "execution": execution,
        }
    )
    return outcome, result.verified, state, int(state == "failure"), observed


def check_case(spec: CaseSpec, result: Evidence, artifact_manifest: bytes) -> None:
    code, outcome, verified, filenames = EXPECTED[spec.outcome_class]
    if result.case_id != spec.id or result.command != recorded_command(spec):
        raise GateError("Case identity or command does not match")
    if (result.exit_code, result.outcome, result.verified, result.state) != (
        code,
        outcome,
        verified,
        "failure" if code else "success",
    ):
        raise GateError("Exit status, outcome or verification does not match")
    if (
        result.original_before != result.original_after
        or result.original_before != spec.pins.source_tree_sha256
    ):
        raise GateError("Original tree digests do not match the golden pin")
    if (result.observed.os, result.observed.cpu, result.observed.runtime) != (
        spec.target.os,
        spec.target.cpu,
        PYTHON_RUNTIME,
    ) or result.image_digest != spec.pins.runner_image_digest:
        raise GateError("Observed target or image does not match")
    if result.artifact_sha256.keys() != filenames | {MANIFEST}:
        raise GateError("Unexpected artifact names in the receipt")
    if (
        result.artifact_sha256[MANIFEST]
        != hashlib.sha256(artifact_manifest).hexdigest()
    ):
        raise GateError("Artifact manifest hash does not match")
    if not manifest_matches(
        artifact_manifest, {name: result.artifact_sha256[name] for name in filenames}
    ):
        raise GateError("Artifact names or hashes do not match the captured manifest")


def check_zip(
    project: Path, spec: CaseSpec, report: ReportBase, archive: bytes, diff: bytes
) -> None:
    original = snapshot(project)
    if tree_hash(original, spec.executable_files) != spec.pins.source_tree_sha256:
        raise GateError("The checked-out source differs from its pin")
    try:
        with ZipFile(BytesIO(archive)) as source:
            members = source.infolist()
            if source.comment or any(item.comment or item.extra for item in members):
                raise GateError("ZIP contains comments or extra fields")
            for item in members:
                # The local header may declare an extra field absent from the directory.
                if (
                    archive[item.header_offset + 28 : item.header_offset + 30]
                    != b"\0\0"
                ):
                    raise GateError("ZIP contains local extra fields")
                scan_text("ZIP member name", item.orig_filename.encode())
            if (
                len(members) != len(original)
                or {item.filename for item in members} != original.keys()
            ):
                raise GateError("ZIP member set differs from the pinned tree")
            if sum(item.file_size for item in members) > CAPS[ARCHIVE] or any(
                not stat.S_ISREG(item.external_attr >> 16) for item in members
            ):
                raise GateError("ZIP contains oversized or non-regular members")
            for item in members:
                if (
                    item.filename != "requirements.txt"
                    and hashlib.sha256(source.read(item)).hexdigest()
                    != original[item.filename][0]
                ):
                    raise GateError("ZIP changed a file outside the expected pin")
            after = source.read("requirements.txt")
    except (OSError, BadZipFile, KeyError, RuntimeError, NotImplementedError):
        raise GateError("Invalid repaired ZIP") from None
    before = read_regular_file(project / "requirements.txt", RECEIPT_LIMIT)
    previous, updated = (
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
    )
    changes = [(old, new) for old, new in zip(previous, updated) if old != new]
    if (
        len(previous) != len(updated)
        or len(changes) != 1
        or spec.allowed_edits != ["requirements.txt"]
    ):
        raise GateError("ZIP must contain a single allowed pin change")
    old_pin, new_pin = map(PIN.fullmatch, changes[0])
    if (
        old_pin is None
        or new_pin is None
        or old_pin[1] != new_pin[1]
        or old_pin[2] == new_pin[2]
    ):
        raise GateError("ZIP must change only the pinned version")
    if old_pin[3] != new_pin[3]:
        raise GateError("ZIP must preserve the pin line ending")
    scan_text("ZIP requirements.txt", after)
    lines = unified_diff(
        before.decode().splitlines(keepends=True),
        after.decode().splitlines(keepends=True),
        fromfile="a/requirements.txt",
        tofile="b/requirements.txt",
        n=0,
    )
    expected = "".join(
        line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
        for line in lines
    )
    if (
        report.result is None
        or report.result.execution.diff != expected
        or diff != expected.encode()
    ):
        raise GateError("Dependency diff differs from the exact single-pin change")
    candidate = report.result.candidate
    if candidate is None or len(candidate.edits) != 1:
        raise GateError("Report does not identify one manifest edit")
    edit = candidate.edits[0]
    if (edit.path, edit.op, edit.before_sha256, edit.replacement) != (
        "requirements.txt",
        "replace",
        hashlib.sha256(before).hexdigest(),
        after.decode(),
    ):
        raise GateError("ZIP does not match the reported manifest edit")


def check_bundle(
    root: Path, project: Path, spec: CaseSpec, data: dict[str, bytes]
) -> None:
    content = data[RECEIPT]
    try:
        document = load_json(content)
    except ValueError:
        raise GateError("receipt.json: Invalid JSON or Duplicate JSON key") from None
    receipt = Evidence.model_validate(document)
    if content != (receipt.model_dump_json(indent=2) + "\n").encode():
        raise GateError("Receipt JSON is not canonical")
    check_case(spec, receipt, data[MANIFEST])
    for name in retained_names(spec):
        if hashlib.sha256(data[name]).hexdigest() != receipt.artifact_sha256[name]:
            raise GateError(f"{name}: artifact hash does not match")
    raw = data["report.json"]
    try:
        report = read_report(raw)
        schema = f"v{report.report_version}.schema.json"
        validate_report_schema(raw, root / "docs/reports" / schema)
    except ValueError:
        raise GateError(
            "report.json: Report does not match its published JSON Schema"
        ) from None
    if report_facts(report) != (
        receipt.outcome,
        receipt.verified,
        receipt.state,
        receipt.exit_code,
        receipt.observed,
    ):
        raise GateError(
            "Receipt verdict or observed execution disagrees with report.json"
        )
    if (
        report.image_digest != receipt.image_digest
        or report.source_tree_sha256 != receipt.original_before
    ):
        raise GateError("report.json: image or original digest disagrees with receipt")
    if report.archive_sha256 != receipt.artifact_sha256.get(ARCHIVE):
        raise GateError("ZIP hash disagrees with report.json")
    if ARCHIVE in data:
        check_zip(project, spec, report, data[ARCHIVE], data["dependency.diff"])


def check_repository(
    root: Path,
    evidence: Path,
    *,
    allow_missing: bool = False,
    gate: str = "G1",
    select: Callable[[Path], dict[Path, CaseSpec]] = case_specs,
    inspect: Callable[[CaseSpec, dict[str, bytes]], None] | None = None,
) -> Report:
    """Check a gate's receipts. `inspect` can only add checks to each case."""
    report: Report = {
        "passed": False,
        "pending": False,
        "cases_checked": 0,
        "errors": [],
    }
    errors = report["errors"]
    if (
        not evidence.exists()
        and not evidence.is_symlink()
        and not evidence.is_junction()
    ):
        report["pending"] = True
        if not allow_missing:
            errors.append(f"{gate} evidence is missing")
        return report
    try:
        if (
            is_link(evidence.lstat())
            or not evidence.is_dir()
            or evidence.absolute().resolve() != evidence.absolute()
        ):
            raise GateError("Evidence must be a regular directory")
        cases = select(root)
        names = {spec.id for spec in cases.values()}
        if {path.name for path in evidence.iterdir()} != names | {MANIFEST}:
            errors.append(
                f"The {gate} evidence file set does not match the Python cases"
            )
        hashes = {}
        for path, spec in cases.items():
            try:
                directory = evidence / spec.id
                if is_link(directory.lstat()) or not directory.is_dir():
                    raise GateError("Case evidence directory is linked or invalid")
                expected = retained_names(spec) | {RECEIPT}
                if {file.name for file in directory.iterdir()} != expected:
                    raise GateError("Case evidence has unknown or missing files")
                data = {
                    name: read_evidence(directory / name) for name in sorted(expected)
                }
                for name, raw in data.items():
                    hashes[f"{spec.id}/{name}"] = hashlib.sha256(raw).hexdigest()
                check_bundle(root, path.parent / "project", spec, data)
                if inspect is not None:
                    inspect(spec, data)
                report["cases_checked"] += 1
            except GateError as error:
                errors.append(f"{spec.id}: {error}")
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RecursionError,
            ):
                errors.append(f"{spec.id}: Evidence is missing or invalid")
        if read_evidence(evidence / MANIFEST) != checksum_lines(hashes):
            errors.append("The receipt checksum manifest does not match")
    except GateError as error:
        errors.append(str(error))
    except (OSError, ValueError, UnicodeError):
        errors.append(f"Could not read the {gate} evidence or case metadata")
    report["passed"] = not errors
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, default=EVIDENCE)
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Report pending when no evidence directory exists",
    )
    options = parser.parse_args()
    report = check_repository(
        ROOT, options.evidence_dir, allow_missing=options.allow_missing
    )
    print(json.dumps(report, indent=2))
    print(
        "G1 "
        + (
            "passed"
            if report["passed"]
            else "pending"
            if report["pending"]
            else "failed"
        ),
        file=sys.stderr,
    )
    for error in report["errors"]:
        print(error, file=sys.stderr)
    if report["pending"] and options.allow_missing:
        print(
            "::notice::G1 pending. Live acceptance evidence is missing.",
            file=sys.stderr,
        )
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
