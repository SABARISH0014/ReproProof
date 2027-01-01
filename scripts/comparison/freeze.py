"""Freeze everything that may not change before the first job, and compare it later.

The record in the repository holds only hashes, public names and versions. What could tell
something about the private results is in a second file beside the settings. The repository
gets one hash of that file, and 32 random bytes in it make the hash impossible to guess.
"""

import json
import os
import platform
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from reproproof.ai_agent import OFFERED, OUTPUT_TOKENS, SYSTEM
from reproproof.ai_provider import MAX_REQUESTS, MAX_TOKENS
from reproproof.ai_settings import ProviderSettings
from reproproof.contracts import TargetSpec
from reproproof.environment import CommandExecutor
from reproproof.job_output import tool_digest
from reproproof.jobs import FIXED_HASHES
from reproproof.repair import WALL_SECONDS
from scripts import measure_harder_cases as measuring
from scripts import name_repairable_cases as naming
from scripts.comparison import cases as cases_module
from scripts.comparison import first_error, model_test
from scripts.comparison.cases import (
    HARDER_STEP_SECONDS,
    ComparisonCase,
    FixedLoader,
)
from scripts.comparison.private import Settings, Stop, new_folder, parse, save
from scripts.comparison.rounds import (
    RUNS,
    Order,
    Round,
    digest,
    jobs_of,
    random_order,
)
from scripts.comparison.verdict import Expected

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = "docs/reports/comparison-protocol.md"
FREEZE = "docs/reports/comparison-freeze.json"
# Beside the settings, so that another output folder cannot hide an old round.
ROUNDS = "rounds"
PRIVATE = "private.json"
PUBLIC = "freeze.json"
PACKAGES = ("reproproof", "packaging", "pydantic", "pydantic-core", "typer")
# Everything that decides how a job runs and how it is counted.
CODE = ("src", "scripts")
OTHER_FILES = ("pyproject.toml",)
ALLOWED = "docs/"
DOCKER_SECONDS = 10.0


def git(arguments: Sequence[str]) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(ROOT), *arguments],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise Stop("Git did not answer") from None
    if done.returncode != 0:
        raise Stop("Git reported an error")
    return done.stdout.decode("utf-8", errors="replace")


Git = Callable[[Sequence[str]], str]


@dataclass(frozen=True)
class Surroundings:
    """What the freeze reads from. Tests replace each part."""

    executor: CommandExecutor
    git: Git = git
    root: Path = ROOT


# Hashes


def text_digest(path: Path) -> str:
    """Hash a file without its kind of line ending. Git can change that at any switch."""
    return digest(path.read_bytes().replace(b"\r\n", b"\n"))


def files_digest(root: Path, files: Iterable[Path]) -> str:
    lines = [
        f"{text_digest(path)}  {path.relative_to(root).as_posix()}\n"
        for path in sorted(files)
    ]
    return digest("".join(lines).encode())


def _files(folder: Path) -> list[Path]:
    """Return every file on the disk, so that an untracked one is noticed too."""
    return [
        path
        for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]


def prompt_digest() -> str:
    tools = [[tool.name, tool.description, tool.schema()] for tool in OFFERED]
    return digest(json.dumps([SYSTEM, tools, OUTPUT_TOKENS], sort_keys=True).encode())


def tested_digest(cases: Sequence[ComparisonCase], fixed: FixedLoader) -> str:
    """Hash what the first installs depend on, also their time limits and own code."""
    own = [Path(str(module.__file__)) for module in (first_error, cases_module)]
    found = [
        [
            case.id,
            case.image,
            case.install_seconds,
            files_digest(case.folder, _files(case.folder)),
            fixed(case.id).limits_sha256,
            dict(fixed(case.id).index_sha256),
        ]
        for case in cases
    ]
    return digest(
        json.dumps([tool_digest(), files_digest(own[0].parent, own), found]).encode()
    )


def _model(settings: ProviderSettings) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(json.dumps(asdict(settings), default=str))
    return value


