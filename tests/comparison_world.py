"""Made-up cases, containers and AI answers for the tests of the comparison.

The job service, the searches and the reports are the real ones. No test uses a harder
case, the network, Docker or a real key. Every package and version here is made up.
"""

import hashlib
import json
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_ai_agent import fix, turn
from test_ai_openrouter import ALL_KEYS
from test_comparison_model import Clock
from test_fixed_versions import digest, index_json
from test_repair import FakeDocker
from test_search_loop import pip_log

from reproproof import jobs
from reproproof.ai_http import Answer
from reproproof.ai_settings import GEMINI
from reproproof.environment import CommandResult
from reproproof.job_output import tool_digest
from reproproof.jobs import CASE_ROOT, JobService
from scripts import measure_harder_cases as measuring
from scripts.comparison import batch as batch_module
from scripts.comparison import cases as cases_module
from scripts.comparison import freeze
from scripts.comparison.batch import Batch
from scripts.comparison.cases import ComparisonCase, fixed_loader
from scripts.comparison.check import Computer, Line
from scripts.comparison.counter import RequestCounter
from scripts.comparison.rounds import ORDERS, Job, Order, Round, jobs_of
from scripts.comparison.verdict import Expected

PASSED = CommandResult(0)
VERSIONS = ("2.1", "2.2", "2.3", "2.4")
TEMPLATE = CASE_ROOT / "py-psutil-arm64-repair"
Hook = Callable[[str, int], CommandResult | None]


class Quiet(Computer):
    """A computer that never sleeps, until a test says so."""

    power, asleep = True, 0.0

    def on_power(self) -> bool:
        return self.power

    def stay_awake(self, wanted: bool) -> bool:
        return True

    def asleep_seconds(self) -> float:
        return self.asleep


class Containers(FakeDocker):
    """One job's containers. A hook can replace the answer of any step.

    It gets "start", "install" or "oracle" and the number of this step, from 1.
    """

    def __init__(self, package: str, passing: str | None, hook: Hook) -> None:
        super().__init__(
            baseline=PASSED
            if passing == "2.0"
            else CommandResult(1, stderr=pip_log(package)),
            candidate_results={
                item: PASSED
                if item == passing
                else CommandResult(1, stderr=pip_log(package, item))
                for item in VERSIONS
            },
        )
        self.hook, self.numbers = hook, {"start": 0, "install": 0, "oracle": 0}

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        kind = None
        if argv[1] == "run" and "--mount" in argv:
            kind = "start"
            # The limits are a second mount, which the simple containers do not know.
            at = argv.index("--mount", argv.index("--mount") + 1)
            argv = (*argv[:at], *argv[at + 4 :])
        elif argv[1] == "exec":
            kind = "oracle" if "/.reproproof-oracle-" in argv[-1] else "install"
        if kind is not None:
            self.numbers[kind] += 1
            found = self.hook(kind, self.numbers[kind])
            if found is not None:
                if kind == "start":
                    # Docker can still know the name, and the program removes it.
                    super().__call__(argv, timeout=timeout, output_limit=output_limit)
                return found
        if kind == "oracle":
            self.oracle_results.append(PASSED)
        return super().__call__(argv, timeout=timeout, output_limit=output_limit)


def nothing(kind: str, number: int) -> None:
    return None


