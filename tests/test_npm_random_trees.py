"""Many random made-up installs, with and without a lockfile, for the real check.

The test builds each tree with its own small copy of npm's rules, so it knows which
packages are missing and why. The ranges are a table written by hand. The check gets
only what it gets in a container: the folders, the lockfile and npm's log. The log is
always clean here, because a loss without a trace is the hardest case. The lockfile can
differ from the installed packages, as it does if the registry and a tarball differ.
"""

import json
import random
import shutil
import subprocess
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from test_npm_run import needs_tools, real_semver

from reproproof.node_runtime import INSTALL_CHECK

START = 74
TREES = 4000
NAMES = ("a", "b", "c", "d", "e", "@s/f", "@s/g")
VERSIONS = ("1.0.0", "1.1.0", "2.0.0")
RANGES = {
    "1.0.0": ("1.0.0",),
    "~1.0.0": ("1.0.0",),
    "^1.0.0": ("1.0.0", "1.1.0"),
    "1.x": ("1.0.0", "1.1.0"),
    ">=1.1": ("1.1.0", "2.0.0"),
    "^2.0.0": ("2.0.0",),
    "^1.0.0 || ^2.0.0": VERSIONS,
    "*": VERSIONS,
    "": VERSIONS,
}
KINDS = ("network", "unclear", "missing", "lost")
Edge = tuple[str, str, bool]


class Skip(Exception):
    """npm would stop with an error here, or the tree is too large."""


def places(start: str, name: str) -> list[str]:
    parts = start.split("/node_modules/") if start else []
    found = [
        "/node_modules/".join([*parts[:n], name]) for n in range(len(parts), 0, -1)
    ]
    return [*found, f"node_modules/{name}"]


def edges(entry: dict[str, Any]) -> list[Edge]:
    optional = entry.get("optionalDependencies", {})
    needed = entry.get("dependencies", {})
    return [(name, needed[name], False) for name in needed if name not in optional] + [
        (name, optional[name], True) for name in optional
    ]


@dataclass
class Tree:
    """What npm plans. A place such as node_modules/a holds a name and a version."""

    packages: dict[str, dict[str, Any]]
    project: dict[str, Any]
    plan: dict[str, str] = field(default_factory=dict)

    def entry(self, place: str) -> dict[str, Any]:
        return self.packages[self.plan[place]] if place else self.project

    def target(self, start: str, name: str, there: set[str]) -> str | None:
        return next((x for x in places(start, name) if x in there), None)

    def right(self, start: str, edge: Edge, there: set[str]) -> bool:
        """Whether Node finds a fitting version from this place."""
        place = self.target(start, edge[0], there)
        return place is not None and self.entry(place)["version"] in RANGES[edge[1]]

    def links(self) -> list[tuple[str, str, bool]]:
        there = set(self.plan)
        found = []
        for start in ("", *self.plan):
            for name, _, optional in edges(self.entry(start)):
                place = self.target(start, name, there)
                assert place is not None
                found.append((start, place, optional))
        return found

    def build(self) -> None:
        waiting = [""]
        while waiting:
            start = waiting.pop(0)
            for edge in edges(self.entry(start)):
                if not self.right(start, edge, set(self.plan)):
                    waiting.append(self.put(start, edge))
            if len(self.plan) > 40:
                raise Skip
        # A nearer copy can take the place of a package. npm does not install a package
        # that nobody asks for any more (tried with npm 11.21.3, also with a lockfile).
        asked, links = {""}, self.links()
        while more := {b for a, b, _ in links if a in asked} - asked:
            asked |= more
        self.plan = {place: x for place, x in self.plan.items() if place in asked}

    def put(self, start: str, edge: Edge) -> str:
        """Place a package as far up as possible, without breaking another request."""
        package = f"{edge[0]}@{RANGES[edge[1]][-1]}"
        before = set(self.plan)
        good = [
            (place, other)
            for place in ("", *self.plan)
            for other in edges(self.entry(place))
            if self.right(place, other, before)
        ]
        for place in reversed(places(start, edge[0])):
            if place in self.plan:
                continue
            self.plan[place] = package
            there = set(self.plan)
            if self.right(start, edge, there) and all(
                self.right(x, other, there) for x, other in good
            ):
                return place
            del self.plan[place]
        raise Skip

    def optional_places(self) -> set[str]:
        needed, links = {""}, self.links()
        while more := {b for a, b, opt in links if a in needed and not opt} - needed:
            needed |= more
        return set(self.plan) - needed

    def removed_with(self, place: str, gone: set[str]) -> set[str]:
        """What npm leaves out together with one optional package."""
        links = self.links()
        core = {place}
        while more := {a for a, b, opt in links if b in core and not opt} - core:
            core |= more
        group = set(core)
        while more := {b for a, b, _ in links if a in group} - group:
            group |= more
        while extra := {
            b for a, b, _ in links if b in group - core and a not in group | gone
        }:
            group -= extra
        return group

    def left_out(self) -> set[str]:
        optional = self.optional_places()
        gone: set[str] = set()
        for place in self.plan:
            entry = self.entry(place)
            if place not in optional:
                if "os" in entry:
                    raise Skip
            elif "os" in entry or "engines" in entry:
                gone |= self.removed_with(place, gone)
        return gone

    def gaps(self, gone: set[str]) -> set[str]:
        """The missing packages that an installed package asks for."""
        there = set(self.plan) - gone
        return {
            place
            for start in ("", *there)
            for edge in edges(self.entry(start))
            if not self.right(start, edge, there)
            and (place := self.target(start, edge[0], set(self.plan)))
        }


