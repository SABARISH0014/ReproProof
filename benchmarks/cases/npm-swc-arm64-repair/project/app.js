"use strict";

const { transformSync } = require("@swc/core");

const source = "export const total = (items: number[]): number => items.reduce((sum: number, item: number) => sum + item, 0);";
const { code } = transformSync(source, {
  jsc: { parser: { syntax: "typescript" }, target: "es2018" },
  module: { type: "commonjs" },
});

const compiled = {};
new Function("exports", code)(compiled);
console.log(compiled.total([5, 12, 25]));
