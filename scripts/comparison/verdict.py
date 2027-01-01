"""Decide what one saved run of a job counts as. It reads only saved evidence.

No verdict is ever saved, so a crash cannot leave a wrong one. The rules never look at the
strategy, and a repair never changes whether a run is repeated.
"""

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from reproproof.ai_failover import HELD_BACK, Mode, Status, wrong_answer
from reproproof.ai_provider import ErrorKind, Limit
from reproproof.contracts import JobState
from reproproof.job_output import JobReport
from reproproof.repair import NOT_SHOWN, TIME_EXPIRED, Attempt

# The words with which the product ends a job because of an own key.
OWN_KEY_FOUND = "one of your own API keys"
# The job ran out of its own time before it could start or publish something.
OWN_TIME = ("wall-clock budget", "budget exhausted", "deadline expired")
# These end the whole comparison, and the job never counts as repaired.
FINAL_KINDS = frozenset(
    {ErrorKind.PAYMENT_REQUIRED, ErrorKind.MODEL_MISMATCH, ErrorKind.OWN_KEY}
)
# These end it too. The job runs again after the user's decision.
STOP_KINDS = frozenset(
    {
        ErrorKind.AUTHENTICATION,
        ErrorKind.UNKNOWN,
        ErrorKind.MODEL_UNAVAILABLE,
        ErrorKind.INVALID_REQUEST,
    }
)
# After its one retry, or if the provider asks for a longer wait than the job allows.
PROVIDER_OUTAGES = frozenset(
    {ErrorKind.RATE_LIMITED, ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE}
)
# The words of the product for an oracle that could not run. A killed one is "interrupted".
BROKEN_ORACLE = "oracle infrastructure"
OWN_LIMITS = frozenset({"time", *(limit.value for limit in Limit)})


class Verdict(StrEnum):
    # A real result, whatever it is.
    COUNTED = "counted"
    OUTAGE = "outage"
    # Stopped by hand.
    CANCELLED = "cancelled"
    # The free limit of the day was empty. This uses up no repeat.
    PAUSED = "daily limit empty"
    # The user must decide. The job may run again.
    STOP = "stop"
    # The user must decide. The job never counts as repaired.
    FINAL = "final stop"


# The user writes down a reason or a decision before anything goes on.
NEEDS_REASON = frozenset({Verdict.CANCELLED, Verdict.STOP, Verdict.FINAL})
# Each of these uses up one of the runs of a job.
REPEATED = frozenset({Verdict.OUTAGE, Verdict.CANCELLED, Verdict.STOP})


@dataclass(frozen=True)
class End:
    """What was saved after a job. Without it, the run has no saved end."""

    # The kind of an error that left no report, or None.
    error: str | None = None
    slept: bool = False
    ctrl_c: bool = False
    # The check directly after the job: passed, failed or not needed.
    after: bool | None = None
    # The serious problems that the program still knew after the job.
    serious: tuple[str, ...] = ()


@dataclass(frozen=True)
class Expected:
    """What every report must agree with. It is the same for all three strategies."""

    tool_sha256: str
    provider: str
    model: str
    # The hashes of the limits and the index data for each case.
    fixed: Mapping[str, Mapping[str, Any]]
    job_seconds: int


@dataclass
class Reading:
    verdict: Verdict = Verdict.COUNTED
    # Why it is an outage or a stop. Only our own fixed words.
    causes: tuple[str, ...] = ()
    needs_check: bool = False
    # What happened in it and could matter, also if the run counts.
    notes: Counter[str] = field(default_factory=Counter)
    # Verified by the oracle in two clean runs, by the search itself.
    repaired: bool = False
    # A repair of the older method. It is no repair of the search.
    single_pass: bool = False
    # The model answered, but wrongly, so its work ended.
    wrong_answer: bool = False
    missing_index: bool = False


