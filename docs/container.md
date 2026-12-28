# The loop in the dev container

`container/autoloop.sh` runs one cycle at a time, each in a fresh process (for Claude Code, a fresh `claude -p`
context), checks the result itself, and hands the SHA to the host. It does not know what a cycle does.

## The dev container

The container is where the agent works. Treat it as untrusted.

- Give it **no docker socket and no git credentials**. It commits and fast-forwards `main`; the host pushes and deploys.
- Bind-mount the workspace from the host (`~/myapp` on the host). The only interface with the host is `.deploy/`.
- Do not publish ports beyond what you need for previews (bind them to `127.0.0.1` on the host).
- Persist only the agent's own state (for example `~/.claude`) in a volume. Note that a shared `~/.claude` volume
  is shared by every project using it: the loop's guard will stop when another project changes its settings
  (the safe direction).
- Install `gitleaks` (pinned) so the verify script can scan the history. Use `gitleaks git`, not `gitleaks dir`
  (which reads everything in the working directory, including `.env`).
- Limit memory and CPU if production runs on the same host.

## Running it

The simplest way is `./run.sh` on the host, which creates and removes an isolated container for you
([README](../README.md#start-a-guarded-loop-from-the-host)). To run the loop in a container you manage:

```
tmux new -s autoloop
container/autoloop.sh                  # up to 5 cycles by default
MAX_CYCLES=1 container/autoloop.sh     # one cycle
```

Copy `container/autoloop.sh` into your project (or call it from a checkout of this repository) and put the config
in `.autoloop/config` (see `container/config.example`). Run it from anywhere in the repository; it changes to the
repository root.

## One cycle

1. Before the first cycle: record the hashes of the watched files, check that you are on `main`, run
   `AUTOLOOP_VERIFY_CMD` once (a broken `main` stops the loop before the agent runs).
2. Check the watched files, `MAX_CYCLES`, the branch, and a clean working tree.
3. Remove `.deploy/cycle.json` and run `AUTOLOOP_CYCLE_CMD` with stdin from `/dev/null`.
4. Check the watched files again. Read `.deploy/cycle.json`:
   `ready` goes on; `no-work` stops with exit 0; `usage-limited` stops with exit 75 (try again later); `test-failed`, `needs-dependency`, `needs-human`, `error`,
   or anything else stops with exit 1.
5. The `sha` must be 40 hex digits and the head of `main`; the tree must be clean and on `main`.
6. Run `AUTOLOOP_VERIFY_CMD` again in the loop (stdin `/dev/null`), then check the watched files again
   (the tests are agent-written code and could have changed them).
7. Write `.deploy/request` (temp file + `mv`) unless a result for that SHA already exists.
8. Wait for `.deploy/result-<SHA>` (up to `RESULT_TIMEOUT`). `ok` goes to the next cycle; anything else,
   or a timeout, stops.

### The cycle's contract

- It ends by writing `.deploy/cycle.json`:
  `{"status": "ready|no-work|usage-limited|test-failed|needs-dependency|needs-human|error", "sha": "<40 hex, ready only>", "item": "...", "summary": "...", "resets_at": "<UTC, YYYY-MM-DDTHH:MM:SSZ, optional, usage-limited only>"}`
- For `ready`, the work is merged into `main` (fast-forward) and committed; the working tree is clean.
- It **never** reads or writes `.deploy/request` or `.deploy/result-*`.
- It does not change any watched file.

The [Claude Code skill](../examples/claude-code/autocycle.md) and the [Codex cycle](codex.md) both follow this contract.

## The guard (watched files)

An agent can change its own permissions: settings files, instruction files, skills, the verify script, the loop.
The loop hashes these at start and compares before and after each cycle and after each verification.
Any difference stops the loop **before** a request is written.

- `AUTOLOOP_GUARD_FILES`: repository paths (files or directories). Missing paths are recorded as missing, so
  creating one (for example a `.claude/settings.local.json` that widens permissions) is a change too.
- `AUTOLOOP_GUARD_HOME_FILES`: paths under `$HOME` (the agent's user-level settings).
- `AUTOLOOP_GUARD_CLAUDE_JSON=yes`: the permission-related keys of `~/.claude.json` (MCP servers, allowed tools),
  ignoring counters that change on every start.
- `AUTOLOOP_GUARD_CODEX=yes`: enable the additional Codex policy checks against the effective `CODEX_HOME`,
  project instructions, settings and skills. See the [Codex guide](codex.md) for the watched paths and log behavior.
- Always, whatever the lists say: the config file itself and `autoloop.sh` itself.

The loop reads its config once, at start, and runs from a function body that the shell has fully read, so edits to
the config or to the script never take effect in a running loop; they stop it.

List everything that grants permissions or judges the agent's work: the verify script, pre-approved scripts such as
`examples/qa/qa-screenshot.js`, deploy files, CI files. Changing them is a human's job; restart the loop afterwards.

## Limits

- The agent runs as the same user as the loop. It can write `.deploy/request` itself, or forge `.deploy/result-*`
  to make the loop continue. The host still applies every check to a forged request; the loop's verification is
  skipped, which is why the production build must run the tests. Watch the host journal as well as the loop.
- The guard notices changes to files; it cannot notice what the agent does with permissions it already has.
  Keep the agent's permissions narrow.

## Things only a human can check

Acceptance criteria that need a real device or a manual flow cannot be checked unattended. Have the cycle append
them to a file such as `docs/manual-checks.md`, and go through it from time to time.
