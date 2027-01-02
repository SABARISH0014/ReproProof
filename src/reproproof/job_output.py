"""Versioned job reports and atomic downloadable output."""

import ctypes
import hashlib
import json
import os
import stat
import sys
import unicodedata
from collections.abc import Callable, Iterator
from functools import lru_cache
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal, Self
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from reproproof import __version__
from reproproof.acquisition import _safe_name, exclusion_category
from reproproof.ai_failover import ANSWERED
from reproproof.ai_provider import KeyRing
from reproproof.classifier import redact, sanitized_log
from reproproof.contracts import SHA256, JobId, JobState, RepairResult
from reproproof.execution import InstallPolicy
from reproproof.key_guard import KEY_IN_NAME, hide_keys, holds_key, visible
from reproproof.npm_errors import OUTAGES, Cause
from reproproof.output_safety import credential_content, sensitive_path
from reproproof.repair import (
    Attempt,
    RepairMethod,
    RepairValidation,
    check_repair_contract,
)
from reproproof.search_fallback import FallbackReason, LineKind
from reproproof.search_loop import RunKind, RunStatus
from reproproof.search_structures import Termination
from reproproof.source_tree import is_link, read_regular_file

MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
ARCHIVE = "repaired-source.zip"
JobOutcome = Literal[
    "repaired",
    "compatible",
    "baseline_failed",
    "not_repaired",
    "internal_error",
    "unavailable",
    "cancelled",
]
REPORT_STATES = {
    "repaired": JobState.SUCCESS,
    "compatible": JobState.SUCCESS,
    "baseline_failed": JobState.FAILURE,
    "not_repaired": JobState.FAILURE,
    "internal_error": JobState.FAILURE,
    "unavailable": JobState.UNAVAILABLE,
    "cancelled": JobState.CANCELLED,
}
UNVERIFIED_OUTCOMES = (
    "compatible",
    "baseline_failed",
    "not_repaired",
    "internal_error",
    "unavailable",
    "cancelled",
)
ORACLE_FLAGS: dict[str, tuple[bool | None, ...]] = {
    "install-only": (False,),
    "declared-tests": (True,),
    "supplied-oracle": (True,),
    "not-run": (False, None),
}


# How far a published repair was checked, by validation mode.
REPAIR_VALIDATION: dict[str, RepairValidation] = {
    "install-only": "limited",
    "declared-tests": "limited",
    "supplied-oracle": "full",
}
LIMITED_NOTE = "Limited validation. No supplied oracle checked this repair."


class PackageError(ValueError):
    """The requested package could not be emitted safely."""


def rename_new(staged: Path, output: Path) -> None:
    """Atomically publish a directory without replacing another writer's output."""
    if os.name == "nt":
        staged.rename(output)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(staged), os.fsencode(output)
    status: int
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        status = libc.renameat2(
            -100, source, -100, destination, 1
        )  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        status = libc.renamex_np(source, destination, 4)  # RENAME_EXCL
    else:
        raise PackageError(
            "Atomic publication without replacement is unavailable on this host"
        )
    if status:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), output)