def read_run(
    report: JobReport | None,
    end: End | None,
    *,
    case: str,
    strategy: str,
    image: str,
    expected: Expected,
    noted: Collection[str] = (),
) -> Reading:
    """`noted` holds the serious problems that were saved beside the report.

    The places can disagree. Then the most serious problem counts.
    """
    found = Reading()
    if report is not None:
        _look_at(report, found)
    final, stop = _serious(report, noted)
    if final:
        return _with(found, Verdict.FINAL, *final)
    if report is not None and (
        refused := _refused(report, case, strategy, image, expected)
    ):
        return _with(found, Verdict.STOP, *refused, *stop)
    if stop:
        return _with(found, Verdict.STOP, *stop)
    if end is None:
        # The program or the computer stopped. Nobody knows what else happened.
        return _with(found, Verdict.OUTAGE, "no saved end")
    if end.error == "own_key":
        return _with(found, Verdict.FINAL, "own_key")
    if end.error == "KeyboardInterrupt" or (
        report is not None and report.outcome == "cancelled"
    ):
        return _with(found, Verdict.CANCELLED, "stopped by hand")
    if report is None:
        return _with(found, Verdict.STOP, "unknown error of the program")
    if end.error is not None:
        # The report was complete by then, for example with a locked temporary file.
        found.notes["error of the program after the report"] += 1
    outages, explained = _attempts(report, found)
    answer = _ending(report, found)
    if answer is not None and answer[0] is Verdict.PAUSED:
        return _with(found, *answer)
    if answer is not None and answer[0] is Verdict.STOP:
        return _with(found, *answer)
    if answer is not None:
        outages.append(answer[1])
    if end.slept:
        outages.append("the computer slept")
    if found.needs_check and end.after is not True:
        if end.ctrl_c:
            return _with(found, Verdict.CANCELLED, "stopped by hand")
        outages.append(
            "the check after the job failed"
            if end.after is False
            else "no check after the job"
        )
    if outages:
        return _with(found, Verdict.OUTAGE, *dict.fromkeys(outages))
    if report.outcome == "unavailable" and not (
        explained
        or found.wrong_answer
        or found.missing_index
        or report.ai is not None
        and report.ai.ending is not None
        or any(text in report.reason.lower() for text in OWN_TIME)
    ):
        return _with(found, Verdict.STOP, "unavailable without a known reason")
    return found


def _with(found: Reading, verdict: Verdict, *causes: str) -> Reading:
    found.verdict, found.causes = verdict, causes
    return found


def _look_at(report: JobReport, found: Reading) -> None:
    good = report.outcome == "repaired" and report.repair_validation == "full"
    found.repaired = good and report.repair_method == "search"
    found.single_pass = (
        report.outcome == "repaired" and report.repair_method != "search"
    )
    found.missing_index = report.fixed_versions is not None and bool(
        report.fixed_versions.missing_index_data
    )
    if found.missing_index:
        found.notes["saved index data was missing"] += 1


def _record(report: JobReport) -> dict[str, Any]:
    return {} if report.ai is None else dict(report.ai.details["ai"])


def _serious(
    report: JobReport | None, noted: Collection[str]
) -> tuple[list[str], list[str]]:
    """Return the final kinds and the other serious ones, from every request."""
    kinds: list[str | None] = [*noted]
    if report is not None:
        kinds += problems(report)
    seen = {kind for kind in kinds if kind is not None}
    stop: list[str] = sorted(kind.value for kind in STOP_KINDS if kind.value in seen)
    if report is not None and report.outcome == "internal_error":
        stop.append("internal error")
    return sorted(kind.value for kind in FINAL_KINDS if kind.value in seen), stop


def serious_kinds(kinds: Collection[str | None]) -> tuple[str, ...]:
    """Return only the kinds that stop the whole comparison."""
    return tuple(
        sorted(kind.value for kind in FINAL_KINDS | STOP_KINDS if kind.value in kinds)
    )


def problems_of(record: Mapping[str, Any]) -> list[str | None]:
    """Return the ending of every request in the record of an AI job."""
    kinds: list[str | None] = [step["problem"] for step in record.get("steps", ())]
    kinds += [call["outcome"] for call in record.get("usage", {}).get("calls", ())]
    return [*kinds, record.get("reason")]


def problems(report: JobReport) -> list[str | None]:
    kinds = problems_of(_record(report))
    if report.ai is not None and report.ai.ending_reason is not None:
        kinds.append(report.ai.ending_reason.rpartition(": ")[2])
    if OWN_KEY_FOUND in report.reason or any(map(_held_own_key, report.attempts)):
        kinds.append(ErrorKind.OWN_KEY.value)
    return kinds