def universe(rng: random.Random) -> dict[str, dict[str, Any]]:
    packages = {}
    for name in NAMES:
        for version in VERSIONS:
            entry: dict[str, Any] = {"name": name, "version": version}
            for kind in ("dependencies", "optionalDependencies"):
                entry[kind] = {
                    other: rng.choice(list(RANGES))
                    for other in rng.sample(NAMES, rng.choice((0, 0, 1, 1, 2)))
                }
            if rng.random() < 0.25:
                entry["os"] = ["no-such-system"]
            elif rng.random() < 0.1:
                entry["engines"] = {"node": "<1"}
            packages[f"{name}@{version}"] = entry
    return packages


Broken = set[tuple[str, Edge]]


def broken(tree: Tree, plan: dict[str, str]) -> Broken:
    """Every request that Node cannot fulfil with these installed packages."""
    now = Tree(tree.packages, tree.project, plan)
    return {
        (start, edge)
        for start in ("", *plan)
        for edge in edges(now.entry(start))
        if not now.right(start, edge, set(plan))
    }


def case(
    tree: Tree,
    plan: dict[str, str],
    locked: bool,
    not_in_lockfile: Collection[str] = (),
    unknown: Collection[tuple[str, str]] = (),
) -> dict[str, Any]:
    """The files of one install. `plan` holds the packages that are really there.

    `unknown` are requests, by place and name, that only the installed package knows.
    """
    files: dict[str, object] = {"package.json": tree.project}
    for place, package in plan.items():
        files[f"{place}/package.json"] = tree.packages[package]
    if locked:
        optional = tree.optional_places()
        packages = {"": tree.project} | {
            place: tree.entry(place) | ({"optional": True} if place in optional else {})
            for place in tree.plan
            if place not in not_in_lockfile
        }
        for place, name in unknown:
            packages[place] = packages[place] | {
                kind: {x: y for x, y in packages[place][kind].items() if x != name}
                for kind in ("dependencies", "optionalDependencies")
            }
        files["package-lock.json"] = {"lockfileVersion": 3, "packages": packages}
    return {f"/project/{path}": json.dumps(data) for path, data in files.items()}


def explained_by_lockfile(
    tree: Tree, requests: Broken, gone: set[str], absent: set[str]
) -> bool:
    """Whether the shorter lockfile itself names another copy that does not fit here.

    Then it is a correct lockfile of another tree, and nothing is missing for it.
    """
    listed = set(tree.plan) - absent
    return all(
        start not in absent
        and tree.right(start, edge, listed)
        and tree.target(start, edge[0], listed) in gone
        for start, edge in requests
    )


