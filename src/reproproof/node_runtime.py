"""The settings of a Node container: npm without scripts, and proof of what really ran."""

import re
from uuid import uuid4

from reproproof.contracts import ObservedTarget
from reproproof.environment import (
    CPU,
    DOCKER_LOST,
    OS,
    CommandResult,
    Probe,
    _decode_probe,
    _field,
    _string,
)
from reproproof.execution import InstallPolicy, Runtime, Step

# Node 26 knows `os.machine()`, which tells ppc64le from ppc64.
NODE_PROBE = """\
const os = require("node:os");
const { header } = process.report.getReport();
console.log(JSON.stringify({
    machine: os.machine(),
    arch: process.arch,
    uname: { system: os.type(), release: os.release(), version: os.version(), machine: os.machine() },
    implementation: process.release.name,
    version: process.version,
    modules: process.versions.modules,
    napi: process.versions.napi,
    libc: { name: header.glibcVersionRuntime ? "glibc" : "other", version: header.glibcVersionRuntime || "unknown" },
}));
"""
NODE_VERSION = re.compile(r"v([0-9]{1,3})\.[0-9]{1,4}\.[0-9]{1,4}")
# How Node names a CPU, if that differs from our name. Node writes ppc64 for both byte
# orders, so only `machine` decides.
NODE_ARCH = {"amd64": "x64", "ppc64le": "ppc64"}


def _node_facts(
    stdout: bytes,
) -> tuple[ObservedTarget, dict[str, object], tuple[str, ...]]:
    data = _decode_probe(stdout)
    uname = _field(data, "uname", dict) or {}
    libc = _field(data, "libc", dict) or {}
    cpu = CPU.get(_string(data, "machine").lower(), "unknown")
    version = _string(data, "version")
    modules = _string(data, "modules")
    match = NODE_VERSION.fullmatch(version)
    is_node = match is not None and _string(data, "implementation") == "node"
    issues = []
    if _string(data, "arch") != NODE_ARCH.get(cpu, cpu):
        issues.append("Node was built for another CPU than the observed one")
    observed = ObservedTarget(
        os=OS.get(_string(uname, "system").lower(), "unknown"),
        cpu=cpu,
        runtime=f"node {match[1]}" if match is not None and is_node else "unknown",
        abi=f"node-{modules}" if re.fullmatch(r"[0-9]{1,4}", modules) else "unknown",
    )
    details: dict[str, object] = {
        "uname": {
            key: _string(uname, key)
            for key in ("system", "release", "version", "machine")
        },
        "version": version,
        "napi": _string(data, "napi"),
        "libc": {key: _string(libc, key) for key in ("name", "version")},
    }
    return observed, details, tuple(issues)


NODE = Probe("node", ("-e", NODE_PROBE), _node_facts)

REGISTRY = "https://registry.npmjs.org/"
LOGS = "/tmp/reproproof-npm-logs"
# npm stops if both files have the same path. Nothing can be created in this folder.
NPM_SETTINGS = (
    "HOME=/tmp",
    "TMPDIR=/tmp",
    "npm_config_cache=/tmp/reproproof-npm-cache",
    "npm_config_userconfig=/reproproof/no-user-npmrc",
    "npm_config_globalconfig=/reproproof/no-global-npmrc",
    f"npm_config_registry={REGISTRY}",
    "npm_config_ignore_scripts=true",
    "npm_config_audit=false",
    "npm_config_fund=false",
    "npm_config_update_notifier=false",
    "npm_config_progress=false",
    "npm_config_color=false",
    # With npm's own numbers, a lost network takes longer than a step may take.
    "npm_config_fetch_retries=1",
    "npm_config_fetch_retry_mintimeout=1000",
    "npm_config_fetch_retry_maxtimeout=3000",
)
# Writes only package-lock.json, and installs nothing.
WRITE_LOCKFILE = ("npm", "install", "--package-lock-only")
NPM_COMMANDS: dict[Step, tuple[tuple[str, ...], ...]] = {
    "install": (
        ("npm", "ci"),
        ("npm", "install", "--no-package-lock"),
        WRITE_LOCKFILE,
    ),
    "build": (("npm", "run", "build"),),
    "test": (("npm", "test"),),
}
# The last line that this prints says whether npm ran, and how the command ended. npm
# writes its log file as soon as it starts, so the file is the proof. Without this line,
# Docker may have been lost: then `docker exec` can end with any code, also silently.
PROVEN_STEP = """\
token=$1
shift
"$@"
code=$?
ran=no
for file in "$0/$token"/*; do
    if [ -s "$file" ]; then ran=yes; fi
done
printf '\\n%s %s %s\\n' "$token" "$ran" "$code" >&2
exit "$code"
"""
_TOKEN_PLACE = 4


