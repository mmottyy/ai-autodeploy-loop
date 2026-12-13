# Run the loop with OpenAI Codex CLI on Docker

[日本語](codex.ja.md)

Codex edits and tests one item in a fresh `codex exec` session. The development container's shell selects the item, stages and scans changes, commits them, fast-forwards the target branch, and verifies it again. The shared loop verifies the reported SHA before creating a deploy request. The host performs the final checks, push and deployment through the [existing host setup](install-host.md).

## V1 isolation boundary

V1 relies on a dedicated Docker development container. Select this mode explicitly with `export AUTOLOOP_CODEX_ISOLATION=docker` in `.autoloop/config`. If the setting is absent or unrecognized, or an isolation check fails, the runner stops before launching a Codex session. The cycle uses `codex exec --dangerously-bypass-approvals-and-sandbox` to disable Codex's inner sandbox and approval prompts. The project's verification script runs in the same development container. Use Docker's default seccomp profile, a non-root UID, `cap_drop: [ALL]`, `no-new-privileges`, and host SELinux in Enforcing mode with Docker SELinux labeling. Mount only a dedicated workspace and a dedicated Codex state directory from the host. Keep the Docker socket, host home, SSH keys and agent, GitHub and cloud credentials, and production files outside the container. Run the Codex cycle only inside the development container. [Codex CLI options](https://learn.chatgpt.com/docs/developer-commands?surface=cli) · [Docker seccomp](https://docs.docker.com/engine/security/seccomp/) · [Docker SELinux mount labels](https://docs.docker.com/engine/storage/bind-mounts/#configure-the-selinux-label)

The inner sandbox design restricted tools and test code to selected workspace paths, hid auth state and deployment files, and restricted network access. In V1, Codex and tests run under the same UID as the loop and can read or change ChatGPT credentials in `CODEX_HOME`, `.git`, verification and control files, and `.deploy/`. They can also contact any destination reachable from the container. Residual risks include leaking credentials or source, tampering with verification, and forging a deploy request or result. File hashes, locking, secret scans and SHA checks catch operational errors and some changes. The shared UID can bypass those checks. The host's existing policy and pre-deploy checks still apply to forged requests. Use dedicated trial credentials and a disposable clone for validation. See the [V3 design notes](codex-v3.md) for deferred designs.

## Phase 1 · Build and check the isolated trial container

