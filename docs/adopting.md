# Adopting it in a project

What is generic (this repository) and what each project writes itself.

## Generic: copy or install as is

| File | Where it goes |
|---|---|
| `host/bin/autodeploy.sh` | the host's `~/bin/autodeploy.sh` (one copy for all projects) |
| `host/systemd/autodeploy@.path` `.service` `.timer` | the host's `~/.config/systemd/user/` |
| `container/autoloop.sh` | your repository (for example `scripts/autoloop.sh`), or a checkout of this repository |
| `examples/claude-code/autocycle.md` | `.claude/skills/autocycle/SKILL.md`, adapted |
| `container/codex-cycle.sh`, `examples/codex/` | the [Codex setup](codex.md) installs these when using Codex |
| `examples/qa/qa-screenshot.js` | optional; adapt the constants (port, start command) |
| `examples/docker/test-dockerignore.sh` | optional; run it in your tests |

Do not put project values into the generic files. Change them here and copy them again.

## Project-specific: write these

| What | Notes |
|---|---|
| host config `~/.config/autodeploy/<name>.conf` | from `host/config/example.conf`. Lives only on the host. You may keep a copy in the repository for documentation, but the host never reads it |
| `.autoloop/config` | from `container/config.example`: the cycle command, the verify command, the guard lists |
| `.autoloop/verify.sh` | build, tests and `gitleaks git --redact .`; exit 0 = pass. Keep it inside a watched path |
| deploy command (default `deploy/deploy.sh`) | follows the contract below. `examples/docker/deploy.sh` is a starting point |
| production build | runs the tests (see `examples/docker/Dockerfile`), with an allowlist `.dockerignore` |
| `.gitignore` | add `.deploy/` |
| agent settings | allow the verify commands; deny docker, `git push`, and writes to `.deploy/` and `.autoloop/`. A human writes these; the agent never changes its own permissions. Shell commands can still write anywhere, so the real defenses are the guard and the host |
| instruction file (`AGENTS.md`, `CLAUDE.md`, ...) | the auto-deploy allowlist (a copy of ALLOW/DENY/URL_CHECK_PATHS), and "never change the watched files during a cycle" |
| `BACKLOG.md` | the items the cycle picks from |
| `docs/manual-checks.md` | where the cycle collects checks only a human can do |

## The deploy command contract

- Run inside the production clone (`PROD`) as `DEPLOY_CMD <SHA>`. The SHA has already been pushed to `REMOTE/BRANCH`.
- Exit 0 only when the new version is running and healthy. Otherwise roll back to the previous version, then
  exit non-zero (`autodeploy.sh` does not know how to roll back).
- Finish within 15 minutes (`TimeoutStartSec`). On SIGTERM, roll back, then exit.
- stdout and stderr go to journald. Never print secrets.
- `autodeploy.sh` runs the deploy command of the commit that is currently in production. If the command updates the
  checkout (the example merges the SHA), a changed deploy command takes effect from the next deploy on.

## The verify command contract

- Run from the repository root with stdin `/dev/null`: before the first cycle, after every cycle, and by the cycle
  itself after merging. Exit 0 = everything passed.
- Must include a secret scan of the committed history (`gitleaks git --redact .`).
- Cannot be changed during a cycle (it is watched). A human changes it.

## Choosing ALLOW and DENY

- Start small: application sources, tests, docs. Leave out build files (`Dockerfile`, compose files,
  `.dockerignore`), CI, dependency manifests, deploy scripts, agent settings and instructions, and anything the
  production build reads that is not application code.
- Patterns: `dir/` matches everything below it; a pattern without `/` (`*_test.go`) matches the repository root only;
  a pattern with `/` (`web/*.js`) is matched against the whole path.
- Put the core of your defenses in DENY even if it sits inside an allowed directory: the code that sets security
  headers (CSP), authentication, the code that decides what leaves the device — **and the code that calls them**
  (if `main.go` installs the CSP middleware and `main.go` is in ALLOW, the CSP can be switched off without review).
- In DENY, a pattern without `/` matches that file name at any depth; in ALLOW it matches the repository root only.
- Test code in ALLOW (`*_test.go`, `test/`) is agent-written code that runs during the production build. Keep every
  `RUN` in the Dockerfile at `--network=none`.
- Every commit since the last deploy is checked (not only the end result). Merge commits, symbolic links and
  submodules always need a human, so let the cycle merge with `--ff-only` from a linear feature branch.
- Set `URL_CHECK_PATHS` to where a new external URL would mean new outgoing traffic (for a web app, the files you serve).

## Several projects on one host

- Start each loop with `./run.sh --project <name>` instead of switching environment variables ([README](../README.md#several-projects---project)).
  Use the same name for the project file and the deploy service.
- Locks and attempt counters are per project (`~/.local/state/autodeploy/<name>/`). Builds share CPU, memory and
  docker's disk, so on a small host do not run several loops at once.
- `MIN_FREE_KB` is per project, but docker's disk is shared; use similar values everywhere.
- The default `PRUNE_CMD` prunes the whole host's build cache (older than 72 h).