def _node_step(
    step: Step, command: tuple[str, ...], install_policy: InstallPolicy
) -> tuple[str, ...]:
    if install_policy != "wheel-only":
        raise ValueError("npm never runs install scripts")
    token = f"reproproof-{uuid4().hex}"
    if step != "oracle":
        if command not in NPM_COMMANDS[step]:
            raise ValueError("Expected an npm command of the adapter")
        # On the command line, so that neither the project nor its scripts change it.
        command = (
            *command,
            "--ignore-scripts",
            # Also for what a package of the project needs itself.
            "--allow-git=none",
            "--allow-remote=none",
            f"--registry={REGISTRY}",
            f"--logs-dir={LOGS}/{token}",
        )
    return ("sh", "-c", PROVEN_STEP, LOGS, token, *command)


def _finished(argv: tuple[str, ...], result: CommandResult) -> CommandResult:
    """Keep a result only if the command is proven to have ended in this way."""
    token = argv[_TOKEN_PLACE].encode()
    found = list(
        re.finditer(rb"\n" + token + rb" (yes|no) ([0-9]{1,3})(?:\n|\Z)", result.stderr)
    )
    stderr = result.stderr
    if found:
        stderr = stderr[: found[-1].start()] + b"\n" + stderr[found[-1].end() :]
        is_npm = argv[_TOKEN_PLACE + 1] == "npm"
        if int(found[-1][2]) == result.exit_code and (
            found[-1][1] == b"yes" or not is_npm
        ):
            return CommandResult(result.exit_code, result.stdout, stderr)
    return CommandResult(
        None,
        result.stdout,
        stderr,
        result.interruption or "interrupted",
        result.startup_failed,
    )


NODE_CONTAINER = Runtime(
    program="node",
    idle=("-e", "setTimeout(() => {}, Number(process.argv[1]) * 1000)"),
    env=NPM_SETTINGS,
    prepare=_node_step,
    finish=_finished,
    lost=DOCKER_LOST,
)