def _held_own_key(attempt: Attempt) -> bool:
    """Whether the product stopped at this install, because it printed an own key.

    A failed install of a package always has a classification, whatever it prints.
    """
    return (
        attempt.step == "install"
        and attempt.state is JobState.UNAVAILABLE
        and attempt.classification is None
        and attempt.logs == NOT_SHOWN
    )


def _refused(
    report: JobReport, case: str, strategy: str, image: str, expected: Expected
) -> list[str]:
    """Return why this report cannot belong to this job of the comparison."""
    fixed, wrong = report.fixed_versions, []
    hashes = expected.fixed.get(case)
    if (
        fixed is None
        or hashes is None
        or fixed.limits_sha256 != hashes["limits_sha256"]
        or fixed.index_sha256 != hashes["index_sha256"]
    ):
        wrong.append("other limits or index data")
    if report.tool_sha256 != expected.tool_sha256:
        wrong.append("other code")
    if report.strategy != strategy:
        wrong.append("another strategy")
    if report.image != image or report.install_policy != "wheel-only":
        wrong.append("another image or policy")
    if (
        report.result is not None
        and report.result.job.budget.timeout_seconds != expected.job_seconds
    ):
        wrong.append("another time limit")
    if report.ai is not None:
        record = _record(report)
        if (
            record["mode"] != Mode.FIXED.value
            or record["comparison"] == "excluded"
            or record["allowed_providers"] != [expected.provider]
            or report.ai.switched
            or any(
                (call["provider"], call["requested_model"])
                != (expected.provider, expected.model)
                or call["answered_model"] not in (None, expected.model)
                for call in record["usage"]["calls"]
            )
        ):
            wrong.append("another mode, provider or model")
    return [f"report refused: {item}" for item in wrong]


def _ending(report: JobReport, found: Reading) -> tuple[Verdict, str] | None:
    """Read why the AI gave no further answer. None means that it does not matter."""
    if report.ai is None or report.ai.ending is None:
        return None
    reason = report.ai.ending_reason or ""
    kind = reason.rpartition(": ")[2]
    if wrong_answer(reason):
        found.wrong_answer = True
        found.notes[f"wrong answer of the model: {kind}"] += 1
        return None
    if kind == ErrorKind.QUOTA_EXHAUSTED:
        return Verdict.PAUSED, kind
    if report.ai.ending == Status.BUDGET or kind in OWN_LIMITS or reason == HELD_BACK:
        found.notes["the AI reached a limit of the job"] += 1
        return None
    if kind in PROVIDER_OUTAGES:
        return Verdict.OUTAGE, f"provider: {kind}"
    return Verdict.STOP, "the AI ended without a known reason"


def _attempts(report: JobReport, found: Reading) -> tuple[list[str], bool]:
    """Return the outages in single tries, and whether they explain a missing result."""
    outages: list[str] = []
    explained = False
    if not report.attempts and report.outcome == "unavailable":
        # The target is probed before the first install.
        if not any(text in report.reason.lower() for text in OWN_TIME):
            outages.append("Docker did not start")
        explained = True
    for attempt in report.attempts:
        if attempt.state != JobState.UNAVAILABLE:
            continue
        explained = True
        if attempt.interruption == TIME_EXPIRED:
            found.notes["own time over"] += 1
        elif (cause := _lost(attempt)) is not None:
            outages.append(cause)
        else:
            found.needs_check = True
            found.notes[_stopped(attempt)] += 1
    return outages, explained


def _lost(attempt: Attempt) -> str | None:
    """Return the outage that this try recorded by itself, if there is one."""
    rule = attempt.classification.rule_id if attempt.classification else None
    if attempt.interruption == BROKEN_ORACLE:
        return "the oracle could not run"
    if attempt.startup_failed or "execution.environment" in (
        rule,
        attempt.interruption,
    ):
        return "Docker or the package index was lost"
    if attempt.interruption == "execution.timeout":
        # The step itself ended in time, so it was pip that waited for the network.
        return "pip waited too long for the network"
    return None


def _stopped(attempt: Attempt) -> str:
    """Name how a step was stopped. Only the check after the job says what it means."""
    rule = attempt.classification.rule_id if attempt.classification else ""
    if "timeout" in (attempt.interruption, rule):
        how = "over its time limit"
    elif rule == "execution.oom":
        how = "out of memory"
    else:
        how = "over its time limit" if rule == "execution.timeout" else "crashed"
    return f"{'oracle' if attempt.step == 'oracle' else 'step'} {how}"
