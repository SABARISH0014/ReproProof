"""Check that the upper limits do not change what fails first.

Only the first install of each case runs, once with the limits and once without. There is
no search, no test and no oracle. The install and the reading of its log are the ones of
the product. The screen shows one word for each case, and the reasons stay private.
"""

import math
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from reproproof.acquisition import AcquiredProject, acquire_local
from reproproof.adapters.python import PythonAdapter
from reproproof.classifier import NO_DISTRIBUTIONS_RULE
from reproproof.contracts import JobState
from reproproof.environment import CommandExecutor
from reproproof.execution import project_container
from reproproof.interfaces import CommandPlan
from reproproof.repair import _InstallLog, _run_steps
from scripts.comparison.cases import ComparisonCase, FixedLoader
from scripts.comparison.private import Stop, save

# In the output folder.
FOLDER = "first-error"
SAME, DIFFERENT, NO_ANSWER = "same", "different", "no answer"
# The category of a failure that no rule of the product knows.
UNKNOWN = "unknown"
START_SECONDS = 30.0
REPEATS = 2
WAYS = ("with", "without")


@dataclass(frozen=True)
class First:
    """What one first install showed. None of it may stand on the screen."""

    # "installed", "failed" or "no answer"
    result: str
    # The kind of failure and the packages that it names. Only these are compared.
    kind: str = ""
    rule: str = ""
    packages: tuple[str, ...] = ()
    # Only noted for the user.
    precision: str = ""
    limited: bool = False
    reason: str = ""
    log: str = ""

    def seen(self) -> tuple[object, ...]:
        return self.result, self.kind, self.rule, self.packages


def install_once(
    case: ComparisonCase, limits: bytes | None, executor: CommandExecutor
) -> First:
    """Run the first install of a job, in a new container and a new copy."""
    timeout = case.install_seconds
    log = _InstallLog(limits=limits is not None)
    with _copy(case.folder / "project") as copy:
        plan = PythonAdapter().commands(copy.workspace, case.target)
        only_install = CommandPlan(
            install=plan.install, test=(), test_status="none_detected"
        )
        with project_container(
            executor,
            case.image,
            case.target,
            copy,
            timeout=START_SECONDS,
            lifetime=timeout + START_SECONDS,
            limits=limits,
        ) as container:
            attempt = _run_steps(
                "first install",
                only_install,
                container,
                timeout,
                lambda: math.inf,
                "wheel-only",
                copy.workspace,
                None,
                log.read,
            )
        if container.cleanup_note:
            raise Stop("A container could not be removed. Run the check first")
    attempt = log.correct(attempt)
    if attempt.state == JobState.SUCCESS:
        return First("installed")
    if attempt.state != JobState.FAILURE or log.evidence is None:
        # Docker, the network or the time. This says nothing about the limits.
        return First(
            NO_ANSWER, reason=str(attempt.interruption or "unknown"), log=attempt.logs
        )
    failure = log.evidence.failure
    return First(
        "failed",
        failure.category,
        log.evidence.rule_id,
        tuple(sorted({item.package for item in failure.requirements})),
        failure.precision,
        log.limited,
        log=attempt.logs,
    )


@contextmanager
def _copy(project: Path) -> Iterator[AcquiredProject]:
    with TemporaryDirectory(
        prefix="reproproof-first-", ignore_cleanup_errors=True
    ) as parent:
        yield acquire_local(project, workspace_parent=Path(parent))


def judge(case: ComparisonCase, found: dict[str, First]) -> tuple[str, str]:
    """Return the word for the screen and the private reason."""
    first, second = found["with"], found["without"]
    if NO_ANSWER in (first.result, second.result):
        return NO_ANSWER, "one install could not be judged"
    wanted = "installed" if case.kind == "control" else "failed"
    if (first.result, second.result) != (wanted, wanted):
        return DIFFERENT, f"both should be {wanted}"
    if first.kind == second.kind == UNKNOWN and not (
        first.rule == second.rule == NO_DISTRIBUTIONS_RULE
        and first.packages
        and second.packages
    ):
        # "No versions available" is a clear failure, although its kind is unknown. Any
        # other two that nobody could name are not the same failure.
        return NO_ANSWER, "the failures could not be classified"
    if first.seen() == second.seen():
        return SAME, "the kind of failure and the named packages are equal"
    return DIFFERENT, "the kind of failure or the named packages differ"


def first_errors(
    cases: Sequence[ComparisonCase],
    fixed: FixedLoader,
    executor: CommandExecutor,
    folder: Path,
    say: Callable[[str], None],
    tested_sha256: str,
) -> bool:
    """Compare all cases, and tell whether the comparison may start.

    `tested_sha256` stands for the tested files. The freeze compares it with its own.
    """
    limits = {case.id: fixed(case.id).limits for case in cases}
    found: dict[str, dict[str, First]] = {case.id: {} for case in cases}
    tries: dict[str, list[dict[str, object]]] = {case.id: [] for case in cases}
    for _ in range(1 + REPEATS):
        # A repeat comes after all the others, so that a short trouble can pass.
        for case in cases:
            for way in WAYS:
                known = found[case.id].get(way)
                if known is not None and known.result != NO_ANSWER:
                    continue
                result = install_once(
                    case, limits[case.id] if way == "with" else None, executor
                )
                found[case.id][way] = result
                tries[case.id].append({"way": way, **vars(result)})
                save(folder / "installs" / f"{case.id}.json", tries[case.id])
    answers = {case.id: judge(case, found[case.id]) for case in cases}
    passed = all(word == SAME for word, _ in answers.values())
    save(
        folder / "result.json",
        {
            "passed": passed,
            "tested_sha256": tested_sha256,
            "cases": {
                name: {"answer": word, "reason": reason}
                for name, (word, reason) in answers.items()
            },
        },
    )
    for name, (word, _) in answers.items():
        say(f"{name}: {word}")
    return passed
