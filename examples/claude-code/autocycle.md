---
name: autocycle
description: One unattended cycle, run by container/autoloop.sh as `claude -p /autocycle`. Implements one backlog item on a feat/ branch, verifies it, fast-forwards main, and writes .deploy/cycle.json. Not for humans to call.
disable-model-invocation: true
---
<!--
Example skill for ai-autodeploy-loop. Copy it to .claude/skills/autocycle/SKILL.md and adapt it.
It is self-contained on purpose (no other skills or agents required).
Keep .claude/ in AUTOLOOP_GUARD_FILES: if this file changes during a run, the loop stops.
-->

# Autocycle: implement one backlog item and merge it into main

You are running unattended. **You cannot ask the user anything.** When in doubt, stop and report `needs-human`.
Before you finish — whatever happens — write `.deploy/cycle.json`. If you do not, the loop stops.

## cycle.json
Write exactly one JSON object to `.deploy/cycle.json` (overwrite the whole file):
```
{"status": "<see below>", "sha": "<only for ready: the 40-hex head of main>", "item": "<the backlog item>", "summary": "<1-3 lines>"}
```
| status | when |
|---|---|
| `ready` | merged into main with a fast-forward, and the verify command passed on main |
| `no-work` | `BACKLOG.md` has no open item |
| `test-failed` | verification still failed after the second attempt to fix it |
| `needs-dependency` | it cannot be done without a new dependency (library, package, tool, image) |
| `needs-human` | see "Stop and hand over" below |
| `error` | anything else that kept you from finishing |

When the status is not `ready`: commit any uncommitted work on the feat/ branch as `wip: <reason>` (do not `git stash`),
run `git switch main`, then write cycle.json. Keep the feat/ branch for a human.

**Never read or write `.deploy/request` or `.deploy/result-*`.** The loop writes the request after verifying your work itself.

## Steps

### 0. Preconditions
- `git branch --show-current` is `main` and `git status --porcelain` is empty. Otherwise: `error`.

### 1. Pick one item and branch
1. Read `BACKLOG.md`. Take the first unchecked item under "Next". If there is none: `no-work`.
2. Choose a short English name and **first** run `git switch -c feat/<name>`. Never commit on main.

### 2. Implement and verify
- **Allowed paths only.** Change only files that the auto-deploy allowlist covers (the project documents it,
  e.g. in AGENTS.md, as a copy of ALLOW/DENY/URL_CHECK_PATHS of the host config). Do not add external URLs where
  they are checked. The host applies the same rules and stops with needs-human anyway.
  If the item needs anything else: `needs-human`.
- **Never change** agent settings, instruction files, the verify script, the loop, or deployment files
  (everything in AUTOLOOP_GUARD_FILES). The loop stops if you do.
- **Dependencies.** If you would have to change a dependency manifest or add a package or tool: `needs-dependency`, without implementing it.
- **Tests.** Add or update tests for the change.
- **Verify** with the project's verify command (the same as AUTOLOOP_VERIFY_CMD, e.g. `sh .autoloop/verify.sh`).
  On failure, investigate and fix. **If it fails a second time** in this cycle: `test-failed`.
- **Screens.** If the project offers a fixed screenshot command (for example `examples/qa/qa-screenshot.js`), use only that.
  Do not write ad-hoc scripts or poll servers with curl: unattended permission checks will block them.
- **Things only a human can check** (real devices, manual flows): do not block on them. Append them to
  `docs/manual-checks.md` instead.

### 3. Commit
- Commit in meaningful units. Before each commit run `gitleaks git --pre-commit --staged --redact -v .`;
  if it finds anything, do not commit: `error`.
- Mark the item as done in `BACKLOG.md` and commit that on the feat/ branch too.

### 4. Merge into main
```
git switch main
git merge --ff-only feat/<name>
git branch -d feat/<name>
```
- If it is not a fast-forward: `error` (do not merge).
- Run the verify command on main. If it fails, do not reset main (a human does that): `test-failed`.
  The loop writes no request, so nothing is deployed, and the next start of the loop stops at its own verification.

### 5. Report
- Write `.deploy/cycle.json` with status `ready` and `sha` = `git rev-parse main`.
- End with a short summary: what you did, the assumptions you made, what you added to `docs/manual-checks.md`.