def current(
    settings: ProviderSettings,
    cases: Sequence[ComparisonCase],
    fixed: FixedLoader,
    around: Surroundings,
) -> dict[str, Any]:
    """Return everything that must stay equal, as it is now."""
    root = around.root
    protocol = root / PROTOCOL
    if not protocol.is_file():
        raise Stop("The protocol is missing")
    docker = around.executor(
        ("docker", "version", "--format", "{{.Client.Version}} {{.Server.Version}}"),
        timeout=DOCKER_SECONDS,
        output_limit=4096,
    )
    if docker.exit_code != 0 or not docker.stdout.strip():
        raise Stop("Docker did not tell its version")
    return {
        "code": files_digest(
            root,
            [
                *(path for name in CODE for path in _files(root / name)),
                *(root / name for name in OTHER_FILES),
            ],
        ),
        "tool": tool_digest(),
        "prompt": prompt_digest(),
        "protocol": text_digest(protocol),
        "cases": {
            case.id: files_digest(case.folder, _files(case.folder)) for case in cases
        },
        "case_hashes": text_digest(measuring.CASES / "freeze.json"),
        "limits_and_index": {
            case.id: {
                "limits_sha256": fixed(case.id).limits_sha256,
                "index_sha256": dict(fixed(case.id).index_sha256),
            }
            for case in cases
        },
        "limits_and_index_hashes": text_digest(FIXED_HASHES),
        "model": _model(settings),
        "job": {
            "seconds": WALL_SECONDS,
            "harder_step_seconds": HARDER_STEP_SECONDS,
            "ai_requests": MAX_REQUESTS,
            "ai_tokens": MAX_TOKENS,
            "runs": RUNS,
        },
        "images": sorted({case.image for case in cases}),
        "docker": docker.stdout.decode("utf-8", errors="replace").strip(),
        "python": f"{platform.python_version()} {platform.machine()}",
        "packages": {name: version(name) for name in PACKAGES},
    }


def differences(old: Mapping[str, Any], new: Mapping[str, Any]) -> set[str]:
    return {name for name in {*old, *new} if old.get(name) != new.get(name)}


def clean_repository(around: Surroundings) -> None:
    if around.git(["status", "--porcelain", "--untracked-files=no"]).strip():
        raise Stop("A tracked file has changes that are not committed")
    if around.git(["ls-files", "--others", "--exclude-standard", "--", *CODE]).strip():
        raise Stop("The folder src or scripts has a file that Git does not know")


# The round that belongs to a freeze


@dataclass(frozen=True)
class FrozenCase(ComparisonCase):
    """A case as the freeze describes it, also after its files have changed."""

    saved_pins: Mapping[str, str]

    def pins(self) -> dict[str, str]:
        return dict(self.saved_pins)


@dataclass(frozen=True)
class Frozen:
    """One freeze, read from the folder of its round."""

    folder: Path
    record: dict[str, Any]
    private: dict[str, Any]

    @property
    def id(self) -> str:
        return self.folder.name

    @property
    def model(self) -> str:
        return str(self.record["frozen"]["model"]["model"]["name"])

    @property
    def order(self) -> Order:
        return [(item["case"], item["strategies"]) for item in self.record["order"]]

    @property
    def cases(self) -> dict[str, ComparisonCase]:
        return {
            name: FrozenCase(
                name,
                item["kind"],
                self.folder,
                TargetSpec.model_validate(item["target"]),
                item["image"],
                item["pins"],
            )
            for name, item in self.record["cases"].items()
        }

    @property
    def open_cases(self) -> set[str]:
        """The control, and every case with a repair in the public case files."""
        return set(self.record["cases"]) - set(self.record["cases_without_repair"])

    def round(self, cases: Mapping[str, ComparisonCase] | None = None) -> Round:
        """Only a round that runs jobs needs the real cases with their files."""
        frozen = self.record["frozen"]
        return Round(
            self.folder,
            jobs_of(self.order),
            self.cases if cases is None else cases,
            Expected(
                frozen["tool"],
                frozen["model"]["model"]["provider"],
                self.model,
                frozen["limits_and_index"],
                frozen["job"]["seconds"],
            ),
            [self.folder.parent / name for name in self.record["rule_jobs_from"]],
        )

    def started(self) -> bool:
        """Whether any job of this freeze has started."""
        return any((self.folder / "jobs").glob("*/run-*"))


def read_frozen(folder: Path) -> Frozen:
    try:
        public = (folder / PUBLIC).read_bytes()
        private = (folder / PRIVATE).read_bytes()
        record = parse(public)
        if (
            digest(public)[:16] != folder.name
            or digest(private) != record["private_sha256"]
        ):
            raise ValueError("Changed")
        return Frozen(folder, record, parse(private))
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop("The saved freeze cannot be read or was changed") from None


