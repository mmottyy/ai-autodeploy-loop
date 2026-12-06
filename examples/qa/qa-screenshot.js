#!/usr/bin/env node
// Example: the one fixed command an unattended QA agent may use to take a screenshot.
//   node qa-screenshot.js <width>x<height> <output: a .png directly under /tmp/qa/> [path (default /)]
//   e.g. node qa-screenshot.js 390x844 /tmp/qa/home-390.png
//
// Why a fixed script: unattended agents should not compose shell commands on the spot (heredocs, curl loops,
// ad-hoc browser scripts). Pre-approve this one command instead, and keep this file in AUTOLOOP_GUARD_FILES,
// because changing it changes what the approval allows.
//
// - If nothing listens on PORT, starts START_CMD, waits for it, and afterwards stops only what it started
// - Writes only to a .png directly under /tmp/qa/. Opens only ORIGIN (external requests are blocked and reported;
//   Service Workers are blocked)
// - Prints JSON: console errors, failed requests, blocked external requests, horizontal scrolling
// Playwright is loaded from an absolute path outside the workspace (a node_modules in the workspace cannot replace it).
// Adapt the constants below to your project.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const http = require("node:http");
const { spawn } = require("node:child_process");

const QA_DIR = "/tmp/qa";
const PORT = 8080;
const ORIGIN = `http://localhost:${PORT}`;
const START_CMD = ["go", "run", "."]; // how to start the dev server (run in PROJECT_ROOT, with PORT set)
const PROJECT_ROOT = path.resolve(__dirname, "..");
const START_TIMEOUT_MS = 180_000; // the first build can be slow on a small container
const STOP_TIMEOUT_MS = 5_000; // SIGKILL if SIGTERM does not stop it
const PLAYWRIGHT = "/usr/local/lib/node_modules/playwright"; // where `npm install -g playwright` puts it in the dev image
const USAGE = "usage: node qa-screenshot.js <width>x<height> <output (.png directly under /tmp/qa/)> [path (default /)]";

class UsageError extends Error {}

function parseSize(s) {
  const m = /^(\d{2,4})x(\d{2,4})$/.exec(s || "");
  if (!m) throw new UsageError(`size must be <width>x<height> (e.g. 390x844): ${s}`);
  const width = Number(m[1]);
  const height = Number(m[2]);
  if (width < 200 || width > 3840 || height < 200 || height > 3840) {
    throw new UsageError(`size must be within 200-3840: ${s}`);
  }
  return { width, height };
}

// Only a .png directly under /tmp/qa/. Refuse anything that escapes with .. or the like
function checkOutPath(p) {
  if (!p || !path.isAbsolute(p)) throw new UsageError(`output must be an absolute path under /tmp/qa/: ${p}`);
  const resolved = path.resolve(p);
  if (!resolved.startsWith(QA_DIR + "/") || path.dirname(resolved) !== QA_DIR) {
    throw new UsageError(`output must be directly under /tmp/qa/: ${p}`);
  }
  if (path.extname(resolved) !== ".png") throw new UsageError(`output must be a .png: ${p}`);
  return resolved;
}

// Before writing, make sure /tmp/qa and the file are not symlinks
function prepareOutPath(resolved) {
  fs.mkdirSync(QA_DIR, { recursive: true, mode: 0o700 });
  const dir = fs.lstatSync(QA_DIR);
  if (dir.isSymbolicLink() || !dir.isDirectory() || fs.realpathSync(QA_DIR) !== QA_DIR) {
    throw new UsageError(`${QA_DIR} is not a plain directory (a symlink?)`);
  }
  if (dir.uid !== process.getuid()) throw new UsageError(`${QA_DIR} is not owned by us`);
  let st = null;
  try {
    st = fs.lstatSync(resolved);
  } catch {
    // does not exist yet
  }
  if (st && !st.isFile()) throw new UsageError(`output is not a regular file: ${resolved}`);
}

// Only paths inside ORIGIN (no //example.com, no http://...)
function toUrl(p) {
  const s = p === undefined ? "/" : p;
  if (!s.startsWith("/") || s.startsWith("//") || s.includes("\\")) {
    throw new UsageError(`path must start with / (e.g. /, /?x=1): ${s}`);
  }
  const u = new URL(s, ORIGIN);
  if (u.origin !== ORIGIN) throw new UsageError(`path must stay inside ${ORIGIN}: ${s}`);
  return u.href;
}

function parseArgs(argv) {
  if (argv.length < 2 || argv.length > 3) throw new UsageError(USAGE);
  return { size: parseSize(argv[0]), out: checkOutPath(argv[1]), url: toUrl(argv[2]) };
}

function isServerUp() {
  return new Promise((resolve) => {
    const req = http.get({ host: "localhost", port: PORT, path: "/", timeout: 2000 }, (res) => {
      res.resume();
      resolve(true);
    });
    req.on("timeout", () => req.destroy());
    req.on("error", () => resolve(false));
  });
}

