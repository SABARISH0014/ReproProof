"use strict";

const { spawnSync } = require("node:child_process");
const { existsSync, mkdtempSync, readFileSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const NAME = /^(?:@[a-z0-9][a-z0-9._-]*\/)?[a-z0-9][a-z0-9._-]*$/;
const PART = "(?:0|[1-9][0-9]*|[xX*])";
const VERSION = "(?:v?" + PART + "(?:\\." + PART + "){0,2})(?:-[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?";
const COMPARATOR = "(?:[~^=]|[<>]=?)?\\s*" + VERSION;
const CLAUSE = "(?:" + VERSION + "\\s+-\\s+" + VERSION + "|" + COMPARATOR + "(?:\\s+" + COMPARATOR + ")*)";
const RANGE = new RegExp("^" + CLAUSE + "(?:\\s*\\|\\|\\s*" + CLAUSE + ")*$");
const EXPECTED = "a{color:red}";
const KEYS = new Set(["name", "version", "private", "dependencies"]);
const INSTALL_ERRORS = new Set(["EBADPLATFORM", "ETARGET", "E404"]);
const REGISTRY = "--registry=https://registry.npmjs.org";

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function validManifest() {
    if ([".npmrc", "package-lock.json", "npm-shrinkwrap.json"].some((path) => existsSync(path))) {
        return false;
    }
    try {
        const manifest = JSON.parse(readFileSync("package.json", "utf8"));
        return isObject(manifest)
            && Object.keys(manifest).every((key) => KEYS.has(key))
            && isObject(manifest.dependencies)
            && Object.entries(manifest.dependencies).every(([name, spec]) =>
                NAME.test(name) && typeof spec === "string" && RANGE.test(spec.trim()));
    } catch {
        return false;
    }
}

function npm(args, cache) {
    const options = {
        encoding: "utf8",
        env: { ...process.env, npm_config_cache: cache },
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

function main() {
    if (!validManifest()) {
        return fail("InvalidManifest", 2);
    }

    const cache = mkdtempSync(join(tmpdir(), "reproproof-npm-"));
    try {
        if (npm(["ping", REGISTRY, "--no-update-notifier"], cache).status !== 0) {
            console.log("INFRASTRUCTURE_ERROR");
            return 75;
        }

        const install = npm([
            "install", REGISTRY, "--ignore-scripts", "--no-audit", "--no-fund", "--no-update-notifier",
        ], cache);
        if (install.status !== 0) {
            const diagnostics = (install.stderr || "") + "\n" + (install.stdout || "");
            const code = /^npm (?:error|ERR!) code (\S+)\s*$/m.exec(diagnostics)?.[1];
            return fail(INSTALL_ERRORS.has(code) ? code : "InstallFailed");
        }

        const app = spawnSync(process.execPath, ["app.js"], { encoding: "utf8" });
        if (app.status !== 0) {
            if (Number.isInteger(app.status) && /MODULE_NOT_FOUND|Cannot find module/.test(app.stderr || "")) {
                return fail("NativeBindingMissing");
            }
            return fail("AppFailure");
        }
        if (app.stdout.replace(/\r\n/g, "\n") !== EXPECTED + "\n") {
            return fail("AppFailure");
        }
        console.log(EXPECTED);
        return 0;
    } finally {
        rmSync(cache, { recursive: true, force: true });
    }
}

process.exitCode = main();
