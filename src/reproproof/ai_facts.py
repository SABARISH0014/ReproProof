"""The short list of facts about a failed install that an AI model may get.

No text of the install log is copied. Every value is one of our own fixed words, a yes or
no, or a package name or version whose format was checked. A value that does not fit is
left out, and only the name of its field is recorded.
"""

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import get_args

from reproproof.ai_provider import _clean
from reproproof.classifier import (
    MAX_PACKAGE,
    NO_DISTRIBUTIONS_RULE,
    RULES,
    FailureCategory,
)
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.environment import CPU, OS, _decode_probe
from reproproof.failure_targets import Precision, RepairTargets
from reproproof.search_candidates import MAX_PACKAGES, UnverifiedTarget, _pin
from reproproof.search_loop import LogEvidence
from reproproof.search_profile import target_facts

UNKNOWN = "unknown"
PACKAGE_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
PYTHON = re.compile(r"3\.\d{1,3}(?:\.\d{1,3}(?:(?:a|b|rc)\d{1,3})?)?", re.ASCII)
LIBC = re.compile(r"\d{1,5}(?:\.\d{1,5}){1,2}", re.ASCII)
CPYTHON_ABI = re.compile(r"cpython-3(\d{1,3})(t?d?)(?:-.*)?", re.ASCII)
KINDS = frozenset(get_args(FailureCategory))
RULE_IDS = frozenset(
    {
        NO_DISTRIBUTIONS_RULE,
        "evidence.insufficient",
        "evidence.ambiguous",
        *(rule.rule_id for rule in RULES["python"]),
    }
)
PRECISIONS = frozenset(get_args(Precision))
SYSTEMS = frozenset(OS.values())
CPUS = frozenset(CPU.values())
LIBCS = frozenset({"glibc", "musl"})


@dataclass(frozen=True)
class FailureFacts:
    """What is sent. It hides itself when printed, because it is part of a request."""

    values: Mapping[str, object]
    packages: tuple[str, ...]
    # The names of the fields that did not fit. Never their values.
    left_out: tuple[str, ...]

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<{len(self.packages)} packages>)"

    def text(self) -> str:
        return json.dumps(self.values, separators=(",", ":"))


def is_package_name(name: object) -> bool:
    return (
        type(name) is str
        and len(name) <= MAX_PACKAGE
        and PACKAGE_NAME.fullmatch(name) is not None
        # A name can also have the form of a credential.
        and _clean(name) == name
    )


def _abi_tag(abi: object, python: str) -> str | None:
    """Return a tag such as cp312, or None if it does not fit the Python version."""
    match = CPYTHON_ABI.fullmatch(abi) if type(abi) is str else None
    if match is None or python.split(".")[1] != match[1]:
        return None
    return f"cp3{match[1]}{match[2]}"


def _missing(value: object) -> bool:
    """Whether the probe did not find this value out."""
    return value is None or value in ("", UNKNOWN)


def failure_facts(
    log: LogEvidence,
    targets: RepairTargets,
    profile: EnvironmentProfile,
    target: TargetSpec,
    *,
    wheel_only: bool,
) -> FailureFacts:
    """Build the facts from the checked evidence and the probed profile of the target.

    What was not probed is "unknown". Nothing is ever read from this computer.
    """
    known = target_facts(profile, target)
    if not known.verified:
        raise UnverifiedTarget("A probed target profile is required")
    left_out: list[str] = []

    def add(
        place: dict[str, object], field: str, value: object, fits: Callable[[str], bool]
    ) -> None:
        if type(value) is str and fits(value):
            place[field] = value
        else:
            left_out.append(field)

    failure = log.failure
    facts: dict[str, object] = {}
    add(facts, "kind", failure.category, KINDS.__contains__)
    add(facts, "rule", log.rule_id, RULE_IDS.__contains__)
    add(facts, "how_sure", failure.precision, PRECISIONS.__contains__)

    packages: list[dict[str, object]] = []
    for row in targets.rows:
        pin = _pin(row)
        if (
            pin is None
            or not is_package_name(row.name)
            or len(packages) >= MAX_PACKAGES
        ):
            left_out.append("package")
            continue
        named = row.name in failure.packages
        packages.append(
            {"name": row.name, "pinned": pin, "named_by_failure": named},
        )
    # A name that is no line of the project came only from the log.
    rows = {row.name for row in targets.rows}
    left_out += ["package"] * sum(name not in rows for name in failure.packages)
    facts["packages"] = packages
    facts["log_was_cut"] = bool(log.capped)
    facts["install"] = "wheels_only" if wheel_only else "source_allowed"

    markers = known.markers
    python = markers.get("python_full_version", markers["python_version"])
    # `target_facts` has checked that there is exactly one such record, and read it.
    (probe,) = (item for item in profile.provenance if item.source == "docker")
    libc = _decode_probe(probe.reference.encode()).get("libc") or {}
    machine: dict[str, object] = {}
    add(machine, "system", profile.observed.os, SYSTEMS.__contains__)
    add(machine, "cpu", profile.observed.cpu, CPUS.__contains__)
    add(machine, "python", python, lambda text: PYTHON.fullmatch(text) is not None)
    abi = profile.observed.abi
    if _missing(abi):
        machine["abi"] = UNKNOWN
    else:
        add(machine, "abi", _abi_tag(abi, python), bool)
    name = libc.get("name")
    if type(name) is str:
        name = name.lower()
    if _missing(name):
        machine["libc"] = UNKNOWN
    else:
        add(machine, "libc", name, LIBCS.__contains__)
    version = libc.get("version")
    if _missing(version):
        machine["libc_version"] = UNKNOWN
    else:
        add(
            machine,
            "libc_version",
            version,
            lambda text: LIBC.fullmatch(text) is not None,
        )
    facts["target"] = machine
    return FailureFacts(
        facts, tuple(str(item["name"]) for item in packages), tuple(left_out)
    )