# npm ends with 0 if it could not load an optional package, and sometimes even without
# any network. So the package.json of every installed package must be satisfied in the
# place where Node looks. Only the lockfile can excuse a missing package, and only if that
# package does not fit this system. This also reads npm's whole log file. It runs before any code of the project. Its arguments are the project,
# the folder with the logs, and the folder of npm itself.
INSTALL_CHECK = r"""
"use strict";
const fs = require("node:fs");
const { join } = require("node:path");
const [project, logs, npm] = process.argv.slice(1);
// Packages that npm could not load, by its own log.
const network = new Set();
const lost = new Set();
const unclear = new Set();
// Optional packages that are missing without a lockfile.
const missing = new Set();
const MAX_LOG_FILES = 5;

function readJson(path) {
    return JSON.parse(fs.readFileSync(path, "utf8").replace(/^\uFEFF/, ""));
}

function readLogs() {
    const files = fs.readdirSync(logs).flatMap((run) =>
        fs.readdirSync(join(logs, run)).map((name) => join(logs, run, name)));
    // npm stops writing after this many files.
    if (files.length === 0 || files.length >= MAX_LOG_FILES) {
        unclear.add("npm's log is not complete");
    }
    const last = new Map();
    for (const line of files.sort().flatMap((file) => fs.readFileSync(file, "utf8").split("\n"))) {
        const text = line.replace(/^\d+ /, "");
        let match = /^http fetch GET (\d{3}) (\S+)/.exec(text);
        if (match) {
            last.set(match[2], match[1] === "200" || match[1] === "304");
        } else if ((match = /^http fetch GET (\S+) attempt \d+ failed with/.exec(text))) {
            last.set(match[1], false);
        } else if ((match = /^verbose reify failed optional dependency (.+)$/.exec(text))) {
            network.add(match[1].split("/node_modules/").pop());
        }
    }
    for (const [address, loaded] of last) {
        if (!loaded) {
            network.add(address.split("?")[0].split("/").slice(3).join("/"));
        }
    }
}

const semver = require(join(npm, "node_modules", "semver"));
const npmVersion = readJson(join(npm, "package.json")).version;
const libc = process.report.getReport().header.glibcVersionRuntime ? "glibc" : "musl";

function allows(list, value) {
    const values = [list ?? []].flat().map(String);
    const wanted = values.filter((item) => !item.startsWith("!"));
    return !values.includes("!" + value)
        && (wanted.length === 0 || wanted.includes(value) || wanted.includes("any"));
}

// Whether npm may install this one package here, without what it needs itself.
function suits(entry) {
    const engines = entry.engines && !Array.isArray(entry.engines) ? entry.engines : {};
    return allows(entry.os, process.platform)
        && allows(entry.cpu, process.arch)
        && (process.platform !== "linux" || allows(entry.libc, libc))
        && [[engines.node, process.version], [engines.npm, npmVersion]].every(
            ([range, version]) => typeof range !== "string"
                || semver.satisfies(version, range, { includePrerelease: true }));
}

// A tag, an alias or an unreadable range cannot be compared.
function comparable(range) {
    return typeof range === "string" && semver.validRange(range, true) !== null;
}

// As npm does it: "*" also allows versions such as 1.0.0-beta.
function matches(version, range) {
    return ["", "*"].includes(range.trim()) || semver.satisfies(version, range, true);
}

// The places where Node looks for a package, the nearest one first.
function* places(from, name) {
    for (let base = "/" + from; ; base = base.slice(0, base.lastIndexOf("/node_modules/"))) {
        yield (base + "/node_modules/" + name).replace(/^\/+/, "");
        if (!base.includes("/node_modules/")) {
            return;
        }
    }
}

// What a package asks for. An optional package wins over a needed one of the same name.
function requests(entry, isProject) {
    const peers = Object.entries(entry.peerDependencies ?? {})
        .filter(([name]) => entry.peerDependenciesMeta?.[name]?.optional !== true);
    const all = new Map([
        ...peers, ...Object.entries(isProject ? entry.devDependencies ?? {} : {}),
        ...Object.entries(entry.dependencies ?? {}),
    ].map(([name, range]) => [name, [range, false]]));
    for (const [name, range] of Object.entries(entry.optionalDependencies ?? {})) {
        all.set(name, [range, true]);
    }
    return all;
}

// The place where Node finds a package now, or null.
function nearest(from, name) {
    return [...places(from, name)]
        .find((place) => fs.existsSync(join(project, place, "package.json"))) ?? null;
}

// Whether Node finds the package, in a version that the asking package allows.
function right(from, name, range) {
    const place = nearest(from, name);
    const found = place === null ? {} : readJson(join(project, place, "package.json"));
    return found.name === name && semver.valid(found.version, true) !== null
        && matches(found.version, range);
}

// What every installed package asks for must be there, in a version that fits. `excuse`
// tells whether the lockfile shows why an optional package is missing.
function checkRequests(from, gaps, excuse) {
    const entry = readJson(join(project, from, "package.json"));
    for (const [name, [range, optional]] of requests(entry, from === "")) {
        if (!optional) {
            // For a peer, npm may take another version and only warn. A tag or an alias of
            // a needed package cannot be compared, but npm stops if it is missing.
            const exact = Object.hasOwn(entry.dependencies ?? {}, name) && comparable(range);
            if (exact ? !right(from, name, range) : nearest(from, name) === null) {
                unclear.add(name + " is not installed as it is asked for");
            }
        } else if (!comparable(range)) {
            unclear.add(name + " has a range that cannot be compared");
        } else if (!right(from, name, range) && !excuse(from, name, range)) {
            gaps.add(name);
        }
    }
    const list = (place) => fs.existsSync(join(project, place))
        ? fs.readdirSync(join(project, place)).filter((name) => !name.startsWith(".")) : [];
    const modules = (from === "" ? "" : from + "/") + "node_modules";
    for (const name of list(modules).flatMap((name) => name.startsWith("@")
        ? list(modules + "/" + name).map((part) => name + "/" + part) : [name])) {
        if (fs.existsSync(join(project, modules, name, "package.json"))) {
            checkRequests(modules + "/" + name, gaps, excuse);
        }
    }
}

// The lockfile lists every package with its place, also those that do not fit here.
function compare(packages) {
    const installed = (path) => {
        const file = join(project, path, "package.json");
        if (!fs.existsSync(file)) {
            return false;
        }
        const { version } = readJson(file);
        if (semver.clean(String(version)) !== semver.clean(packages[path].version)) {
            unclear.add(path + " has another version than the lockfile");
        }
        return true;
    };
    const resolve = (from, name) =>
        [...places(from, name)].find((path) => Object.hasOwn(packages, path)) ?? null;
    const here = new Set(Object.keys(packages).filter((path) => path === "" || installed(path)));
    // npm leaves out an optional package if it, or something that it needs, does not fit.
    // What is installed cannot be that reason, in whatever version: npm only warns then.
    const fits = (path, seen = new Set()) => {
        if (path === null || seen.has(path)) {
            return true;
        }
        seen.add(path);
        return suits(packages[path]) && [...requests(packages[path], false)].every(
            ([name, [, optional]]) => optional
                || here.has(resolve(path, name))
                || fits(resolve(path, name), seen));
    };
    checkRequests("", lost, (from, name, range) => {
        const path = resolve(from, name);
        return path !== null && !here.has(path)
            && matches(packages[path].version, range) && !fits(path);
    });
    for (const [path, entry] of Object.entries(packages)) {
        const optional = entry.optional === true || entry.devOptional === true || entry.inert === true;
        if (!optional && !here.has(path)) {
            unclear.add(path + " is not installed");
        }
    }
}

try {
    readLogs();
    if (fs.existsSync(join(project, "package-lock.json"))) {
        compare(readJson(join(project, "package-lock.json")).packages);
    } else {
        checkRequests("", missing, () => false);
    }
} catch (error) {
    unclear.add("the check failed: " + (error.code ?? error.name));
}
const some = (names) => [...names].slice(0, 3).map((name) => name.slice(0, 100));
console.log(JSON.stringify(Object.fromEntries(
    Object.entries({ network, unclear, missing, lost }).flatMap(([kind, names]) =>
        [[kind, some(names)], [kind + "Count", names.size]]))));
"""
NO_LOCKFILE = (
    "An optional package is missing, and without a lockfile the reason is not known. "
    "Create a package-lock.json with `npm install --package-lock-only`, then try again. "
    "Only lockfile version 3 is supported."
)
NPM_FOLDER = "/usr/local/lib/node_modules/npm"


