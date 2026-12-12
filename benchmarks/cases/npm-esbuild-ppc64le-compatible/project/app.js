"use strict";

const { execFileSync } = require("node:child_process");

const binary = require.resolve("@esbuild/linux-" + process.arch + "/bin/esbuild");
console.log(execFileSync(binary, ["--version"], { encoding: "utf8" }).trim());