Use the Docker Engine and the Docker Compose plugin (`docker compose`) already installed on the trial host. Run these blocks in order in the same Bash session. Stop on an unexpected nonzero exit. Use a new trial directory and Compose project. The example assigns one CPU, 2 GiB of memory and 256 processes to the trial service. Before building, check available memory, free space on the workspace and Docker data filesystems, and the existing workload. Defer the build if it would contend with production or the Claude Code loop. Avoid global pruning, daemon restarts and changes to other services. [Docker on Oracle Linux](https://docs.docker.com/engine/install/oraclelinux/) · [Compose service settings](https://docs.docker.com/reference/compose-file/services/)

```sh
set -euo pipefail
umask 077
EVIDENCE=$(mktemp -d "$(realpath -e "$HOME")/codex-arm64-evidence.XXXXXX")
test "$(uname -m)" = aarch64
test "$(id -u)" -ne 0
docker version
docker compose version
docker buildx version
test "$(getenforce)" = Enforcing
git --version                  # 2.39+ for the host deployment script
{
  free -h
  df -h "$HOME"
  docker_root=$(docker info --format '{{.DockerRootDir}}')
  df -h "$docker_root" || printf 'Confirm Docker data filesystem headroom with the host operator.\n'
  docker system df
} 2>&1 | tee "$EVIDENCE/resources.log"
```

### Stage the exact revision

Set `REV` to the full SHA of the reviewed V1 commit. If the trial host already has the commit, archive it directly there from a reviewed checkout. This preserves the branch and worktree of that checkout. If the object is absent, create the same Git tar archive on a machine that has it, record its SHA-256, then transfer only the tar over SSH as `$TRIAL_DIR/source.tar`. Verify the transferred checksum before extraction. Git embeds the commit ID in the tar, so verify it in both cases. [git archive](https://git-scm.com/docs/git-archive) · [git get-tar-commit-id](https://git-scm.com/docs/git-get-tar-commit-id)

```sh
umask 077
REV='REPLACE_WITH_REVIEWED_COMMIT_SHA'
[[ "$REV" =~ ^[0-9a-f]{40}$ ]]
REVIEWED_REPO="$HOME/ai-autodeploy-loop"
TRIAL_DIR=$(mktemp -d "$(realpath -e "$HOME")/codex-arm64-trial.XXXXXX")
PROJECT="codex-arm64-$(basename "$TRIAL_DIR" | sed 's/.*\.//' | tr '[:upper:]' '[:lower:]')"
printf '%s\n%s\n' "$PROJECT" "$REV" >"$TRIAL_DIR/.trial-owner"
printf 'TRIAL_DIR=%s\nEVIDENCE=%s\n' "$TRIAL_DIR" "$EVIDENCE"

if git -C "$REVIEWED_REPO" cat-file -e "$REV^{commit}" 2>/dev/null; then
  git -C "$REVIEWED_REPO" archive --format=tar "$REV" >"$TRIAL_DIR/source.tar"
else
  printf 'Archive the exact revision elsewhere, transfer and verify it at %s/source.tar\n' "$TRIAL_DIR"
fi
```
Only if the trial host lacks the commit, run this on a machine that has it. Replace `trial-user@trial-host.example.invalid` and `TRIAL_ON_HOST` with your SSH destination and the absolute path printed above. On the trial host, run `sha256sum -c source.tar.sha256` in the trial directory and proceed once it passes.

```sh
(
  set -eu
  REV='REPLACE_WITH_REVIEWED_COMMIT_SHA'
  TRIAL_ON_HOST='/home/trial-user/codex-arm64-trial.XXXXXX'
  transfer=$(mktemp -d)
  trap 'rm -f -- "$transfer/source.tar" "$transfer/source.tar.sha256"; rmdir -- "$transfer"' EXIT
  git archive --format=tar "$REV" >"$transfer/source.tar"
  (cd "$transfer" && sha256sum source.tar >source.tar.sha256)
  scp "$transfer/source.tar" "$transfer/source.tar.sha256" "trial-user@trial-host.example.invalid:$TRIAL_ON_HOST/"
)
```


### Prepare the app and pin the development image

Use a disposable standalone clone of a reviewed app, with no host deployment watcher. Review its `AGENTS.md`, configure the build, tests and history scan in `.autoloop/verify.sh`, and add one harmless task under `## Next` in `BACKLOG.md`. Commit the setup in the trial clone. Install any app dependencies in the image.

```sh
if [ -f "$TRIAL_DIR/source.tar.sha256" ]; then
  (cd "$TRIAL_DIR" && sha256sum -c source.tar.sha256)
fi
test "$(git get-tar-commit-id <"$TRIAL_DIR/source.tar")" = "$REV"
sha256sum "$TRIAL_DIR/source.tar" >"$EVIDENCE/source.sha256"
printf '%s\n' "$REV" >"$EVIDENCE/source.commit"
mkdir "$TRIAL_DIR/source" "$TRIAL_DIR/build"
tar -xf "$TRIAL_DIR/source.tar" -C "$TRIAL_DIR/source"
LOOP_SOURCE="$TRIAL_DIR/source"

export APP_WORKSPACE="$TRIAL_DIR/app" CODEX_STATE="$TRIAL_DIR/state"
export DEV_UID="$(id -u)" DEV_GID="$(id -g)"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name Autoloop
git config --local user.email autoloop@example.invalid
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" "$LOOP_SOURCE/container/codex-cycle.sh" \
  "$LOOP_SOURCE/container/codex-supervise.py" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
test -e AGENTS.md || cp "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
printf '\n/.deploy/\n' >> .gitignore
install -d -m 700 "$CODEX_STATE" "$CODEX_STATE/.codex"
install -m 600 "$LOOP_SOURCE/examples/codex/config.toml.example" "$CODEX_STATE/.codex/config.toml"

dc() {
  docker compose -p "$PROJECT" -f "$TRIAL_DIR/compose.yaml" "$@"
}
```

Resolve both reviewed base tags to digests and inspect the manifests. Confirm each supports `linux/arm64` before proceeding. Keep the image references, npm version and integrity value, and resulting development image ID as evidence. Reuse the recorded digests to repeat this build. The example still resolves Debian packages from the configured repositories. The build context contains just the dedicated build files. Keep the app, Codex credentials and evidence outside that context. [Docker manifest inspection](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/) · [npm view](https://docs.npmjs.com/cli/v11/commands/npm-view/)

```sh
pin_image() {
  local tag=$1 manifest=$2 digest
  docker buildx imagetools inspect "$tag" >"$manifest" || return 1
  digest=$(awk '$1 == "Digest:" && !seen++ { print $2 }' "$manifest")
  [[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
  docker buildx imagetools inspect "$tag@$digest" >"$manifest" || return 1
  grep -Eq 'Platform:[[:blank:]]+linux/arm64([/[:blank:]]|$)' "$manifest" || return 1
  printf '%s@%s\n' "$tag" "$digest"
}
NODE_IMAGE=$(pin_image docker.io/library/node:24-bookworm-slim "$EVIDENCE/node-manifest.txt")
GITLEAKS_IMAGE=$(pin_image ghcr.io/gitleaks/gitleaks:v8.30.1 "$EVIDENCE/gitleaks-manifest.txt")
export NODE_IMAGE GITLEAKS_IMAGE
printf '%s\n' "$NODE_IMAGE" "$GITLEAKS_IMAGE" >"$EVIDENCE/base-images.txt"
```

Copy the supplied Containerfile into the dedicated build context and create `$TRIAL_DIR/compose.yaml`. The example uses the host UID and GID. If Docker remaps UIDs, verify writable ownership of the two dedicated mounts in the container. Keep SELinux enabled.

```sh
cp "$LOOP_SOURCE/examples/codex/Containerfile" "$TRIAL_DIR/build/Dockerfile"
```

```yaml
services:
  codex-dev:
    platform: linux/arm64
    build:
      context: ./build
      args:
        NODE_IMAGE: "${NODE_IMAGE:?set NODE_IMAGE}"
        GITLEAKS_IMAGE: "${GITLEAKS_IMAGE:?set GITLEAKS_IMAGE}"
    user: "${DEV_UID:?set DEV_UID}:${DEV_GID:?set DEV_GID}"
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
      - "${APP_WORKSPACE:?set APP_WORKSPACE}:/workspace:Z"
      - "${CODEX_STATE:?set CODEX_STATE}:/home/codex:Z"
```

```sh
dc config >"$EVIDENCE/compose.resolved.yaml"
dc --progress plain build codex-dev 2>&1 | tee "$EVIDENCE/build.log"
dc up -d --no-deps codex-dev
cid=$(dc ps -q codex-dev)
test -n "$cid"
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' \
  "$(docker inspect --format '{{.Image}}' "$cid")" >"$EVIDENCE/image-id.txt"
dc exec -T codex-dev cat /usr/local/share/codex-npm.json >"$EVIDENCE/codex-npm.json"
dc exec -T codex-dev sh -ec '
  test "$(id -u)" -ne 0
  test -w /workspace
  test -w "$CODEX_HOME"
  codex --version
' | tee "$EVIDENCE/codex-version.txt"
grep -qx 'codex-cli 0.177.4' "$EVIDENCE/codex-version.txt"
```

### Check Docker isolation and CLI settings before signing in

Check Docker SELinux support, the container labels, the default seccomp profile and its active filter, the capability sets and `no-new-privileges`. The runner's `--preflight` checks the explicit mode, the Docker `/.dockerenv` marker, and the process UID, capabilities, `no-new-privileges` and seccomp filter before checking CLI and timeout supervisor prerequisites, MCP configuration and local execution rules. The host commands verify the default seccomp profile and SELinux Enforcing. If any check fails, stop before login and inspect the private `preflight.log`. Inspect ownership and labels on the dedicated mounts while keeping Docker and host protections in force.

```sh
{
  getenforce
  test "$(getenforce)" = Enforcing
  docker_security=$(docker info --format '{{json .SecurityOptions}}')
  printf '%s\n' "$docker_security" | jq -e '
    index("name=selinux") != null and index("name=seccomp,profile=builtin") != null'
  docker inspect --format '{{json .HostConfig.SecurityOpt}}' "$cid" |
    jq -e '. == ["no-new-privileges:true"]'
  test -n "$(docker inspect --format '{{.ProcessLabel}}' "$cid")"
  test -n "$(docker inspect --format '{{.MountLabel}}' "$cid")"
  dc exec -T codex-dev sh -ec '
    grep -E "^(Uid|Cap(Prm|Eff|Bnd)|NoNewPrivs|Seccomp):" /proc/self/status
    . ./.autoloop/config
    sh .autoloop/codex-cycle.sh --preflight
  '
} >"$EVIDENCE/preflight.log" 2>&1
cat "$EVIDENCE/preflight.log"
```

Enable device-code authentication for the ChatGPT account or workspace and sign in from a private interactive terminal. Keep login output and the one-time code out of evidence files. Proceed once `codex login status` reports ChatGPT sign-in. [Headless ChatGPT sign-in](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)

```sh
dc exec codex-dev sh -c 'umask 077; codex login --device-auth'
dc exec -T codex-dev codex login status
```

## Phase 2 · One cycle with no host watcher

```sh
test -z "$(git -C "$APP_WORKSPACE" remote)"
baseline=$(git -C "$APP_WORKSPACE" rev-parse HEAD)
printf '%s\n' "$baseline" >"$EVIDENCE/app-baseline.txt"
cycle_rc=0
dc exec -T -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  codex-dev sh .autoloop/autoloop.sh >"$EVIDENCE/single-cycle.log" 2>&1 || cycle_rc=$?
printf '%s\n' "$cycle_rc" >"$EVIDENCE/single-cycle.exit"
tail -n 25 "$EVIDENCE/single-cycle.log"
dc exec -T codex-dev jq '{status,sha,summary}' .deploy/cycle.json
git -C "$APP_WORKSPACE" log -2 --oneline
cat "$APP_WORKSPACE/.deploy/request"
head_sha=$(git -C "$APP_WORKSPACE" rev-parse HEAD)
test "$cycle_rc" -eq 1
test "$(cat "$APP_WORKSPACE/.deploy/request")" = "$head_sha"
test ! -e "$APP_WORKSPACE/.deploy/result-$head_sha"
grep -Fq "requested a deploy of $head_sha" "$EVIDENCE/single-cycle.log"
grep -Fq 'no deploy result within 10s' "$EVIDENCE/single-cycle.log"
dc exec -T codex-dev jq -e --arg sha "$head_sha" '.status == "ready" and .sha == $sha' .deploy/cycle.json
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
dc exec -T -e MAX_CYCLES=5 codex-dev sh .autoloop/autoloop.sh
# In the separate 10-item trial
dc exec -T -e MAX_CYCLES=10 codex-dev sh .autoloop/autoloop.sh
```

**Pass** when each item has its own SHA and one matching result, a second loop on the same workspace stops on the lock, and an interrupted trial with a pending request stops before starting Codex on restart. To exercise interruption, stop only the disposable service while an agent runs, or stop its simulated receiver while it waits. Restart that service and run the one-cycle command again. **Stop** if a request is overwritten, a previous response is accepted on restart, or a runner remains active after its execution timeout. **Recover** by checking the pending SHA and its result. Preserve files with unresolved or failed results while an operator investigates. Once the outcome is known, archive them explicitly and inspect the branch and worktree before resuming.

## Phase 4 · Authorized 24-hour trial and deployment rehearsal

Run this phase only after explicit approval, using a distinct test project and an account with enough allowance. Provide enough harmless work and run the simulated receiver or a separately configured test host. Use the tmux shell where you set up the Phase 1 variables and `dc` function, and keep the log private. Run the timeout inside the existing trial container.

```sh
umask 077
dc exec -T -e MAX_CYCLES=1000 codex-dev \
  timeout --kill-after=20s 24h sh .autoloop/autoloop.sh >>"$EVIDENCE/soak.log" 2>&1
```

```sh
docker stats --no-stream
docker system df
df -h "$APP_WORKSPACE" "$CODEX_STATE"
tail -f "$EVIDENCE/soak.log"
```

**Pass** when the loop reaches the agreed duration with bounded memory, CPU and disk use, or stops safely at a deliberately exercised allowance or timeout limit. Record any early exit as a partial soak. Exercise deployment separately with an isolated bare repository, a file-based trial remote, a disposable deployment target and the reviewed host script. Start with `autodeploy.sh codex-trial --dry-run`. Confirm only the trial target is selected before exercising the regular `autodeploy.sh codex-trial` request path. Remove the simulated receiver from that test. **Stop** on verification errors, OOM, low disk space, quota exhaustion or a recovery failure. **Recover** by checking logs and request state, restoring resources or allowance, and repeating from a clean trial checkpoint. The repository has no database migration workflow.

## Save evidence and retire the trial

After the cycle stops, review and retain the private evidence directory outside the trial tree. Save the commit and image identifiers, resource and preflight results, exit status, loop log and a projected cycle summary. The loop suppresses scanner output. Run this separate history scan to capture a fully redacted gitleaks log and its actual exit code. It supplements the staged scan already performed by the controller. A nonzero result fails the secret-scan gate. Secret values are masked, but paths, commit metadata and other diagnostic output still require private handling. Keep `CODEX_HOME`, login output, session files and the complete workspace out of evidence. If the cycle never produced a report, record that and continue with the logs that exist. [gitleaks 8.30.1](https://github.com/gitleaks/gitleaks/tree/v8.30.1)

```sh
if [ -f "$APP_WORKSPACE/.deploy/cycle.json" ] && [ ! -L "$APP_WORKSPACE/.deploy/cycle.json" ]; then
  dc exec -T codex-dev jq '{status, sha, summary}' .deploy/cycle.json \
    >"$EVIDENCE/cycle-summary.json"
else
  printf 'Cycle report unavailable\n' >"$EVIDENCE/cycle-summary.txt"
fi
git -C "$APP_WORKSPACE" rev-parse HEAD >"$EVIDENCE/app-head.txt"
git -C "$APP_WORKSPACE" status --porcelain >"$EVIDENCE/app-status.txt"
if [ -f "$APP_WORKSPACE/.deploy/request" ]; then
  cat "$APP_WORKSPACE/.deploy/request" >"$EVIDENCE/request.sha"
fi

scan_rc=0
dc exec -T codex-dev sh -ec '
  scan=$(mktemp -d)
  trap '\''rm -rf -- "$scan"'\'' EXIT
  printf "[extend]\nuseDefault = true\n" >"$scan/config.toml"
  gitleaks git --redact=100 --verbose --no-color --ignore-gitleaks-allow \
    --config "$scan/config.toml" --gitleaks-ignore-path "$scan" .
' >"$EVIDENCE/gitleaks.log" 2>&1 || scan_rc=$?
printf 'gitleaks exit=%s\n' "$scan_rc" | tee -a "$EVIDENCE/gitleaks.log"
```

The teardown paths below are for a trial created with this guide. For a trial created with an earlier layout, confirm the actual mounts and project before applying the same order.

Once the trial loop and any simulated receiver have stopped, verify the trial container's label and private credential mount. Log out inside that container before stopping it. If logout, status verification or auth-file removal checks fail, record that the credentials are unresolved and arrange appropriate revocation with the account owner. Avoid revoking unrelated sessions. Bring down only this trial project, without volume or image deletion flags. [Codex 0.177.4 logout implementation](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/cli/src/login.rs#L651-L746)

```sh
cid=$(dc ps -q codex-dev)
test -n "$cid"
test "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$cid")" = "$PROJECT"
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/codex"}}{{.Source}}{{end}}{{end}}' "$cid")" = "$CODEX_STATE"
dc exec -T codex-dev codex logout
login_rc=0
login_status=$(dc exec -T codex-dev codex login status 2>&1) || login_rc=$?
test "$login_rc" -eq 1
printf '%s\n' "$login_status" | grep -qx 'Not logged in'
test ! -e "$CODEX_STATE/.codex/auth.json"
test ! -L "$CODEX_STATE/.codex/auth.json"
printf 'Trial logout verified\n' >"$EVIDENCE/logout.txt"
dc stop codex-dev
dc down
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
```

After reviewing the evidence and confirming the trial containers are gone, explicitly confirm deletion of the disposable tree. Keep the separate evidence directory. Ordinary file deletion does not erase snapshots or backups. Do not include trial credentials in snapshots or backups. Use the storage administrator's retention and sanitization procedure if copies already exist.

```sh
(
  set -eu
  home_dir=$(realpath -e -- "$HOME")
  target=$(realpath -e -- "$TRIAL_DIR")
  test "$target" = "$TRIAL_DIR"
  test "$(dirname "$target")" = "$home_dir"
  case "$(basename "$target")" in codex-arm64-trial.*) ;; *) exit 1 ;; esac
  test "$APP_WORKSPACE" = "$target/app"
  test "$CODEX_STATE" = "$target/state"
  test "$(dirname "$(realpath -e -- "$EVIDENCE")")" = "$home_dir"
  case "$(basename "$EVIDENCE")" in codex-arm64-evidence.*) ;; *) exit 1 ;; esac
  printf '%s\n%s\n' "$PROJECT" "$REV" | cmp -s - "$target/.trial-owner"
  test -f "$EVIDENCE/logout.txt"
  remaining=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")
  test -z "$remaining"
  cd "$home_dir"
  printf 'Remove this trial only? %s [type yes] ' "$target"
  IFS= read -r answer
  test "$answer" = yes
  rm -rf --one-file-system -- "$target"
  test ! -e "$target"
)
```

## Settings, safeguards and stopping

- `AUTOLOOP_CODEX_TIMEOUT` defaults to 900 seconds and accepts a positive integer. GNU `timeout` sends TERM and escalates after five seconds. A Linux child subreaper cleans up separate process groups and sessions before the control shell proceeds. The supervisor requires Python 3, GNU `timeout`, and a readable Linux procfs. `flock` holds `.deploy/.codex-loop.lock` across verification, agent execution, Git operations and the result wait. Keep that inode in place. `MAX_CYCLES`, `RESULT_TIMEOUT`, and `POLL` govern the loop. There is no automatic retry or API-key fallback. Inspect the recorded status, login and allowance after failures. [Linux child subreaper](https://man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html)
- A restart with any existing request stops before verification. The running loop only accepts a fresh, matching-SHA result for its own request. It archives its acknowledged request when beginning another cycle. Agent, login and test output stays out of the loop log. Use `jq -r '.summary' .deploy/cycle.json` privately and check the host journal for deployment. Rotate operational logs.
- Use `.autoloop/verify.sh` for builds, tests and a history secret scan. Include helper scripts used by verification in the watched paths. When migrating from the inner sandbox setup, install the V1 `.autoloop/config` and `CODEX_HOME/config.toml` and remove old permission profiles and the `AUTOLOOP_CODEX_ACCEPTANCE*` settings. You can keep the existing auth cache in the same dedicated trial state directory.
- For unattended operation, run the loop inside tmux and append its output to a private log. `Ctrl-b d` detaches. `dc stop codex-dev` stops the isolated trial service. For live systems, disable the host watcher and timer before responding to pending deployment requests. Check for a running host deployment. Use the app's previous known-good image for immediate rollback and a reviewed revert for a durable rollback. The sample deploy command attempts to restore the previous image; investigate any failure to recover.
- To switch agents, stop the loop, review the request, and use the Claude development image, separate state, [Claude skill](../examples/claude-code/autocycle.md) and [Claude config](../container/config.example). Both variants use `AUTOLOOP_CYCLE_CMD`. To return to Codex, install the current Codex scripts and templates together and run preflight before one trial cycle.

`make test` runs stubs and local Git fixtures. `make lint` runs ShellCheck. `sh tests/test-codex-offline.sh` uses the installed Codex CLI and gitleaks with synthetic credentials and without model invocation. Authenticated agent runs, Docker integration on the trial host with SELinux Enforcing, and the soak require separate environment validation.
