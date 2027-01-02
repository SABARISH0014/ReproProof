"""Versions and ranges of npm, and what a version allows. Nothing here asks the network."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

# Numbers come before texts, as npm orders them.
Part = tuple[int, int, str]
_NUMBER = r"(?:0|[1-9][0-9]{0,14})"
_TAIL = r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
VERSION = re.compile(
    rf"(?P<major>{_NUMBER})\.(?P<minor>{_NUMBER})\.(?P<patch>{_NUMBER}){_TAIL}"
)
_ANY = rf"(?:{_NUMBER}|[xX*])"
PARTIAL = re.compile(
    rf"(?P<op>>=|<=|>|<|=|~>|~|\^)?[v=]*(?P<major>{_ANY})"
    rf"(?:\.(?P<minor>{_ANY})(?:\.(?P<patch>{_ANY}){_TAIL})?)?"
)
SPACED = re.compile(r"(>=|<=|>|<|=|~>|~|\^)\s+")
MAX_RANGE = 1024
# Below every real pre-release with the same three numbers.
LOWEST: tuple[Part, ...] = ((-1, 0, ""),)


@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int
    pre: tuple[Part, ...] = ()

    @property
    def numbers(self) -> tuple[int, int, int]:
        return self.major, self.minor, self.patch

    @property
    def key(self) -> tuple[tuple[int, int, int], bool, tuple[Part, ...]]:
        return self.numbers, not self.pre, self.pre


def _pre(text: str | None) -> tuple[Part, ...]:
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in (text or "").split(".")
        if part
    )


def read_version(text: str) -> Version | None:
    match = VERSION.fullmatch(text) if len(text) <= 256 else None
    if match is None:
        return None
    return Version(
        int(match["major"]),
        int(match["minor"]),
        int(match["patch"]),
        _pre(match["pre"]),
    )


Comparator = tuple[str, Version]


def _comparators(token: str) -> list[Comparator] | None:
    """Turn one part of a range into simple comparisons."""
    match = PARTIAL.fullmatch(token)
    if match is None:
        return None
    op = {"~>": "~", "=": ""}.get(match["op"] or "", match["op"] or "")
    given = [
        int(value) if value is not None and value.isdigit() else None
        for value in (match["major"], match["minor"], match["patch"])
    ]
    # After an open number, the next ones do not matter.
    size = next((i for i, value in enumerate(given) if value is None), 3)
    if any(value is not None for value in given[size:]):
        return None
    numbers = [value or 0 for value in given[:size]] + [0] * (3 - size)
    low = Version(
        numbers[0], numbers[1], numbers[2], _pre(match["pre"]) if size == 3 else ()
    )
    if size == 0:
        # Nothing is above or below every version.
        return [("<", Version(0, 0, 0, LOWEST))] if op in (">", "<") else []

    def below(position: int) -> Comparator:
        upper = [*numbers[:position], numbers[position] + 1, 0, 0][:3]
        return "<", Version(upper[0], upper[1], upper[2], LOWEST)

    if op == "^":
        # The first number that is not 0 stays. An open number may change.
        fixed = next((i for i in range(size) if numbers[i]), size - 1)
        return [(">=", low), below(fixed)]
    if op == "~":
        return [(">=", low), below(min(1, size - 1))]
    if size == 3:
        return [(op or "=", low)]
    if op == "":
        return [(">=", low), below(size - 1)]
    if op == ">":
        return [(">=", Version(*below(size - 1)[1].numbers))]
    if op == "<=":
        return [below(size - 1)]
    if op == "<":
        return [("<", Version(*low.numbers, LOWEST))]
    return [(">=", low)]


def _one_set(text: str) -> list[Comparator] | None:
    parts = re.split(r"\s+-\s+", text)
    found: list[Comparator] = []
    if len(parts) == 2:
        tokens = [(parts[0], ">="), (parts[1], "<=")]
        if any(re.match(r"[<>=~^]", token) for token, _ in tokens):
            return None
    else:
        tokens = [(token, "") for token in SPACED.sub(r"\1", text).split()]
    for token, default in tokens:
        comparators = _comparators(default + token)
        if comparators is None:
            return None
        found += comparators
    return found


def _holds(version: Version, comparator: Comparator) -> bool:
    op, other = comparator
    a, b = version.key, other.key
    return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "=": a == b}[op]


def satisfies(version: Version, text: str) -> bool | None:
    """Whether a version is in a range. None if the range cannot be read, as a tag."""
    if len(text) > MAX_RANGE:
        return None
    sets = [_one_set(part.strip()) for part in text.split("||")]
    if any(item is None for item in sets):
        return None
    for comparators in sets:
        assert comparators is not None
        if not all(_holds(version, item) for item in comparators):
            continue
        # A pre-release counts only if the range names one of the same version.
        if version.pre and not any(
            other.pre and other.pre != LOWEST and other.numbers == version.numbers
            for _, other in comparators
        ):
            continue
        return True
    return False


def allowed(values: Sequence[str], wanted: str) -> bool:
    """Read a list such as `os`, in which "!" forbids a value."""
    positive = [value for value in values if not value.startswith("!")]
    return f"!{wanted}" not in values and (
        not positive or wanted in positive or "any" in positive
    )


def distance(version: Version, base: Version) -> tuple[int, int, int, bool]:
    """Sort by how far a version is away. Of two equal ones, the newer comes first."""
    return (
        abs(version.major - base.major),
        abs(version.minor - base.minor),
        abs(version.patch - base.patch),
        version.key < base.key,
    )