def all_frozen(home: Path) -> list[Frozen]:
    """Return every freeze, oldest first."""
    found = [read_frozen(path.parent) for path in (home / ROUNDS).glob(f"*/{PUBLIC}")]
    return sorted(found, key=lambda item: str(item.record["frozen_utc"]))


def committed(home: Path, around: Surroundings) -> Frozen:
    """Return the freeze that is in the repository, or stop without one."""
    path = around.root / FREEZE
    if not path.is_file():
        raise Stop("Nothing is frozen, so no job may start")
    if not around.git(["ls-files", "--", FREEZE]).strip():
        raise Stop("The freeze is not committed yet")
    folder = home / ROUNDS / text_digest(path)[:16]
    if not folder.is_dir():
        raise Stop("The freeze in the repository was not made on this computer")
    return read_frozen(folder)


def settings_of(name: str) -> ProviderSettings:
    for settings in model_test.MODELS:
        if settings.model.name == name:
            return settings
    raise Stop("The frozen model is not known")


def verify(
    frozen: Frozen,
    cases: Sequence[ComparisonCase],
    fixed: FixedLoader,
    around: Surroundings,
) -> None:
    """Stop if anything has changed since the freeze."""
    clean_repository(around)
    changed = around.git(["diff", "--name-only", str(frozen.record["commit"]), "HEAD"])
    for name in changed.splitlines():
        # The freeze itself is committed after it was made, and texts change no job.
        if not name.startswith(ALLOWED) or name == PROTOCOL:
            raise Stop("A committed file has changed since the freeze")
    if text_digest(around.root / FREEZE)[:16] != frozen.id:
        raise Stop("The freeze in the repository has changed")
    now = current(settings_of(frozen.model), cases, fixed, around)
    if found := differences(frozen.record["frozen"], now):
        raise Stop(
            f"This has changed since the freeze: {', '.join(sorted(found))}. "
            "Nothing was started"
        )


# What must be finished before the freeze


def private_evidence(settings: Settings, output: Path) -> dict[str, Any]:
    """Check the repeated measuring and the list of cases. No message names a case."""
    try:
        compared = parse((output / naming.COMPARED).read_bytes())
        data = (output / naming.LIST).read_bytes()
        names = parse(data)["cases"]
        result, hashes = compared["result"], compared["summaries_sha256"]
        listed, slow = compared.get("list_sha256"), compared.get("slow_cases")
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop(
            "The repeated measuring was not compared, or the list of cases is missing. "
            "Run: python scripts/name_repairable_cases.py"
        ) from None
    if result != "same":
        raise Stop("The repeated measuring is not the same. Decide first")
    now = {
        name: _file_digest(settings.folder(name) / "summary.json")
        for name in naming.FOLDERS
    }
    if hashes != now or listed != digest(data):
        raise Stop(
            "The comparison of the measurings belongs to other files. "
            "Run: python scripts/name_repairable_cases.py"
        )
    harder = {case.id for case in measuring.load_frozen(measuring.CASES)[0]}
    if (
        not isinstance(names, list)
        or len(set(names)) != len(names)
        or not set(names) <= harder
        or not isinstance(slow, list)
        or not set(slow) <= harder
    ):
        raise Stop("The list of cases has another form")
    return {
        "repairable_only_later": sorted(names),
        "slow_cases": sorted(slow),
        "summaries_sha256": now,
    }


def _file_digest(path: Path) -> str:
    try:
        return digest(path.read_bytes())
    except OSError:
        raise Stop("A summary of the measuring cannot be read") from None


def first_error_passed(output: Path, tested: str) -> None:
    """The newest `first-error` counts, also if it was stopped or found a difference."""
    folders = sorted((output / first_error.FOLDER).glob("*"))
    try:
        value = parse((folders[-1] / "result.json").read_bytes())
        passed, seen = value["passed"], value.get("tested_sha256")
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        raise Stop("The last first-error has no result. Run it again") from None
    if passed is not True:
        raise Stop("The last first-error did not pass. Decide first")
    if seen != tested:
        raise Stop("The last first-error tested other files. Run it again")


# The freeze itself


