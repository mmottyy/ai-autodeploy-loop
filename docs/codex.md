# Run the loop with OpenAI Codex CLI on Docker

[日本語](codex.ja.md)

Codex edits and tests one item in a fresh `codex exec` session. The development container's shell selects the item, stages and scans changes, commits them, fast-forwards the target branch, and verifies it again. The shared loop verifies the reported SHA before creating a deploy request. The host performs the final checks, push and deployment through the [existing host setup](install-host.md).

## Phase 1 · Build and check the isolated trial container

Use Oracle Linux 8/9 on OCI Ampere with Docker Engine and Docker Compose v2. On the trial host, check the runtime already installed. For a new VM, follow the official installation guide. The example assigns one CPU, 2 GiB of memory and 256 processes to the development service. Allow room for the host build and deployment. Keep the production service in its own Compose project. [Docker on Oracle Linux](https://docs.docker.com/engine/install/oraclelinux/) · [Compose service settings](https://docs.docker.com/reference/compose-file/services/)

```sh
uname -m                      # aarch64
docker version
docker compose version
git --version                 # 2.39+ for the host deployment script
```

Set up a disposable standalone clone of the target app. Substitute your reviewed ai-autodeploy-loop checkout and app source. Keep production watchers and credentials outside the trial.

```sh
LOOP_SOURCE="$HOME/ai-autodeploy-loop"
export APP_WORKSPACE="$HOME/myapp-codex-trial"
export CODEX_STATE="$HOME/.local/share/myapp-codex-trial"
export DEV_UID="$(id -u)" DEV_GID="$(id -g)"
TRIAL_DIR="$(mktemp -d "$HOME/codex-compose.XXXXXX")"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name Autoloop
git config --local user.email autoloop@example.invalid
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-cycle.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-supervise.py" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
cp -n "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
printf '\n/.deploy/\n' >> .gitignore
install -d -m 700 "$CODEX_STATE" "$CODEX_STATE/.codex"
install -m 600 "$LOOP_SOURCE/examples/codex/config.toml.example" "$CODEX_STATE/.codex/config.toml"
```

Review the app's `AGENTS.md`, backlog and verify command. Add build and test commands plus a history scan to `.autoloop/verify.sh`. Put a harmless task under `## Next` in `BACKLOG.md`, then commit the setup in the trial clone. Bake app dependencies into the image and make them readable by the sandbox.

Create `Dockerfile` and `compose.yaml` under `$TRIAL_DIR`. The state and workspace mounts need to be writable by the container UID. The example uses the host UID and GID. With a remapped or rootless Docker daemon, check the actual mapping before using a bind mount. Keep SELinux enabled.

```dockerfile
FROM ghcr.io/gitleaks/gitleaks:v8.30.1 AS gitleaks
FROM docker.io/library/node:24-bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git jq bubblewrap python3 util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global @openai/codex@0.177.4
COPY --from=gitleaks /usr/bin/gitleaks /usr/local/bin/gitleaks
WORKDIR /workspace
```

```yaml
services:
  codex-dev:
    build: .
    user: "${DEV_UID}:${DEV_GID}"
    init: true
    command: ["sleep", "infinity"]
    working_dir: /workspace
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    cpus: 1.0
    mem_limit: 2g
    pids_limit: 256
    environment:
      HOME: /home/codex
      CODEX_HOME: /home/codex/.codex
    volumes:
      - "${APP_WORKSPACE}:/workspace:Z"
      - "${CODEX_STATE}:/home/codex:Z"
```

```sh
cd "$TRIAL_DIR"
docker compose build codex-dev
docker compose up -d codex-dev
docker compose exec -T codex-dev codex --version
docker compose exec -T codex-dev sh -ec '
  mkdir -p .deploy
  TMPDIR=$(mktemp -d)
  export TMPDIR
  trap '\''rm -rf -- "$TMPDIR"'\'' EXIT
  sh .autoloop/codex-cycle.sh --preflight
'
docker compose exec codex-dev sh -c 'umask 077; codex login --device-auth'
docker compose exec -T codex-dev codex login status
```

**Pass** when the service runs as the intended non-root account, the preflight exits zero, and login status reports ChatGPT. Device-code login requires account or workspace permission. Use a private interactive terminal for the one-time code. **Stop** if Docker or the kernel prevents sandbox startup or any isolation check fails. **Recover** by checking ownership, mount labels and runtime compatibility, then rerun the probe with all security controls in place. Only the CLI itself needs network access to ChatGPT. Keep the Docker socket, host home, SSH agent and keys, GitHub credentials, cloud credentials, and production files outside the container. [Docker seccomp](https://docs.docker.com/engine/security/seccomp/) · [Headless ChatGPT sign-in](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)

## Phase 2 · One cycle with no host watcher

```sh
docker compose exec -T -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  codex-dev sh .autoloop/autoloop.sh
jq '{status,sha,summary}' "$APP_WORKSPACE/.deploy/cycle.json"
git -C "$APP_WORKSPACE" log -2 --oneline
cat "$APP_WORKSPACE/.deploy/request"
```

**Pass** when only the selected item is completed, the implementation and backlog commits pass the staged secret scan, the branch moves by fast-forward, and `cycle.json`, `request` and HEAD agree on the SHA. With a disabled watcher the expected stop is a result timeout and exit 1. **Stop** on a policy change, invalid report, failed test, or SHA mismatch. **Recover** by reviewing the feature branch and report. If final tests failed after the fast-forward, review or revert the changes on the target branch before restarting. The loop preserves requests for the operator to reconcile.

## Phase 3 · Five and ten cycles, then a restart

Run the following simulated receiver only in the disposable clone, in a separate terminal. It acknowledges the SHA only when it matches the local `main`. It performs no push or deployment.

```sh
cd "$APP_WORKSPACE"
while sleep 1; do
  [ -f .deploy/request ] && [ ! -L .deploy/request ] || continue
  sha=$(cat .deploy/request) || continue
  [ "$sha" = "$(git rev-parse --verify main)" ] || break
  [ ! -e ".deploy/result-$sha" ] || continue
  result_tmp=$(mktemp .deploy/.trial-result.XXXXXX) || break
  printf '{"status":"ok","sha":"%s"}\n' "$sha" >"$result_tmp"
  mv -T -- "$result_tmp" ".deploy/result-$sha"
done
```

Use fresh trial clones for the 5-cycle and 10-cycle runs, or reconcile and archive the previous request manually after confirming its result. Supply at least the corresponding number of harmless tasks.

```sh
docker compose exec -T -e MAX_CYCLES=5 codex-dev sh .autoloop/autoloop.sh
# In the separate 10-item trial
docker compose exec -T -e MAX_CYCLES=10 codex-dev sh .autoloop/autoloop.sh
```

**Pass** when each item has its own SHA and one matching result, a second loop on the same workspace stops on the lock, and an interrupted trial with a pending request stops before starting Codex on restart. To exercise interruption, stop only the disposable service while an agent runs, or stop its simulated receiver while it waits. Restart that service and run the one-cycle command again. **Stop** if a request is overwritten, a previous response is accepted on restart, or a runner remains active after its execution timeout. **Recover** by checking the pending SHA and its result. Preserve files with unresolved or failed results while an operator investigates. Once the outcome is known, archive them explicitly and inspect the branch and worktree before resuming.

## Phase 4 · Authorized 24-hour trial and deployment rehearsal

Run this phase only after explicit approval, using a distinct test project and an account with enough allowance. Provide enough harmless work and run the simulated receiver or a separately configured test host. Start the test in tmux and use a private log. A separate Compose run keeps the time limit inside the trial container.

```sh
tmux new -s codex-soak
```

```sh
umask 077
docker compose run --rm --no-deps -T -e MAX_CYCLES=1000 codex-dev \
  timeout --kill-after=20s 24h sh .autoloop/autoloop.sh >>"$TRIAL_DIR/soak.log" 2>&1
```

```sh
docker stats --no-stream
docker system df
df -h "$APP_WORKSPACE" "$CODEX_STATE"
tail -f "$TRIAL_DIR/soak.log"
```

**Pass** when the loop reaches the agreed duration with bounded memory, CPU and disk use, or stops safely at a deliberately exercised allowance or timeout limit. Record any early exit as a partial soak. Exercise deployment separately with an isolated bare repository, a file-based trial remote, a disposable deployment target and the reviewed host script. Start with `autodeploy.sh codex-trial --dry-run`. Confirm only the trial target is selected before exercising the regular `autodeploy.sh codex-trial` request path. Remove the simulated receiver from that test. **Stop** on verification errors, OOM, low disk space, quota exhaustion or a recovery failure. **Recover** by checking logs and request state, restoring resources or allowance, and repeating from a clean trial checkpoint. The repository has no database migration workflow.

## Settings, safeguards and stopping

- `AUTOLOOP_CODEX_TIMEOUT` defaults to 900 seconds and accepts a positive integer. GNU `timeout` sends TERM and escalates after five seconds. A Linux child subreaper cleans up separate process groups and sessions before the control shell proceeds. The supervisor requires Python 3, GNU `timeout`, and a readable Linux procfs. `flock` holds `.deploy/.codex-loop.lock` across verification, agent execution, Git operations and the result wait. Keep that inode in place. `MAX_CYCLES`, `RESULT_TIMEOUT`, and `POLL` govern the loop. There is no automatic retry or API-key fallback. Inspect the recorded status, login and allowance after failures. [Linux child subreaper](https://man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html)
- A restart with any existing request stops before verification. The running loop only accepts a fresh, matching-SHA result for its own request. It archives its acknowledged request when beginning another cycle. Agent, login and test output stays out of the loop log. Use `jq -r '.summary' .deploy/cycle.json` privately and check the host journal for deployment. Rotate operational logs.
- With optional acceptance disabled, the protected verify command, the policy and Git state checks, and failed staged gitleaks scans can stop the local fast-forward. Verification after fast-forward and the shared loop can withhold deployment. To add independent acceptance assertions, enable `AUTOLOOP_CODEX_ACCEPTANCE=yes`, track `.autoloop/acceptance.sh` and put trusted helpers and expected data under `.autoloop/`. List any other repository-local harness inputs in `AUTOLOOP_CODEX_ACCEPTANCE_DEPS` as space-separated canonical paths. These inputs must match committed content and contain no untracked files, symlinks or hardlinks. Use app code only as the subject under test. Keep the test oracle and runner out of app code. The shell cannot infer undeclared dependencies of an arbitrary test. Acceptance runs offline with a read-only workspace. Write temporary data to `TMPDIR`.
- Keep `CODEX_HOME` outside the checkout in a per-project private directory, with the auth cache and logs private. The loop pins its profile, treats the project config as untrusted, and checks isolation before using the model. Keep custom verification scripts and policy inputs in watched paths. The guard can miss a change restored between checks. Keep the host allowlist, history secret scan and offline production build tests. [Codex permissions](https://learn.chatgpt.com/docs/permissions)
- For unattended operation, run the loop inside tmux and append its output to a private log. `Ctrl-b d` detaches. `docker compose stop codex-dev` stops the isolated trial service. For live systems, disable the host watcher and timer before responding to pending deployment requests. Check for a running host deployment. Use the app's previous known-good image for immediate rollback and a reviewed revert for a durable rollback. The sample deploy command attempts to restore the previous image; investigate any failure to recover.
- To switch agents, stop the loop, review the request, and use the Claude development image, separate state, [Claude skill](../examples/claude-code/autocycle.md) and [Claude config](../container/config.example). Both variants use `AUTOLOOP_CYCLE_CMD`. To return to Codex, install the current Codex scripts and templates together and run preflight before one trial cycle.

`make test` runs stubs and local Git fixtures. `make lint` runs ShellCheck. `sh tests/test-codex-offline.sh` uses the installed Codex CLI and gitleaks with synthetic credentials and no model invocation. For an npm installation outside system paths, set `CODEX_TEST_RUNTIME_DIR` to just the installed Codex runtime directory. Authenticated agent runs, Docker the trial host integration and the soak require separate validation.