def cases() -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """Good installs, and installs with a gap that nothing explains."""
    rng = random.Random(START)
    found: list[tuple[str, dict[str, Any]]] = []
    skipped = 0
    for _ in range(TREES):
        project = universe(rng)["a@1.0.0"] | {"name": "project"}
        tree = Tree(universe(rng), project)
        for kind in ("dependencies", "optionalDependencies"):
            project[kind] = {
                name: rng.choice(list(RANGES))
                for name in rng.sample(NAMES, rng.choice((1, 2)))
            }
        try:
            tree.build()
            gone = tree.left_out()
        except Skip:
            skipped += 1
            continue
        good = {place: x for place, x in tree.plan.items() if place not in gone}
        correct = broken(tree, good)
        bad: list[tuple[str, dict[str, str], set[str]]] = []
        silent = "lost, and the lockfile does not know the request"
        # A package that fits is lost, and npm says nothing.
        if fitting := sorted(tree.optional_places() - gone):
            lost = tree.removed_with(rng.choice(fitting), gone)
            rest = {place: x for place, x in good.items() if place not in lost}
            bad.append(("lost", rest, set()))
            bad.append(("lost, not in the lockfile", rest, lost))
            bad.append((silent, rest, lost))
        # Another version is there than the planned one.
        if good:
            place = rng.choice(sorted(good))
            name, _, version = good[place].rpartition("@")
            another = rng.choice([x for x in VERSIONS if x != version])
            bad.append(("wrong version", good | {place: f"{name}@{another}"}, set()))
        # The tarball of an installed package holds an old copy of what it asks for.
        inside = [
            (f"{start}/node_modules/{name}", f"{name}@{version}")
            for start in good
            for name, range_, _ in edges(tree.entry(start))
            for version in VERSIONS
            if version not in RANGES[range_]
            and f"{start}/node_modules/{name}" not in tree.plan
        ]
        if inside:
            place, package = rng.choice(inside)
            bad.append(("old copy in a package", good | {place: package}, set()))
        for locked in (True, False):
            way = "lockfile" if locked else "no lockfile"
            kind = "with a correct gap" if correct else "complete"
            found.append((f"{way}: good, {kind}", case(tree, good, locked)))
            # The lockfile does not know a request, but nothing is missing because of it.
            known = [(x, edge[0]) for x in good for edge in edges(tree.entry(x))]
            if locked and known:
                item = case(tree, good, True, (), [rng.choice(known)])
                found.append((f"{way}: good, {kind}, unknown request", item))
            for name, plan, absent in bad:
                if absent and not locked:
                    continue
                # Only a request that was fulfilled before proves that something is wrong.
                worse = {
                    (start, edge)
                    for start, edge in broken(tree, plan) - correct
                    # A replaced package asks for other things than before.
                    if not start or plan[start] == good.get(start)
                }
                unknown = []
                if name == silent:
                    # npm compares the project itself with the lockfile, and stops.
                    worse = {(start, edge) for start, edge in worse if start}
                    unknown = [(start, edge[0]) for start, edge in worse]
                if worse and not (
                    absent and explained_by_lockfile(tree, worse, gone, absent)
                ):
                    item = case(tree, plan, locked, absent, unknown)
                    found.append((f"{way}: {name}", item))
    return found, skipped


# Runs the real program once for each install. Only the disk and the process
# are made up, so that thousands of installs need no folders.
DRIVER = r"""
const fs = require("node:fs");
const [program, input, semver] = process.argv.slice(2);
const source = fs.readFileSync(program, "utf8");
const report = process.report.getReport();
const clean = (path) => path.replaceAll("\\", "/");
function check(files) {
    const disk = new Map(Object.entries({
        ...files, "/logs/run/a-debug-0.log": "0 info", "/npm/package.json": '{"version": "11.21.3"}',
    }));
    const folders = new Map();
    for (const path of disk.keys()) {
        const parts = path.split("/");
        for (let n = parts.length - 1; n > 0; n--) {
            const folder = parts.slice(0, n).join("/");
            folders.set(folder, (folders.get(folder) ?? new Set()).add(parts[n]));
        }
    }
    const disks = {
        existsSync: (path) => disk.has(clean(path)) || folders.has(clean(path)),
        readdirSync: (path) => [...folders.get(clean(path))],
        readFileSync: (path) => disk.get(clean(path)),
    };
    const load = (name) => name === "node:fs" ? disks
        : name.endsWith("semver") ? require(semver) : require(name);
    const { version, platform, arch } = process;
    const made = {
        version, platform, arch, argv: ["node", "/project", "/logs", "/npm"],
        env: {}, report: { getReport: () => report },
    };
    let answer = null;
    new Function("require", "process", "console", source)(
        load, made, { log: (text) => { answer = JSON.parse(text); } });
    return answer;
}
console.log(JSON.stringify(JSON.parse(fs.readFileSync(input, "utf8")).map(check)));
"""


