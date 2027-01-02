"use strict";

const { spawnSync } = require("node:child_process");
const { existsSync, lstatSync, mkdtempSync, readFileSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const PART = "[a-z0-9][a-z0-9._-]*";
const PACKAGE = "(?:@" + PART + "/)?" + PART;
const LOCATION = new RegExp("^node_modules/" + PACKAGE + "(?:/node_modules/" + PACKAGE + ")*$");
const NUMBER = "(?:0|[1-9][0-9]*)";
const VERSION = NUMBER + "\\." + NUMBER + "\\." + NUMBER + "(?:-[0-9A-Za-z.-]+)?";
const EXACT = new RegExp("^" + VERSION + "$");
const SPEC = new RegExp("^[~^]?" + VERSION + "$");
const INTEGRITY = /^sha512-[A-Za-z0-9+/]{86}==$/;
const EXPECTED = "42";
const LIMIT = 1024 * 1024;
const MANIFEST_KEYS = new Set(["name", "version", "private", "dependencies"]);
const ROOT_KEYS = new Set(["name", "version", "dependencies"]);
const LOCK_KEYS = new Set(["name", "version", "lockfileVersion", "requires", "packages"]);
const FORBIDDEN_ENTRY_KEYS = ["name", "link", "inBundle", "bundleDependencies"];
const INSTALL_ERRORS = new Set(["EBADPLATFORM", "ETARGET", "E404"]);
const NETWORK_ERROR = new RegExp("^(?:" + [
    "E5[0-9]{2}", "E408", "E429", "ECONN[A-Z]+", "ETIMEDOUT", "EIDLETIMEOUT", "ENOTFOUND", "EAI_[A-Z]+",
    "ENETUNREACH", "ENETDOWN", "ENETRESET", "EHOSTUNREACH", "EHOSTDOWN", "EADDRNOTAVAIL", "EPIPE", "EPROTO", "ERR_SOCKET_[A-Z_]+", "ERR_SSL_[A-Z0-9_]+",
    "ERR_TLS_[A-Z0-9_]+", "ERR_STREAM_PREMATURE_CLOSE", "CERT_[A-Z_]+", "UNABLE_TO_[A-Z_]+",
    "ERESPONSETIMEOUT", "ETRANSFERTIMEOUT", "FETCH_ERROR", "FETCH_ABORTED", "SELF_SIGNED_CERT_IN_CHAIN", "DEPTH_ZERO_SELF_SIGNED_CERT",
].join("|") + ")$");
const REGISTRY = "https://registry.npmjs.org/";

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function onlyKeys(value, keys) {
    return isObject(value) && Object.keys(value).every((key) => keys.has(key));
}

function readObject(path) {
    const status = lstatSync(path);
    if (!status.isFile() || status.size > LIMIT) {
        throw new Error("not a small regular file");
    }
    return JSON.parse(readFileSync(path, "utf8"));
}

function packageName(path) {
    // With the slash in front, because a scope may end in "node_modules".
    return ("/" + path).split("/node_modules/").pop();
}

// An address in a dependency would let npm contact another server.
function plainRanges(entry) {
    return ["dependencies", "optionalDependencies", "peerDependencies"].every((key) =>
        !(key in entry) || (isObject(entry[key])
            && Object.values(entry[key]).every((range) => typeof range === "string" && !/[:/]/.test(range))));
}

// Every download must be the named package from the public registry, with its hash.
function validEntry([path, entry]) {
    const name = packageName(path);
    return LOCATION.test(path)
        && isObject(entry)
        && FORBIDDEN_ENTRY_KEYS.every((key) => !(key in entry))
        && typeof entry.version === "string" && EXACT.test(entry.version)
        && entry.resolved === REGISTRY + name + "/-/" + name.split("/").pop() + "-" + entry.version + ".tgz"
        && typeof entry.integrity === "string" && INTEGRITY.test(entry.integrity)
        && plainRanges(entry);
}

function validProject() {
    if ([".npmrc", "npm-shrinkwrap.json", "node_modules"].some((path) => existsSync(path))) {
        return false;
    }
    try {
        const manifest = readObject("package.json");
        const lock = readObject("package-lock.json");
        if (!onlyKeys(manifest, MANIFEST_KEYS) || !isObject(manifest.dependencies)
            || !onlyKeys(lock, LOCK_KEYS) || lock.lockfileVersion !== 3 || !isObject(lock.packages)) {
            return false;
        }
        const { "": root, ...packages } = lock.packages;
        const wanted = Object.entries(manifest.dependencies);
        return wanted.length > 0
            && wanted.every(([name, spec]) =>
                typeof spec === "string" && SPEC.test(spec)
                && Object.hasOwn(packages, "node_modules/" + name))
            && onlyKeys(root, ROOT_KEYS) && isObject(root.dependencies)
            && Object.keys(root.dependencies).length === wanted.length
            && wanted.every(([name, spec]) => root.dependencies[name] === spec)
            && Object.entries(packages).every(validEntry);
    } catch {
        return false;
    }
}

function allows(list, value) {
    const values = [list ?? []].flat();
    const wanted = values.filter((item) => !item.startsWith("!"));
    return !values.includes("!" + value) && (wanted.length === 0 || wanted.includes(value) || wanted.includes("any"));
}

// The place where Node looks for a package, starting at the package that asks for it.
function resolvedPath(packages, from, name) {
    for (let base = from; ; base = base.slice(0, Math.max(0, base.lastIndexOf("/node_modules/")))) {
        const path = (base ? base + "/" : "") + "node_modules/" + name;
        if (Object.hasOwn(packages, path)) {
            return path;
        }
        if (!base) {
            return null;
        }
    }
}

// npm leaves out an optional package without an error if its download fails.
function optionalPackageMissing() {
    const libc = process.report.getReport().header.glibcVersionRuntime ? "glibc" : "musl";
    const { packages } = readObject("package-lock.json");
    const installed = (path) => existsSync(join(path, "package.json"));
    // A package that only a left-out package asks for is not missing.
    const asked = new Set(Object.entries(packages).filter(([path]) => installed(path)).flatMap(([from, entry]) =>
        Object.keys({ ...entry.dependencies, ...entry.optionalDependencies })
            .map((name) => resolvedPath(packages, from, name))));
    return Object.entries(packages).some(([path, entry]) =>
        entry.optional === true && asked.has(path)
        && allows(entry.os, process.platform) && allows(entry.cpu, process.arch)
        && (process.platform !== "linux" || allows(entry.libc, libc))
        && !installed(path));
}

function npm(args, cache) {
    const options = {
        encoding: "utf8",
        maxBuffer: 64 * LIMIT,
        env: {
            ...process.env,
            npm_config_cache: cache,
            npm_config_userconfig: join(cache, "no-user-config"),
            npm_config_globalconfig: join(cache, "no-global-config"),
        },
    };
    // Windows resolves the npm.cmd shim through cmd. All arguments are fixed by this oracle.
    return process.platform === "win32"
        ? spawnSync("cmd.exe", ["/d", "/c", "npm", ...args], options)
        : spawnSync("npm", args, options);
}

function fail(name, code = 1) {
    console.log("REPROPROOF_FAILURE_CLASS=" + name);
    return code;
}

function unavailable() {
    console.log("INFRASTRUCTURE_ERROR");
    return 75;
}

function main() {
    if (!validProject()) {
        return fail("InvalidManifest", 2);
    }

    const cache = mkdtempSync(join(tmpdir(), "reproproof-npm-"));
    try {
        const registry = "--registry=" + REGISTRY;
        if (npm(["ping", registry, "--no-update-notifier"], cache).status !== 0) {
            return unavailable();
        }

        const install = npm([
            "ci", registry, "--ignore-scripts", "--no-audit", "--no-fund", "--no-update-notifier",
        ], cache);
        if (install.status !== 0) {
            const diagnostics = (install.stderr || "") + "\n" + (install.stdout || "");
            const code = /^npm (?:error|ERR!) code (\S+)\s*$/m.exec(diagnostics)?.[1];
            if (code && NETWORK_ERROR.test(code)) {
                return unavailable();
            }
            return fail(INSTALL_ERRORS.has(code) ? code : "InstallFailed");
        }

        const app = spawnSync(process.execPath, ["app.js"], { encoding: "utf8" });
        if (app.status !== 0 || app.stdout.replace(/\r\n/g, "\n") !== EXPECTED + "\n") {
            return optionalPackageMissing() ? unavailable() : fail("AppFailure");
        }
        console.log(EXPECTED);
        return 0;
    } finally {
        rmSync(cache, { recursive: true, force: true });
    }
}

process.exitCode = main();
