"use strict";

const { transform } = require("lightningcss");

const result = transform({
    filename: "input.css",
    code: Buffer.from("a { color: red; }"),
    minify: true,
});
console.log(result.code.toString().trim());
