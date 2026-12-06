// Argument checks of examples/qa/qa-screenshot.js. Run: node --test tests/qa-screenshot.test.js
// No browser and no server are used (check the screenshot itself once by hand).
"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const path = require("node:path");
const Q = require("../examples/qa/qa-screenshot.js");

test("size: reads <width>x<height>", () => {
  assert.deepEqual(Q.parseSize("390x844"), { width: 390, height: 844 });
  assert.deepEqual(Q.parseSize("1280x800"), { width: 1280, height: 800 });
});

test("size: refuses bad shapes and ranges", () => {
  for (const s of ["390", "390x", "x844", "390*844", "39x844", "390x99999", "-390x844", "390x844x1", undefined]) {
    assert.throws(() => Q.parseSize(s), undefined, String(s));
  }
});

test("output: only a .png directly under /tmp/qa/", () => {
  assert.equal(Q.checkOutPath("/tmp/qa/home-390.png"), "/tmp/qa/home-390.png");
  assert.equal(Q.checkOutPath("/tmp/qa/./a.png"), "/tmp/qa/a.png");
});

test("output: refuses paths outside /tmp/qa/, relative paths, .. escapes and non-png files", () => {
  for (const p of [
    "/tmp/a.png",
    "/tmp/qa.png",
    "/tmp/qa",
    "/tmp/qa/",
    "/tmp/qax/a.png",
    "/tmp/qa/../a.png",
    "/tmp/qa/../../srv/myapp/.claude/settings.json",
    "/tmp/qa/sub/a.png",
    "/srv/myapp/a.png",
    "tmp/qa/a.png",
    "a.png",
    "/tmp/qa/a.js",
    "/tmp/qa/a",
    "",
    undefined,
  ]) {
    assert.throws(() => Q.checkOutPath(p), undefined, String(p));
  }
});

test("path: only inside localhost:8080 (default /)", () => {
  assert.equal(Q.toUrl(undefined), `${Q.ORIGIN}/`);
  assert.equal(Q.toUrl("/"), `${Q.ORIGIN}/`);
  assert.equal(Q.toUrl("/?x=1#y"), `${Q.ORIGIN}/?x=1#y`);
  for (const p of ["//example.com/", "http://example.com/", "https://example.com", "example.com", "/\\example.com", ""]) {
    assert.throws(() => Q.toUrl(p), undefined, p);
  }
});

test("command: bad arguments exit with 2 before starting a browser or a server", () => {
  const script = path.join(__dirname, "..", "examples", "qa", "qa-screenshot.js");
  for (const args of [[], ["390x844"], ["390x844", "/tmp/a.png"], ["390x844", "/tmp/qa/a.png", "//example.com"], ["a", "b", "c", "d"]]) {
    const r = spawnSync(process.execPath, [script, ...args], { encoding: "utf8", timeout: 10_000 });
    assert.equal(r.status, 2, `${args.join(" ")}: ${r.stderr}`);
    assert.notEqual(r.stderr.trim(), "");
  }
});