def install_check(workdir: str) -> tuple[str, ...]:
    return ("node", "-e", INSTALL_CHECK, workdir, LOGS, NPM_FOLDER)


def read_install_check(result: CommandResult) -> str:
    """Return why the install does not count, or an empty text if all is there."""
    return read_install_gap(result)[1]


def read_install_gap(result: CommandResult) -> tuple[str, str]:
    """Return the kind of the gap and its text. Both are empty if all is there."""
    unknown = "It is not known whether npm installed every package"
    # The first reason counts. After a lost network, a lockfile would not help.
    texts = {
        "network": "npm could not load everything. Check the network and the registry, "
        "then try again",
        "unclear": unknown,
        "missing": NO_LOCKFILE,
        "lost": "A package that fits this system is missing or has a wrong version, and "
        "npm did not report it",
    }
    if result.exit_code != 0:
        return "unclear", unknown
    try:
        data = _decode_probe(result.stdout)
        counts = {kind: data[f"{kind}Count"] for kind in texts}
        if any(type(count) is not int or count < 0 for count in counts.values()):
            return "unclear", unknown
        kind = next((kind for kind, count in counts.items() if count), None)
        if kind is None:
            return "", ""
        names = ", ".join(map(str, data[kind]))
    except (KeyError, TypeError, ValueError, RecursionError):
        return "unclear", unknown
    return kind, (
        f"{texts[kind]} Missing: {names}"
        if kind == "missing"
        else f"{texts[kind]}: {names}"
    )