def make(
    home: Path,
    cases: Sequence[ComparisonCase],
    now: dict[str, Any],
    evidence: dict[str, Any],
    around: Surroundings,
    ask: Callable[[str], str],
) -> Frozen:
    """Write the private file, the record of the round and the file in the repository."""
    older = [item for item in all_frozen(home) if item.started()]
    last = older[-1] if older else None
    seed, rule_jobs_from, reason = int.from_bytes(os.urandom(4)), [], None
    changed: set[str] = set()
    order = random_order(cases, seed)
    if last is not None:
        changed = differences(last.record["frozen"], now)
        if not changed:
            raise Stop("Nothing has changed since the last freeze, so it stays")
        only_model = changed == {"model"}
        reason = ask(
            "Jobs have already run. "
            + (
                "Only the model has changed, so all ai and hybrid jobs start again. "
                if only_model
                else "All jobs start again. "
            )
            + "The old results are kept and reported. Why? "
        ).strip()
        if not reason:
            raise Stop("Nothing was frozen. A written reason is missing")
        if only_model:
            # The rule jobs ask no model, so they stay, in the same order.
            rule_jobs_from = [*last.record["rule_jobs_from"], last.id]
            seed, order = last.record["seed"], last.order
    private = json.dumps(
        {**evidence, "random": os.urandom(32).hex(), "reason": reason}, indent=2
    ).encode()
    record = {
        "record_version": 1,
        "frozen_utc": datetime.now(UTC).isoformat(),
        "commit": around.git(["rev-parse", "HEAD"]).strip(),
        "frozen": now,
        "seed": seed,
        "order": [
            {"case": case, "strategies": list(strategies)} for case, strategies in order
        ],
        "earlier_rounds": [item.id for item in older],
        "rule_jobs_from": rule_jobs_from,
        "changed": sorted(changed),
        # So that later reports do not depend on the files of that time.
        "cases": {
            case.id: {
                "kind": case.kind,
                "image": case.image,
                "target": case.target.model_dump(mode="json"),
                "pins": case.pins(),
            }
            for case in cases
        },
        "cases_without_repair": sorted(measuring.load_frozen(measuring.CASES)[1]),
        "private_sha256": digest(private),
    }
    public = (json.dumps(record, indent=2) + "\n").encode()
    folder = home / ROUNDS / digest(public)[:16]
    folder.mkdir(parents=True)
    # The private file first. Without the public one, the folder is no round.
    (folder / PRIVATE).write_bytes(private)
    (folder / PUBLIC).write_bytes(public)
    # It holds only hashes, public names and versions.
    (around.root / FREEZE).write_bytes(public)
    return read_frozen(folder)


# The trial before the freeze

TRIAL = "trial"
TRIAL_ORDER = (
    # The control first, because it sends no request.
    ("py-orjson-ppc64le-compatible", ("rule", "ai", "hybrid")),
    ("py-psutil-arm64-repair", ("ai", "hybrid", "rule")),
    ("py-ormsgpack-arm64-repair", ("hybrid", "rule", "ai")),
)


def trial_round(
    home: Path,
    settings: ProviderSettings,
    cases: Mapping[str, ComparisonCase],
    fixed: FixedLoader,
    *,
    start: bool,
) -> Round:
    """Return the newest trial. A new one starts if it is finished or the code changed."""
    chosen = {name: cases[name] for name, _ in TRIAL_ORDER}
    jobs = jobs_of(TRIAL_ORDER)
    expected = Expected(
        tool_digest(),
        settings.model.provider,
        settings.model.name,
        {
            name: {
                "limits_sha256": fixed(name).limits_sha256,
                "index_sha256": dict(fixed(name).index_sha256),
            }
            for name in chosen
        },
        WALL_SECONDS,
    )
    about = {
        "tool": expected.tool_sha256,
        "code": files_digest(
            ROOT, [path for name in CODE for path in _files(ROOT / name)]
        ),
        "model": settings.model.name,
    }
    folders = sorted((home / TRIAL).glob("*/trial.json"))
    if folders:
        folder = folders[-1].parent
        found = Round(folder, jobs, chosen, expected, allowed=1)
        same = parse(folders[-1].read_bytes()) == about
        if not start:
            if not same:
                raise Stop("The code or the model has changed since the last trial")
            return found
        if same and not all(state.final for state in found.states()):
            return found
    elif not start:
        raise Stop("There is no trial yet")
    folder = new_folder(home, TRIAL)
    save(folder / "trial.json", about)
    return Round(folder, jobs, chosen, expected, allowed=1)
