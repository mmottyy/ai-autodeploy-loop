# Run Claude Code through the Codex-style wrapper

[日本語](claude.ja.md)

Claude Code can run through the same cycle script as Codex (`container/codex-cycle.sh`). The script, not the agent, selects the first unchecked item under `Next`, creates the `feat/` branch, stages and scans the changes, commits them, marks the item in `BACKLOG.md`, fast-forwards the target branch, verifies it again and writes `.deploy/cycle.json`. Claude Code only edits the working tree and answers with one JSON object such as `{"status":"ready"}`. The loop and the host stay unchanged.

This replaces the older skill mode (`examples/claude-code/autocycle.md`), where Claude Code itself ran Git, edited `BACKLOG.md` and wrote `cycle.json`. The skill mode still works and is kept for existing installations. New installations should use the wrapper.

## Setup

1. Use the hardened Docker development container from [docs/codex.md](codex.md) (non-root UID, `cap_drop: [ALL]`, `no-new-privileges`, default seccomp, no Docker socket, no host home, no Git or cloud credentials). Install the Claude Code CLI in the image (for example `npm install --global @anthropic-ai/claude-code@<pinned version>`) next to git, jq, python3, util-linux and gitleaks.
2. Mount a private directory as the entire container HOME. Keep `<STATE>/.claude/` and `<STATE>/.claude.json` together outside the workspace. Sign in once inside the isolated container with your Claude subscription. The loop clears `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`.
3. Copy these into the project:
   - `container/config.claude.example` → `.autoloop/config`
   - `container/codex-cycle.sh`, `container/codex-supervise.py` → `.autoloop/`
   - `examples/codex/autocycle.md` → `.autoloop/autocycle.md` (the prompt is agent-neutral)
   - `examples/codex/AGENTS.md` → `AGENTS.md`, with your reviewed copy of the host's ALLOW/DENY/URL_CHECK_PATHS
4. Start the loop as usual: `sh .autoloop/autoloop.sh` (copy of `container/autoloop.sh`).
5. To start it from the host, register the workspace, state directory and image ID under `claude` in `~/.config/autoloop/projects/<name>.json`, then run `./run.sh --project <name> --agent claude --check` and the same command without `--check`. The state must not be shared with Codex. If the workspace is shared, switching agents needs a reviewed deploy of the changed `.autoloop/config`. See [Several projects](../README.md#several-projects---project).

## How Claude Code is started

```
claude -p --output-format json --dangerously-skip-permissions --strict-mcp-config \
  --setting-sources user --no-session-persistence
```

- It runs only after the same Docker isolation check as Codex (`AUTOLOOP_CODEX_ISOLATION=docker`, container marker, non-root, no capabilities, `no-new-privileges`, seccomp). Claude Code's own permission prompts are off, as Codex's sandbox is in V1: the container is the boundary.
- The environment is cleared (`env -i`) except `PATH`, `HOME`, `TMPDIR`, `LANG` and the auto-memory switch. The run is bounded by `AUTOLOOP_CODEX_TIMEOUT` (default 900 seconds) under `codex-supervise.py`, which also reaps leftover processes.
- No MCP servers, no project or local settings, no saved session, no auto memory (`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`). Before each run the preflight stops if the user or managed settings define `hooks`, an `env` block, enabled plugins, or any setting that runs a command (`apiKeyHelper`, `gcpAuthRefresh`, `statusLine` and the others in the [settings reference](https://code.claude.com/docs/en/settings-reference)). Settings with similar names that a later version may add are refused too.
- The wrapper watches Claude Code's policy inputs: `~/.claude/settings*.json`, `~/.claude/CLAUDE.md`, `agents`, `skills`, `commands`, `output-styles`, `rules`, `/etc/claude-code`, and any `CLAUDE.md`, `CLAUDE.local.md`, `.mcp.json` or `.claude/` in the workspace. A change stops the cycle before anything is committed.
- Commits are named after the backlog item (`feat: <item>`, `docs: mark backlog item complete: <item>`). If Claude Code stops or tests fail before the fast-forward, partial work is committed on the feature branch as `wip: <status>: <item>` after the secret scan, and the workspace returns to the target branch, as in the skill mode.
- Only the final message is used. Markdown code fences around the JSON are removed; any other text makes the report invalid and the cycle stops.

## Status

Covered by `tests/test-claude.sh` with a stub CLI (no network, no real model). A run with the real Claude Code CLI in the trial container has not been recorded yet; do one on a disposable clone before switching a production loop.