Count = Annotated[int, Field(ge=0)]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class _SearchPart(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SearchPackage(_SearchPart):
    name: str
    specifier: str


class SearchLog(_SearchPart):
    """What the search read from one failed install log."""

    category: str
    rule_id: str
    packages: tuple[SearchPackage, ...]
    precision: str
    fully_named: bool
    log_sha256: SHA256
    log_bytes: Count
    log_capped: bool


class SearchRun(_SearchPart):
    label: str
    kind: RunKind
    edits: tuple[str, ...]
    status: RunStatus
    step: str
    seconds: Seconds
    log: SearchLog | None


class SearchLimitValues(_SearchPart):
    generated: Count
    follow_up_reserve: Count
    runs: Count
    extra_runs: Count
    checks: Count
    edits: Count
    wall_seconds: Seconds


class SearchReport(_SearchPart):
    """The record of one bounded search. Its status is not the job's outcome."""

    status: Termination
    reason: str
    elapsed_seconds: Seconds
    limits: SearchLimitValues
    generated: Count
    used: dict[str, Count]
    runs: tuple[SearchRun, ...]
    candidate: tuple[str, ...] | None
    unstable: tuple[tuple[str, ...], ...]
    passed_once: tuple[str, ...] | None
    diff: str | None
    unknown: tuple[str, ...]


class UnreadableLineReport(_SearchPart):
    line: Annotated[int, Field(ge=1)] | None
    kind: LineKind


class FallbackReport(_SearchPart):
    """Why the single-pass method took over.

    This record holds no line's text. The edited manifest in the result does.
    """

    reasons: tuple[FallbackReason, ...]
    unreadable_lines: tuple[UnreadableLineReport, ...]
    # Lines that include a file which could not be checked for the package.
    unchecked_includes: tuple[Annotated[int, Field(ge=1)], ...]


class AiChange(_SearchPart):
    """One change of the chosen candidate, and which model suggested it."""

    package: str
    version: str
    provider: str
    model: str


class AiReportBase(_SearchPart):
    """What the AI used. It holds no text of a conversation."""

    chosen: tuple[AiChange, ...]
    # Every request that was attempted, with or without a usable answer.
    requests: Count
    # Counted against the limit. Without numbers from the provider, the reserved tokens.
    tokens: Count
    tokens_estimated: bool
    tool_calls: Count
    switched: bool
    tried_providers: tuple[str, ...]
    # Why no further answer came, if the AI's work ended before the search.
    ending: str | None
    ending_reason: str | None
    # Every question, suggestion and request, without their text.
    details: dict[str, Any]


class AiReport(AiReportBase):
    # How many requests brought an answer that passed all checks and could be used.
    usable_answers: Count
    # Time in pauses before a new try, and time in requests. Both count towards the limit of
    # the job. Absent from reports written before Day 29.
    pause_seconds: Seconds | None = None
    request_seconds: Seconds | None = None

    @model_validator(mode="after")
    def validate_answers(self) -> Self:
        if self.usable_answers > self.requests:
            raise ValueError("There cannot be more answers than requests")
        return self


def ai_report(
    details: dict[str, Any], chosen: tuple[dict[str, object], ...] = ()
) -> AiReport:
    job = details["ai"]
    usage = job["usage"]
    return AiReport.model_validate(
        {
            "chosen": chosen,
            "requests": usage["requests"],
            "usable_answers": sum(step["action"] == ANSWERED for step in job["steps"]),
            "pause_seconds": job["pause_seconds"],
            "request_seconds": job["request_seconds"],
            "tokens": usage["tokens"],
            "tokens_estimated": usage["tokens_estimated"],
            "tool_calls": usage["tool_calls"],
            "switched": job["switched"],
            "tried_providers": job["tried_providers"],
            "ending": job["ending"],
            "ending_reason": job["reason"],
            "details": details,
        }
    )


class HybridOrigin(_SearchPart):
    """Who proposed a change: a rule, or a model of a provider."""

    source: Literal["rule", "ai"]
    rule: str | None = None
    provider: str | None = None
    model: str | None = None

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        by_rule = self.rule is not None
        by_ai = self.provider is not None and self.model is not None
        no_ai = self.provider is None and self.model is None
        if not (by_rule and no_ai if self.source == "rule" else by_ai and not by_rule):
            raise ValueError("An origin names either a rule or a provider and a model")
        return self


class HybridChange(_SearchPart):
    package: str
    version: str
    # The rules first, and then the models as they came.
    origins: Annotated[tuple[HybridOrigin, ...], Field(min_length=1)]


class HybridCandidateReport(_SearchPart):
    changes: Annotated[tuple[HybridChange, ...], Field(min_length=1)]
    proposed_by: Annotated[tuple[Literal["rule", "ai"], ...], Field(min_length=1)]
    # Its place among all tested candidates, from 1.
    place: Annotated[int, Field(ge=1)] | None
    tested: Literal["not_tested", "before_ai", "after_ai"]
    rules_would_choose: bool | None


class HybridReport(_SearchPart):
    """What the rules and the AI did in one hybrid search.

    `first_difference` and `stopped_by_ai` do not prove that the AI changed nothing. Read
    the status of the search and the record of the AI as well.
    """

    rule_tries: Count
    ai_reserve: Count
    turned_to_ai_after: Count | None
    ai_asked: bool
    first_difference: Annotated[int, Field(ge=1)] | None
    stopped_by_ai: bool
    final_candidate_place: Annotated[int, Field(ge=1)] | None
    candidates: tuple[HybridCandidateReport, ...]

    @property
    def final_changes(self) -> tuple[HybridChange, ...]:
        """The changes of the candidate that the search ended with, if there is one."""
        if self.final_candidate_place is None:
            return ()
        (final,) = (
            item for item in self.candidates if item.place == self.final_candidate_place
        )
        return final.changes


class FixedVersionsReport(_SearchPart):
    """The upper limits and the saved index data of a comparison run."""

    limits_sha256: SHA256
    index_sha256: dict[str, SHA256]
    # Packages that the job asked about without saved data. The live index is never asked.
    missing_index_data: tuple[str, ...]
    # Runs whose failure names no package, because a limit had a part in pip's conflict.
    limit_conflicts: Count
    limit_conflict_runs: tuple[str, ...]

    @model_validator(mode="after")
    def validate_count(self) -> Self:
        if self.limit_conflicts != len(self.limit_conflict_runs):
            raise ValueError("The number of limit conflicts does not match the runs")
        return self


class NpmUnavailable(_SearchPart):
    """Why an npm job has no result. Only an outage may be repeated.

    Everything else would come back, so it is a real result: not repaired by the search.
    """

    kind: Literal["outage", "result"]
    cause: Cause

    @model_validator(mode="after")
    def validate_kind(self) -> Self:
        if (self.kind == "outage") != (self.cause in OUTAGES):
            raise ValueError("The kind does not match the cause")
        return self


class NpmChange(_SearchPart):
    package: str
    before: str
    after: str


class NpmSkipped(_SearchPart):
    version: str
    reason: str


class NpmReport(_SearchPart):
    """What only an npm job has to say. The search itself is in `search`."""

    test: Literal["not declared", "not run", "failed", "passed"]
    unavailable: NpmUnavailable | None = None
    # The version that ended the search, also if it was rejected.
    change: NpmChange | None = None
    changed_files: tuple[str, ...] = ()
    # Versions that were left out without a try. The list can be shorter than the count.
    skipped: tuple[NpmSkipped, ...] = ()
    skipped_count: Count = 0


class Ipv4Fallback(_SearchPart):
    """One connection for which IPv6 failed and IPv4 was used."""

    # A name, never an address: its last part begins with a letter.
    host: Annotated[str, Field(pattern=r"^([a-z0-9-]+\.)+[a-z][a-z0-9-]*$")]
    lost_seconds: Seconds


class ReportBase(BaseModel):
    """The fields that both report versions share."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: JobId
    state: JobState
    outcome: JobOutcome
    reason: str
    result: RepairResult | None
    attempts: tuple[Attempt, ...] = ()
    install_policy: InstallPolicy
    elapsed_seconds: float = Field(ge=0)
    # Preserve the published schemas while reporting the running tool version.
    tool_version: str = Field(
        default=__version__, json_schema_extra={"default": "0.0.1"}
    )
    tool_sha256: SHA256
    image: str
    image_digest: str
    input_sha256: SHA256 | None
    source_tree_sha256: SHA256 | None
    validation: Literal["install-only", "declared-tests", "supplied-oracle", "not-run"]
    test_oracle_existed: bool | None
    archive_sha256: SHA256 | None = None
    exclusions: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    # These four are absent from reports written before version 0.2.0.
    repair_method: RepairMethod | None = None
    repair_validation: RepairValidation | None = None
    search: SearchReport | None = None
    fallback: FallbackReport | None = None

    def check_shared(self) -> None:
        """Check what both report versions demand."""
        if self.state != REPORT_STATES[self.outcome]:
            raise ValueError("Job state does not match the report outcome")
        if self.outcome != "repaired" and self.archive_sha256 is not None:
            raise ValueError("Only a repaired report can contain an archive")
        if (
            self.outcome in UNVERIFIED_OUTCOMES
            and self.result is not None
            and self.result.verified
        ):
            raise ValueError("This report outcome cannot contain a verified repair")
        if self.test_oracle_existed not in ORACLE_FLAGS[self.validation]:
            raise ValueError("Test oracle flag does not match the validation mode")
        # The published schemas also tie the value to the validation mode.
        if self.repair_validation is not None and self.outcome != "repaired":
            raise ValueError("Only a repaired report has a repair validation")


class JobReportDraft(ReportBase):
    """Report version 2. `result.verified` means that a supplied oracle passed twice.

    In version 1 it was also true for limited repairs. Never compare the two.
    """

    report_version: Literal["2"] = "2"
    # Empty for `analyse`.
    strategy: Literal["rule", "ai", "hybrid"] | None = None
    ai: AiReport | None = None
    # Who proposed each candidate of a hybrid search. Set only if that search began.
    hybrid: HybridReport | None = None
    # Set only for runs with upper limits and saved index data.
    fixed_versions: FixedVersionsReport | None = None
    # Connections of our own program, so none of pip in a container. Absent from reports
    # written before Day 30.
    ipv4_fallbacks: tuple[Ipv4Fallback, ...] | None = None
    # Set only for npm projects. Absent from reports written before Day 33.
    npm: NpmReport | None = None


def _const(**values: object) -> dict[str, Any]:
    return {name: {"const": value} for name, value in values.items()}


def _verified(value: bool) -> dict[str, Any]:
    return {"properties": _const(verified=value), "required": ["verified"]}


def _report_schema(schema: dict[str, Any]) -> None:
    # The version decides what `verified` means, so it may not be left out.
    schema["required"] = ["report_version", *schema["required"]]
    rules: list[tuple[dict[str, Any], dict[str, Any], list[str]]] = []
    for outcome, state in REPORT_STATES.items():
        then: dict[str, Any] = _const(state=state.value)
        required = ["archive_sha256", "result", "repair_validation"]
        if outcome == "repaired":
            then |= {
                "archive_sha256": {"type": "string"},
                "result": {"type": "object"},
                "repair_validation": {"enum": ["full", "limited"]},
            }
        else:
            then |= {
                "archive_sha256": {"type": "null"},
                "repair_validation": {"type": "null"},
                "result": {"properties": _const(verified=False)},
            }
            required = []
        rules.append((_const(outcome=outcome), then, required))
    for validation, flags in ORACLE_FLAGS.items():
        allowed = [None, *filter(None, [REPAIR_VALIDATION.get(validation)])]
        rules.append(
            (
                _const(validation=validation),
                {
                    "test_oracle_existed": {"enum": list(flags)},
                    "repair_validation": {"enum": allowed},
                },
                [],
            )
        )
    for repair, verified in (("full", True), ("limited", False)):
        rules.append(
            (_const(repair_validation=repair), {"result": _verified(verified)}, [])
        )
    nothing = {"type": "null"}
    for strategy in ("rule", None):
        rules.append((_const(strategy=strategy), {"ai": nothing}, []))
    for strategy in ("rule", "ai", None):
        rules.append((_const(strategy=strategy), {"hybrid": nothing}, []))
    schema["allOf"] = [
        {
            "if": {"properties": when, "required": list(when)},
            "then": {"properties": then, "required": required},
        }
        for when, then, required in rules
    ]


class JobReport(JobReportDraft):
    model_config = ConfigDict(json_schema_extra=_report_schema)

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        self.check_shared()
        if self.outcome == "repaired":
            if self.result is None or self.archive_sha256 is None:
                raise ValueError("A repaired report requires a result and an archive")
            if self.repair_validation is None or (
                self.repair_validation != REPAIR_VALIDATION.get(self.validation)
            ):
                raise ValueError("The repair validation does not match its checks")
            if self.result.verified != (self.repair_validation == "full"):
                raise ValueError("Only a fully validated repair is verified")
            # The contract checks edits and evidence only for verified repairs, but a
            # limited repair is published too.
            check_repair_contract(self.result)
        if self.ai is not None and self.strategy not in ("ai", "hybrid"):
            raise ValueError("Only an AI or hybrid search has a record of the AI")
        if self.hybrid is not None and self.strategy != "hybrid":
            raise ValueError("Only a hybrid search has a record of both strategies")
        if self.npm is not None and (self.npm.unavailable is not None) != (
            self.outcome == "unavailable"
        ):
            raise ValueError("Only an unavailable npm job says why it has no result")
        return self


def clean_text(text: str) -> str:
    return redact(visible(text))


def _sanitize(value: object) -> object:
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {clean_text(key): _sanitize(item) for key, item in value.items()}
    return value


@lru_cache(maxsize=1)
def tool_digest() -> str:
    root = Path(__file__).parent
    hashes = [
        f"{_sha256(path)}  {path.relative_to(root).as_posix()}\n"
        for path in sorted(root.rglob("*.py"))
    ]
    return hashlib.sha256("".join(hashes).encode()).hexdigest()


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_archive_name(name: str) -> None:
    if name in ("", ".", "..") or not _safe_name(name) or clean_text(name) != name:
        raise PackageError("A repaired source path is unsafe to publish")


def _archive_files(
    directory: Path, excluded: dict[str, int], depth: int = 0
) -> Iterator[Path]:
    if depth > 64:
        raise PackageError("Repaired source exceeds the ZIP directory depth limit")
    names: set[str] = set()
    for path in sorted(directory.iterdir()):
        validate_archive_name(path.name)
        normalized = unicodedata.normalize("NFC", path.name).casefold()
        if normalized in names:
            raise PackageError("Repaired source contains duplicate portable names")
        names.add(normalized)
        info = path.lstat()
        if is_link(info) or not (
            stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
        ):
            raise PackageError(
                "A repaired source entry is not a regular file or directory"
            )
        category = exclusion_category(path.name)
        if stat.S_ISDIR(info.st_mode) and path.name.casefold().startswith(
            ".reproproof-oracle-"
        ):
            category = "staged oracle directories"
        if category is not None:
            excluded[category] = excluded.get(category, 0) + 1
            continue
        if stat.S_ISDIR(info.st_mode):
            yield from _archive_files(path, excluded, depth + 1)
        else:
            yield path


def write_source_zip(
    source: Path,
    output: Path,
    *,
    limit: int = MAX_ARCHIVE_BYTES,
    checkpoint: Callable[[], None] | None = None,
    exclusions: dict[str, int] | None = None,
    own_keys: KeyRing | None = None,
) -> str:
    """Write identical ZIP bytes for identical included paths and file contents."""
    if source.name:
        validate_archive_name(source.name)
    if is_link(source.lstat()) or not source.is_dir():
        raise PackageError("Expected a regular repaired source directory")
    if output.resolve().is_relative_to(source.resolve()):
        raise PackageError("ZIP output must be outside the repaired source")
    with TemporaryDirectory(prefix=".zip-", dir=output.parent) as temporary:
        unfinished = Path(temporary) / ARCHIVE
        files: list[Path] = []
        for file in _archive_files(
            source, exclusions if exclusions is not None else {}
        ):
            if len(files) >= MAX_ARCHIVE_ENTRIES:
                raise PackageError("Repaired source exceeds the ZIP file count limit")
            files.append(file)
        files.sort(key=lambda path: path.relative_to(source).as_posix().encode("utf-8"))
        remaining = limit
        with ZipFile(unfinished, "w", compression=ZIP_STORED) as archive:
            for file in files:
                if checkpoint is not None:
                    checkpoint()
                info = file.lstat()
                size = info.st_size
                if size > remaining:
                    raise PackageError("Repaired source exceeds the ZIP size limit")
                path = file.relative_to(source).as_posix()
                if holds_key(path.encode(errors="replace"), own_keys):
                    raise PackageError(KEY_IN_NAME)
                if sensitive_path(path):
                    raise PackageError(
                        f"Credential-shaped source file: {clean_text(path)}"
                    )
                data = read_regular_file(file, size)
                if credential_content(data) or holds_key(data, own_keys):
                    raise PackageError(
                        f"Credential-shaped source file: {clean_text(path)}"
                    )
                entry = ZipInfo(path, (1980, 1, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(entry, data)
                remaining -= size
        if unfinished.stat().st_size > limit:
            raise PackageError("Repaired source exceeds the ZIP size limit")
        digest = _sha256(unfinished)
        unfinished.rename(output)
    return digest


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def publish_report(
    output: Path,
    report: JobReportDraft,
    *,
    repaired: Path | None = None,
    commit: Callable[[Path, Path, JobReport], None],
    checkpoint: Callable[[], None] | None = None,
    own_keys: KeyRing | None = None,
) -> JobReport:
    """Build output privately and publish the output directory in one rename."""
    with TemporaryDirectory(
        prefix=".reproproof-output-", dir=output.parent
    ) as temporary:
        staged = Path(temporary) / "result"
        staged.mkdir()
        if repaired is not None:
            result = report.result
            if result is None or report.outcome != "repaired":
                raise PackageError("Only a repaired project may be packaged")
            diff = result.execution.diff
            exclusions = dict(report.exclusions)
            loaded: dict[str, Any] = {} if own_keys is None else {"own_keys": own_keys}
            digest = write_source_zip(
                repaired,
                staged / ARCHIVE,
                checkpoint=checkpoint,
                exclusions=exclusions,
                **loaded,
            )
            report = report.model_copy(
                update={"archive_sha256": digest, "exclusions": exclusions}
            )
            if clean_text(diff) != diff:
                raise PackageError("The dependency diff contains unsafe text")
            _write(staged / "dependency.diff", diff)
            limited = report.repair_validation == "limited"
            npm = result.job.ecosystem == "node"
            instructions = (
                "Extract repaired-source.zip into a fresh directory.\n"
                f"Use the {'Node' if npm else 'Python'} runtime and platform in report.json.\n"
                "Install dependencies from the extracted project using the policy in report.json.\n"
            )
            target = result.job.target
            if limited:
                instructions += f"{LIMITED_NOTE}\n"
            checked = "Tested" if limited else "Verified"
            instructions += f"{checked} platform: {target.os}/{target.cpu} ({result.execution.execution}).\n"
            if exclusions:
                excluded = ", ".join(
                    f"{category} ({count})"
                    for category, count in sorted(exclusions.items())
                )
                instructions += f"Source paths were excluded: {excluded}.\n"
            command = "python -m pip install"
            if report.install_policy == "wheel-only":
                command += " --only-binary=:all:"
            command += (
                " -r requirements.txt"
                if (repaired / "requirements.txt").is_file()
                else " ."
            )
            if npm:
                locked = (repaired / "package-lock.json").is_file()
                command = f"npm {'ci' if locked else 'install --no-package-lock'}"
                command += " --ignore-scripts"
            instructions += f"From the extracted directory: {command}\n"
            instructions += (
                "Run npm test if the project declares a test.\n"
                if npm
                else "Run python -m pytest if the project declares pytest.\n"
            )
            instructions += (
                "Follow the project's own run instructions for its entry point.\n"
            )
            _write(staged / "RUN.txt", clean_text(instructions))
        report = JobReport.model_validate_json(
            json.dumps(hide_keys(_sanitize(report.model_dump(mode="json")), own_keys))
        )
        document = report.model_dump_json(indent=2) + "\n"
        _write(staged / "report.json", document)
        logs = "\n".join(
            f"{clean_text(attempt.label)} ({attempt.step}): {sanitized_log(clean_text(attempt.logs).encode())}"
            for attempt in report.attempts
        )
        _write(
            staged / "logs.txt",
            (f"{LIMITED_NOTE}\n" if report.repair_validation == "limited" else "")
            + (logs or sanitized_log(clean_text(report.reason).encode()))
            + "\n",
        )
        if repaired is not None:
            _write(
                staged / "report.html",
                '<!doctype html>\n<html lang="en"><meta charset="utf-8">'
                "<title>ReproProof report</title><h1>ReproProof report</h1>"
                f"{f'<p>{LIMITED_NOTE}</p>' if limited else ''}"
                f"<pre>{escape(document, quote=True)}</pre></html>\n",
            )
        _write(
            staged / "SHA256SUMS",
            "".join(
                f"{_sha256(path)}  {path.name}\n" for path in sorted(staged.iterdir())
            ),
        )
        if checkpoint is not None:
            checkpoint()
        commit(staged, output, report)
    return report