class MadeUp:
    """A few cases with one package each, and everything that a batch needs."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kinds: Mapping[str, Any] | None = None,
    ) -> None:
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.root, self.fixed_folder = tmp_path / "cases", tmp_path / "fixed"
        self.kinds = kinds or {"made-up-one": "harder"}
        hashes: dict[str, Any] = {}
        self.cases = {
            name: self._case(name, kind, hashes) for name, kind in self.kinds.items()
        }
        (self.root / "freeze.json").write_text("{}")
        hash_file = tmp_path / "fixed-versions.json"
        hash_file.write_text(json.dumps({"cases": hashes}))
        for module in (jobs, cases_module, freeze):
            monkeypatch.setattr(module, "FIXED_HASHES", hash_file)
        monkeypatch.setattr(measuring, "CASES", self.root)
        monkeypatch.setattr(jobs, "noting_post", self._post)
        self.hashes = hashes
        self.clock, self.computer = Clock(), Quiet()
        self.counter = RequestCounter(self.home, GEMINI.model, now=self.clock)
        # Which version works, for each package. "2.0" is the pin, None is no version.
        self.passing: dict[str, str | None] = {
            name: "2.0" if kind == "control" else "2.1"
            for name, kind in self.kinds.items()
        }
        self.hook: Hook = nothing
        # Answers of the AI, before it goes back to suggesting the version that works.
        self.answers: Iterator[Any] = iter(())
        self.sent: list[str] = []
        self.said: list[str] = []
        self.started: list[str] = []
        self.checks: list[bool] = []
        self.short: Callable[[], bool] = lambda: True
        self.short_checks = 0
        self.changed: Callable[[], None] = lambda: None
        self.before_job: Callable[[int], None] = lambda number: None

    def _case(self, name: str, kind: Any, hashes: dict[str, Any]) -> ComparisonCase:
        folder = self.root / name
        shutil.copytree(TEMPLATE, folder)
        (folder / "project" / "requirements.txt").write_bytes(f"{name}==2.0\n".encode())
        spec = json.loads((folder / "case.json").read_bytes())
        spec["id"] = name
        (folder / "case.json").write_text(json.dumps(spec))
        limits, index = f"# {name}\nhelper<=1.0\n".encode(), index_json(name, VERSIONS)
        for path, data in (
            (self.fixed_folder / "limits" / f"{name}.txt", limits),
            (self.fixed_folder / "index" / f"{name}.json", index),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        hashes[name] = {
            "limits_sha256": digest(limits),
            "index_sha256": {name: digest(index)},
        }
        _, target, image, _, _ = cases_module.case_settings(
            folder / "case.json", self.root
        )
        return ComparisonCase(name, kind, folder, target, image)

    @property
    def fixed(self) -> cases_module.FixedLoader:
        return fixed_loader(self.fixed_folder)

    def _post(
        self, note: Any, target: Any, key: Any, body: bytes, timeout: float
    ) -> Answer:
        text = body.decode()
        package = next(name for name in self.kinds if name in text)
        self.sent.append(package)
        step = next(self.answers, None)
        if step is None:
            step = turn(fix(self.passing[package] or "2.4", package))
        if callable(step):
            step = step(note)
        if isinstance(step, BaseException):
            raise step
        assert isinstance(step, Answer)
        return step

    def service(self, **options: Any) -> JobService:
        """Make the real service, with containers that belong to the job's package."""
        world = self

        class Service(JobService):
            def submit(self, request: jobs.JobRequest) -> str:
                assert request.case is not None
                name = request.case.parent.name
                world.started.append(f"{name} {request.strategy}")
                world.before_job(len(world.started))
                self._executor = Containers(name, world.passing[name], world.hook)
                return super().submit(request)

        return Service(**options)

    def round(
        self, order: Order | None = None, folder: Path | None = None, **more: Any
    ) -> Round:
        if order is None:
            order = [(name, ORDERS[place % 6]) for place, name in enumerate(self.cases)]
        expected = Expected(
            tool_digest(), GEMINI.model.provider, GEMINI.model.name, self.hashes, 600
        )
        return Round(
            folder or self.home / "round", jobs_of(order), self.cases, expected, **more
        )

    def short_check(self) -> list[Line]:
        self.short_checks += 1
        return [Line("Docker answers", self.short())]

    def batch(self, found: Round, **options: Any) -> Batch:
        def check() -> bool:
            self.checks.append(True)
            return True

        return Batch(
            found,
            GEMINI,
            ALL_KEYS,
            self.counter,
            self.fixed_folder,
            self.computer,
            check,
            self.short_check,
            lambda: self.changed(),
            service=self.service,
            say=self.said.append,
            clock=self.clock,
            pause=self.clock.sleep,
            **options,
        )

    def one(self, strategy: str) -> tuple[Round, Job]:
        """Return a round with a single job."""
        name = next(iter(self.cases))
        found = self.round([(name, (strategy,))])
        return found, found.jobs[0]

    @property
    def screen(self) -> str:
        return "\n".join(self.said)


def tree(folder: Path) -> dict[str, str]:
    """Hash every file, to show that nothing old was changed."""
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in folder.rglob("*")
        if path.is_file()
    }


__all__ = ["Batch", "MadeUp", "batch_module", "tree"]