def accepted(program: str, items: list[dict[str, Any]], folder: Path) -> list[bool]:
    node = shutil.which("node")
    assert node is not None
    for name, text in {
        "driver.js": DRIVER,
        "program.js": program,
        "input.json": json.dumps(items),
    }.items():
        (folder / name).write_text(text, encoding="utf-8")
    arguments = ("driver.js", "program.js", "input.json")
    result = subprocess.run(
        [node, *(str(folder / name) for name in arguments), str(real_semver())],
        capture_output=True,
        text=True,
        check=True,
        timeout=100,
    )
    answers = json.loads(result.stdout)
    assert len(answers) == len(items)
    return [not any(x[f"{y}Count"] for y in KINDS) for x in answers]


def count(program: str, folder: Path) -> tuple[Counter[str], Counter[str], int]:
    """Return how many installs of each kind there are, and how many are accepted."""
    found, skipped = cases()
    answers = accepted(program, [item for _, item in found], folder)
    kinds = [kind for kind, _ in found]
    return (
        Counter(kinds),
        Counter(kind for kind, ok in zip(kinds, answers, strict=True) if ok),
        skipped,
    )


@needs_tools
def test_no_unexplained_gap_is_ever_accepted(tmp_path: Path) -> None:
    total, passed, _ = count(INSTALL_CHECK, tmp_path)
    bad = {kind for kind in total if "good" not in kind}
    assert len(bad) == 8 and min(total.values()) >= 100, total
    assert {kind: passed[kind] for kind in bad if passed[kind]} == {}
    # Good installs must still pass, or the check would be of no use.
    refused = {kind: total[kind] - passed[kind] for kind in total.keys() - bad}
    # Without a lockfile, no gap is excused.
    gap = "no lockfile: good, with a correct gap"
    assert refused.pop(gap) == total[gap]
    assert len(refused) == 5 and set(refused.values()) == {0}, refused


WEAKER = {
    "an installed package is a reason": (
        "|| here.has(resolve(path, name))",
        "",
        "lockfile: lost",
    ),
    "the lockfile may lack a package": (
        "return path !== null && !here.has(path)",
        "return path === null || !here.has(path)",
        "lockfile: lost, not in the lockfile",
    ),
    "any version further up will do": (
        "} else if (!right(from, name, range) &&",
        "} else if (nearest(from, name) === null &&",
        "no lockfile: lost",
    ),
    "only the lockfile tells what is asked for": (
        'const entry = readJson(join(project, from, "package.json"));\n',
        (
            'const entry = (fs.existsSync(join(project, "package-lock.json")) ? readJson('
            'join(project, "package-lock.json")).packages : {})[from] ?? readJson('
            'join(project, from, "package.json"));\n'
        ),
        "lockfile: lost, and the lockfile does not know the request",
    ),
    "an old copy does not matter": (
        "const place = nearest(from, name);",
        (
            "const place = [...places(from, name)].reverse().find((place) => "
            'fs.existsSync(join(project, place, "package.json"))) ?? null;'
        ),
        "lockfile: old copy in a package",
    ),
}


@needs_tools
@pytest.mark.parametrize(("old", "new", "kind"), WEAKER.values(), ids=WEAKER)
def test_the_random_installs_find_a_weaker_check(
    tmp_path: Path, old: str, new: str, kind: str
) -> None:
    """A test that never fails proves nothing."""
    assert INSTALL_CHECK.count(old) == 1
    _, passed, _ = count(INSTALL_CHECK.replace(old, new), tmp_path)
    assert passed[kind] > 0


@pytest.mark.parametrize("range_", RANGES)
def test_the_table_of_ranges_has_no_mistake(range_: str) -> None:
    assert RANGES[range_] and set(RANGES[range_]) <= set(VERSIONS)
    assert list(RANGES[range_]) == sorted(RANGES[range_])