// Start the server in its own process group (so that stopping it also stops the binary it builds)
function startServer(cwd) {
  const child = spawn(START_CMD[0], START_CMD.slice(1), {
    cwd,
    env: { ...process.env, PORT: String(PORT) },
    detached: true,
    stdio: ["ignore", "ignore", "pipe"],
  });
  let stderr = "";
  child.stderr.on("data", (d) => {
    stderr = (stderr + d).slice(-2000);
  });
  // Both "could not start" (not on PATH) and "exited" show up here
  child.ended = null;
  child.on("error", (e) => {
    child.ended = child.ended || `could not start ${START_CMD.join(" ")}: ${e.message}`;
  });
  child.on("exit", (code, signal) => {
    child.ended = child.ended || `${START_CMD.join(" ")} exited (code ${code ?? signal})`;
  });
  child.lastStderr = () => stderr;
  return child;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitForServer(child) {
  const deadline = Date.now() + START_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (child.ended) throw new Error(`${child.ended}: ${child.lastStderr()}`);
    if (await isServerUp()) return;
    await sleep(1000);
  }
  throw new Error(`the server did not start within ${START_TIMEOUT_MS / 1000}s: ${child.lastStderr()}`);
}

function groupAlive(pgid) {
  try {
    process.kill(-pgid, 0);
    return true;
  } catch {
    return false;
  }
}

// Stop only the process group we started, and wait until it is gone (SIGKILL if SIGTERM is not enough).
// Waiting matters: the next run must not mistake a dying server for a running one
async function stopServer(child) {
  if (!child || !child.pid) return;
  const pgid = child.pid;
  if (!groupAlive(pgid)) return;
  try {
    process.kill(-pgid, "SIGTERM");
  } catch {
    return;
  }
  const deadline = Date.now() + STOP_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (!groupAlive(pgid)) return;
    await sleep(100);
  }
  try {
    process.kill(-pgid, "SIGKILL");
  } catch {
    return;
  }
  while (groupAlive(pgid)) await sleep(100);
}

async function shoot({ size, out, url }) {
  const { chromium } = require(PLAYWRIGHT);
  const result = { url, size: `${size.width}x${size.height}`, screenshot: out, consoleErrors: [], failedRequests: [], blockedExternal: [] };
  const browser = await chromium.launch();
  try {
    // Block Service Workers (route() cannot see their requests, so external traffic could slip through)
    const context = await browser.newContext({ viewport: size, serviceWorkers: "block" });
    // Block and record every external request
    await context.route("**/*", (route) => {
      const u = route.request().url();
      if (u.startsWith(ORIGIN + "/") || u === ORIGIN || u.startsWith("data:") || u.startsWith("blob:")) return route.continue();
      result.blockedExternal.push(u);
      return route.abort();
    });
    const page = await context.newPage();
    page.on("console", (m) => {
      if (m.type() === "error") result.consoleErrors.push(m.text());
    });
    page.on("pageerror", (e) => result.consoleErrors.push(String(e)));
    page.on("requestfailed", (r) => {
      if (!result.blockedExternal.includes(r.url())) result.failedRequests.push(`${r.url()} ${r.failure()?.errorText || ""}`.trim());
    });
    page.on("response", (r) => {
      if (r.status() >= 400) result.failedRequests.push(`${r.url()} ${r.status()}`);
    });
    await page.goto(url, { waitUntil: "networkidle", timeout: 30_000 });
    result.horizontalScroll = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    await page.screenshot({ path: out, fullPage: true });
  } finally {
    await browser.close();
  }
  return result;
}

async function main(argv) {
  let args;
  try {
    args = parseArgs(argv);
    prepareOutPath(args.out);
  } catch (e) {
    if (e instanceof UsageError) {
      console.error(e.message);
      return 2;
    }
    throw e;
  }
  let child = null;
  // Even when interrupted (Ctrl+C, a timeout of the agent), stop the server we started before exiting
  let stopping = false;
  const onSignal = async () => {
    if (stopping) return;
    stopping = true;
    await stopServer(child);
    process.exit(1);
  };
  for (const s of ["SIGINT", "SIGTERM", "SIGHUP"]) process.on(s, onSignal);
  try {
    const startedByMe = !(await isServerUp());
    if (startedByMe) {
      child = startServer(PROJECT_ROOT);
      await waitForServer(child);
    }
    const result = await shoot(args);
    result.serverStartedByMe = startedByMe;
    console.log(JSON.stringify(result, null, 2));
    return 0;
  } catch (e) {
    console.error(`failed: ${e.message}`);
    return 1;
  } finally {
    await stopServer(child);
  }
}

module.exports = { parseSize, checkOutPath, toUrl, parseArgs, QA_DIR, ORIGIN };

if (require.main === module) {
  main(process.argv.slice(2)).then((code) => process.exit(code));
}
