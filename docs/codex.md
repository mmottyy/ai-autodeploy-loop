# Run the loop with OpenAI Codex CLI on Docker

[日本語](codex.ja.md)

Codex edits and tests one item in a fresh `codex exec` session. The development container's shell selects the item, stages and scans changes, commits them, fast-forwards the target branch, and verifies it again. The shared loop verifies the reported SHA before creating a deploy request. The host performs the final checks, push and deployment through the [existing host setup](install-host.md).

## V1 isolation boundary

The dedicated Docker development container is V1's only execution isolation boundary. Select this mode explicitly with `export AUTOLOOP_CODEX_ISOLATION=docker` in `.autoloop/config`. If the setting is absent or unrecognized, or an isolation check fails, the runner stops before launching a Codex session. The cycle uses `codex exec --dangerously-bypass-approvals-and-sandbox` to disable Codex's inner sandbox and approval prompts. The project's verification script runs in the same development container. Use Docker's default seccomp profile, a non-root UID, `cap_drop: [ALL]`, and `no-new-privileges`. Mount only a dedicated workspace and a dedicated Codex state directory from the host. Keep the Docker socket, host home, SSH keys and agent, GitHub and cloud credentials, and production files outside the container. Run the Codex cycle only inside the development container. [Codex CLI options](https://learn.chatgpt.com/docs/developer-commands?surface=cli) · [Docker seccomp](https://docs.docker.com/engine/security/seccomp/) · [Docker SELinux mount labels](https://docs.docker.com/engine/storage/bind-mounts/#configure-the-selinux-label)

Codex and tests run under the same UID as the loop and can read or change ChatGPT credentials in `CODEX_HOME`, `.git`, verification and control files, and `.deploy/`. They can also contact any destination reachable from the container. Residual risks include leaking credentials or source, tampering with verification, and forging a deploy request or result. File hashes, locking, secret scans and SHA checks catch operational errors and some changes. The shared UID can bypass those checks. Docker's SELinux integration confines the container at the host boundary. Processes sharing a UID inside it can still access the same files. The host's existing policy and pre-deploy checks still apply to forged requests. Use dedicated trial credentials and a disposable clone for validation. See the [V3 design notes](codex-v3.md) for deferred designs.

## V1 single-cycle result on the trial host

**Passed.** Codex implemented the selected item and the tests passed. The controller created two commits, one for the implementation and one marking the item complete in `BACKLOG.md`, and fast-forwarded the trial branch. The SHA in `.deploy/cycle.json` and `.deploy/request` matched the branch HEAD. After app-server initialized the bundled skills, their hashes matched before and after the cycle, with the watched-file guard enabled. The recorded pass covers the flow through deploy request creation.

## V1 validation on Oracle Linux 9.9 (ARM64)

The trial host ran Docker Engine 29.10.2, Docker Compose 5.8.1 and Codex CLI 0.177.4. Docker's daemon configuration included `"selinux-enabled": true`. With SELinux Enforcing, the running container used `container_t`, and both dedicated bind sources used `container_file_t` with the same MCS categories as the process. In this version combination, Compose resolved the long-form `bind.selinux: Z` setting but the Engine received mounts without the relabel option. The short-form `:Z` mounts in Phase 1 reached the Engine and relabeled the dedicated directories successfully.

- **Isolation gate.** A host launch, a missing opt-in, root UID, a nonzero capability bound, disabled `no-new-privileges`, and disabled seccomp each stopped with exit 1. The correctly isolated container was accepted. The rejection cases made no model calls.
- **Three consecutive cycles.** Authenticated Codex completed three items and produced six linear commits. Tests passed at each cycle SHA. The reports, requests, simulated results and Git history agreed. The bundled skills and watched-file hashes matched their baselines, the worktree was clean, and the loop reached `MAX_CYCLES=3` and exited 0.
- **Actual deployment.** The first attempt built an image with root-owned mode `0700` directories above Node.js. UID 1000 could not reach the executable. The existing host script returned `fail` and the loop stopped with exit 1. For the retry, the trial image used traversable directories, read-only app files and an executable Node.js. After an image startup and health check, a fresh trial passed dry-run and used the unchanged host script to push only to a local bare repository, build, start, and check the release. The live app returned `Trail map online`. The report, request, local bare branch, deployment checkout, image revision and success result agreed on the deployed trial commit. The loop accepted the result and exited 0. Host Git was restricted to the `file` protocol throughout the trial.

## Phase 1 · Build and check the isolated trial container

Use the Docker Engine and the Docker Compose plugin (`docker compose`) on the isolated ARM64 trial host. Run these blocks in order in the same Bash session. Stop on an unexpected nonzero exit. Use a new trial directory and Compose project. The example assigns one CPU, 2 GiB of memory and 256 processes to the trial service. Before building, check available memory, free space on the workspace and Docker data filesystems, and the existing workload. Defer the build if it would contend with production or the Claude Code loop. Avoid global pruning, daemon restarts and changes to other services during the trial.

The SELinux checks in Phase 1 apply to this Oracle Linux/RHEL-family trial. The V1 runtime gate checks the Docker opt-in, container marker, UID, capability sets, `no-new-privileges` and seccomp. Ubuntu, Debian, AppArmor environments and Docker Desktop remain unverified. On the Oracle Linux/RHEL trial host, have the host operator preserve the existing daemon configuration, set `"selinux-enabled": true` in `/etc/docker/daemon.json`, and validate the file with `dockerd --validate --config-file=/etc/docker/daemon.json` before a planned service restart. Use the short-form `:Z` only on the two dedicated bind sources. [Docker on Oracle Linux](https://docs.docker.com/engine/install/oraclelinux/) · [Compose service settings](https://docs.docker.com/reference/compose-file/services/)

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

Use a disposable standalone clone of a reviewed app, with no host deployment watcher. Review its `AGENTS.md`, configure the build, tests and history scan in `.autoloop/verify.sh`, and prepare `BACKLOG.md`. For the single-cycle trial, add one harmless task under `## Next`. For the three-cycle trial, use the branch and backlog setup in Phase 3. Commit the setup in the trial clone. Install any app dependencies in the image.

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
  "$LOOP_SOURCE/container/codex-supervise.py" "$LOOP_SOURCE/container/codex-usage.py" .autoloop/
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

Check Docker SELinux support, the container labels, the default seccomp profile and its active filter, the capability sets and `no-new-privileges`. The runner's `--preflight` checks the explicit mode, the Docker `/.dockerenv` marker, and the process UID, capabilities, `no-new-privileges` and seccomp filter before checking CLI and timeout supervisor prerequisites, MCP configuration and local execution rules. The host commands verify the default seccomp profile and SELinux Enforcing. Use authorized host access to read the effective process label from `/proc` if needed. Verify the process label and both bind sources before signing in. If any check fails, stop before login and inspect the private `preflight.log`. Inspect ownership and labels on the dedicated mounts while keeping Docker and host protections in force.

```sh
{
  getenforce
  test "$(getenforce)" = Enforcing
  docker_security=$(docker info --format '{{json .SecurityOptions}}')
  printf '%s\n' "$docker_security" | jq -e '
    index("name=selinux") != null and index("name=seccomp,profile=builtin") != null'
  docker inspect --format '{{json .HostConfig.SecurityOpt}}' "$cid" |
    jq -e '. == ["no-new-privileges:true"]'
  process_label=$(docker inspect --format '{{.ProcessLabel}}' "$cid")
  mount_label=$(docker inspect --format '{{.MountLabel}}' "$cid")
  [[ "$process_label" == *:container_t:s0:c*,c* ]]
  mcs=${process_label#*:container_t:}
  [[ "$mount_label" == *":container_file_t:$mcs" ]]
  pid=$(docker inspect --format '{{.State.Pid}}' "$cid")
  live_label=$(tr -d '\000' <"/proc/$pid/attr/current")
  test "$live_label" = "$process_label"
  printf 'process=%s\nmount=%s\n' "$live_label" "$mount_label"
  for directory in "$APP_WORKSPACE" "$CODEX_STATE"; do
    bind_label=$(stat -c %C -- "$directory")
    [[ "$bind_label" == *":container_file_t:$mcs" ]]
    printf '%s %s\n' "$bind_label" "$directory"
  done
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

### Initialize the bundled skills before starting the loop

On a fresh `CODEX_HOME`, Codex can populate `skills/.system` on first use. The loop watches the entire `$CODEX_HOME/skills` tree and takes its baseline at startup, so first-use writes during the cycle trigger the guard. After preflight and sign-in, initialize the bundled skills in the same container, workspace, UID and `CODEX_HOME` that the loop will use. The stdio app-server handshake sends `initialize` and `initialized` before calling `skills/list`. The process exits before the loop starts. Keep `AUTOLOOP_GUARD_CODEX=yes` and all watched paths in place. Run this step for each new trial state directory. Stop if discovery or the initial hash fails. [Codex CLI 0.177.4 app-server protocol](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/app-server/README.md)

```sh
dc exec -T codex-dev timeout --kill-after=5s 60s python3 -I - \
  >"$EVIDENCE/skills-init.log" 2>&1 <<'PY'
import json
import os
import subprocess

cwd = os.getcwd()
with subprocess.Popen(
    ["sh", "-ec", """
        . ./.autoloop/config
        CODEX_SOURCE_ONLY=yes
        . ./.autoloop/codex-cycle.sh
        codex_cli app-server --listen stdio://
    """],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
) as server:
    def send(method, params, request_id=None):
        message = {"method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        print(json.dumps(message), file=server.stdin, flush=True)

    def response(request_id):
        for line in server.stdout:
            message = json.loads(line)
            if message.get("id") == request_id:
                if "error" in message or "result" not in message:
                    raise SystemExit(f"app-server request {request_id} failed")
                return message["result"]
        raise SystemExit(f"no response to app-server request {request_id}")

    send("initialize", {"clientInfo": {"name": "autoloop_trial", "version": "1"}}, 1)
    response(1)
    send("initialized", {})
    send("skills/list", {"cwds": [cwd], "forceReload": True}, 2)
    listing = response(2)
    if not any(entry["cwd"] == cwd and not entry["errors"] for entry in listing["data"]):
        raise SystemExit("skill discovery did not succeed for the workspace")
    server.stdin.close()
    if server.wait() != 0:
        raise SystemExit("app-server exited with an error")
print("Standard skill discovery completed")
PY

skills_snapshot() {
  dc exec -T codex-dev sh -ec '
    CODEX_SOURCE_ONLY=yes
    . ./.autoloop/codex-cycle.sh
    root="$CODEX_HOME/skills/.system"
    test -d "$root"
    skill=$(find "$root" -type f -name SKILL.md -print -quit)
    test -n "$skill"
    manifest=$(codex_policy_path "$root")
    printf "%s\n" "$manifest" | LC_ALL=C sort | sha256sum
  '
}
skills_snapshot >"$EVIDENCE/skills.before.sha256"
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

**Pass** when only the selected item is completed, the implementation and backlog commits pass the staged secret scan, the branch moves by fast-forward, and `cycle.json`, `request` and HEAD agree on the SHA. With a disabled watcher the expected stop is a result timeout and exit 1. **Stop** on a policy change, invalid report, failed test, or SHA mismatch. **Recover** by reviewing the feature branch and report. When Codex stops or tests fail before the fast-forward, the runner commits any partial work on the feature branch as `wip: <status>: <item>` (after the staged secret scan) and returns to the target branch, so the workspace is clean; if the scan fails, the work stays uncommitted on the feature branch. If final tests failed after the fast-forward, review or revert the changes on the target branch before restarting. The loop preserves requests for the operator to reconcile.

After the loop stops, compare the bundled-skill tree with the baseline captured after initialization. The snapshot uses the same path, mode and file hash checks as the Codex guard.

```sh
skills_snapshot >"$EVIDENCE/skills.after.sha256"
cmp "$EVIDENCE/skills.before.sha256" "$EVIDENCE/skills.after.sha256"
```

## Phase 3 · Three consecutive cycles in a fresh trial

Repeat Phase 1 with a new Compose project, standalone clone, state directory, device login and private evidence directory. Use the reviewed V1 revision and record the image ID and CLI version. Start from the reviewed app source and leave the single-cycle clone, its trial commits, credentials and `.deploy/` files in place. Use the same Docker isolation checks and confirm the new clone is outside all host watcher and timer configurations. Keep it remote-free and use only the simulated receiver in the block below.

During Phase 1 app setup, create and check out a local branch named `codex-v1-trial`, set `AUTOLOOP_BRANCH=codex-v1-trial` in `.autoloop/config`, and use a trial `BACKLOG.md` with exactly three distinct pending entries, all harmless and under `## Next`, each starting with `- [ ] `. Give each item an independently verifiable change. Commit the setup on the trial branch. After Phase 1 preflight, login and bundled-skill initialization, proceed directly to this three-cycle run. Tag the starting commit.

```sh
dc exec -T codex-dev git tag codex-v1-trial-start
```

Start one loop with `MAX_CYCLES=3`. The simulated receiver runs inside the same trial container and saves each ready report before acknowledging its SHA. The loop archives each of the first two requests as it starts the next cycle. The third request stays in place when the loop reaches its limit. The receiver only writes trial evidence and simulated result files.

```sh
trial_rc=0
dc exec -T -e MAX_CYCLES=3 -e RESULT_TIMEOUT=30 -e POLL=1 \
  codex-dev bash -seuo pipefail >"$EVIDENCE/three-cycles.log" 2>&1 <<'SH' || trial_rc=$?
umask 077
branch=codex-v1-trial
test "$(git branch --show-current)" = "$branch"
test -z "$(git remote)"
test -z "$(git status --porcelain)"
[[ ! -e .deploy && ! -L .deploy ]]
test "$(grep -c '^- \[ \] ' BACKLOG.md)" -eq 3
test "$(git rev-parse HEAD)" = "$(git rev-parse refs/tags/codex-v1-trial-start)"

CODEX_SOURCE_ONLY=yes
. ./.autoloop/codex-cycle.sh
receive() {
  for n in 1 2 3; do
    while [[ ! -e .deploy/request && ! -L .deploy/request ]]; do sleep 1; done
    [[ -d .deploy && ! -L .deploy && -f .deploy/request && ! -L .deploy/request ]] || return 1
    sha=$(cat .deploy/request)
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]]
    codex_request_matches "$sha"
    test "$(git rev-parse --verify "refs/heads/$branch")" = "$sha"
    test "$(git symbolic-ref --short HEAD)" = "$branch"
    result=".deploy/result-$sha"
    test ! -e "$result" && test ! -L "$result" || return 1
    jq -e --arg sha "$sha" 'select(.status == "ready" and .sha == $sha) | {status,sha,item}' \
      .deploy/cycle.json >".deploy/trial-cycle-$n.json"
    printf 'simulated result %s: %s\n' "$n" "$sha"
    tmp=$(mktemp .deploy/.trial-result.XXXXXX)
    printf '{"status":"ok","sha":"%s"}\n' "$sha" >"$tmp"
    mv -nT -- "$tmp" "$result"
    test ! -e "$tmp"
    if [[ "$n" != 3 ]]; then
      until [[ -f ".deploy/request-$sha" ]]; do sleep 1; done
    fi
  done
}

receive &
receiver_pid=$!
trap 'kill "$receiver_pid" 2>/dev/null || true; wait "$receiver_pid" 2>/dev/null || true' EXIT
timeout --kill-after=20s 55m sh .autoloop/autoloop.sh
wait "$receiver_pid"
SH
printf '%s\n' "$trial_rc" >"$EVIDENCE/three-cycles.exit"
skills_snapshot >"$EVIDENCE/skills.after.sha256"
cmp "$EVIDENCE/skills.before.sha256" "$EVIDENCE/skills.after.sha256"
test "$trial_rc" -eq 0
grep -Fq 'reached MAX_CYCLES (3)' "$EVIDENCE/three-cycles.log"
test "$(grep -c 'requested a deploy of ' "$EVIDENCE/three-cycles.log")" -eq 3
test "$(grep -c 'deploy ok: ' "$EVIDENCE/three-cycles.log")" -eq 3
```

Check the saved reports against the commit history and handoff files. Also review each implementation commit against its selected item and run the redacted history scan in [Save evidence and retire the trial](#save-evidence-and-retire-the-trial).

```sh
dc exec -T codex-dev bash -seuo pipefail \
  >"$EVIDENCE/three-cycles-evidence.log" <<'SH'
branch=codex-v1-trial
test "$(git branch --show-current)" = "$branch"
test -z "$(git status --porcelain)"
base=$(git rev-parse refs/tags/codex-v1-trial-start)
test "$(git rev-list --count "$base..HEAD")" -eq 6
test -z "$(git rev-list --merges "$base..HEAD")"

previous=$base
for n in 1 2 3; do
  report=".deploy/trial-cycle-$n.json"
  sha=$(jq -er '.sha' "$report")
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]]
  test "$(git rev-parse "$sha~2")" = "$previous"
  test -n "$(git diff-tree --no-commit-id --name-only -r "$sha^")"
  git diff --quiet "$sha~2" "$sha^" -- BACKLOG.md
  test "$(git diff-tree --no-commit-id --name-only -r "$sha")" = BACKLOG.md
  item=$(jq -er '.item | select(startswith("- [ ] "))' "$report")
  grep -Fxq -- "$item" <(git show "$previous:BACKLOG.md")
  expected=$(git show "$previous:BACKLOG.md" |
    ITEM="$item" awk '$0 == ENVIRON["ITEM"] {sub(/\[ \]/, "[x]")} 1')
  printf '%s\n' "$expected" | cmp -s - <(git show "$sha:BACKLOG.md")

  request=".deploy/request-$sha"
  if [[ "$n" == 3 ]]; then request=.deploy/request; fi
  printf '%s\n' "$sha" | cmp -s - "$request"
  result=".deploy/result-$sha"
  [[ -f "$result" && ! -L "$result" && "$result" -nt "$request" ]]
  jq -e --arg sha "$sha" '.status == "ok" and .sha == $sha' "$result" >/dev/null
  jq -c . "$report"
  git log -2 --format='%H %P %s' "$sha"
  git diff --stat "$previous" "$sha"
  previous=$sha
done
test "$previous" = "$(git rev-parse HEAD)"
SH
```

**Pass** when one invocation reaches the three-cycle limit with exit 0, all three items pass verification, each cycle adds one implementation commit and one backlog commit by fast-forward, and the three distinct SHAs agree across the reports, requests, results and branch history. Require a clean worktree, a passing history scan and matching bundled-skill hashes. Treat a guard failure, timeout, invalid or missing result, SHA mismatch, or early stop as a failed trial. Preserve the logs and pending files for review. A retry starts from a fresh isolated trial.

### Later trials with five and ten cycles, then a restart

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

Use fresh trial clones for the 5-cycle and 10-cycle runs, or use automatic archiving at restart. Supply at least the corresponding number of harmless tasks. Initialize the bundled skills for each new trial state directory before starting its loop.

```sh
dc exec -T -e MAX_CYCLES=5 codex-dev sh .autoloop/autoloop.sh
# In the separate 10-item trial
dc exec -T -e MAX_CYCLES=10 codex-dev sh .autoloop/autoloop.sh
```

**Pass** when each item has its own SHA and one matching result, a second loop on the same workspace stops on the lock, and a restart archives a pending request and starts a new cycle. To exercise interruption, stop only the disposable service while an agent runs, or stop its simulated receiver while it waits. Restart that service and run the one-cycle command again. **Stop** if a request is overwritten, a previous response is accepted on restart, or a runner remains active after its execution timeout. **Recover** by checking the pending SHA and its result. Preserve files with unresolved or failed results while an operator investigates. Archiving does not imply deployment succeeded. Inspect the branch and worktree before resuming.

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
- **Usage limits:** before the first prompt of each cycle, and again when Codex exits with an error, the wrapper reads the usage state through `account/rateLimits/read` of `codex app-server` (`codex-usage.py`; it sends no prompt and is cut off after 30 seconds). When `ordinaryUsageAllowed` is false the loop stops as `usage-limited` with exit code **75** and shows the reset time if it is known. Before a cycle not even a branch is created. In the middle of one, the changes stay as a `wip` commit on `feat/autocycle-…`, the item stays unchecked and the workspace returns to the target branch. If the changes cannot be saved or the branch cannot be restored, everything stays as it is and the loop stops as `needs-human` (exit 1) instead of 75. Start the same command again after the reset; the item starts over. An unreadable state does not count as a limit: it is noted in the private log and the cycle goes on. Percentages are never used to guess whether usage is available. With `run.sh --max-usage <percent>` (used by automatic starts) the loop also stops with 75 before a cycle when a window has reached that percentage or the state cannot be read. For purchased credits see the [official pricing page](https://learn.chatgpt.com/docs/pricing.md). Claude Code is not covered. [App Server](https://learn.chatgpt.com/docs/app-server.md)
- With the Codex guard enabled, startup takes the lock and moves any old request (including a symlink) once to `.deploy/request-stale-<UTC timestamp>-<PID>` without reading it or its result. It logs the path and continues. A linked `.deploy`, a collision, a failed move or an unexpected request after startup stops the loop. The running loop only accepts a fresh, matching-SHA result for its own request. It archives its acknowledged request when beginning another cycle and leaves the final acknowledged request in place at the cycle limit. Agent, login and test output stays out of the loop log. Use `jq -r '.summary' .deploy/cycle.json` privately and check the host journal for deployment. Rotate operational logs.
- Use `.autoloop/verify.sh` for builds, tests and a history secret scan. Include helper scripts used by verification in the watched paths. When migrating from the inner sandbox setup, install the V1 `.autoloop/config` and `CODEX_HOME/config.toml` and remove old permission profiles and the `AUTOLOOP_CODEX_ACCEPTANCE*` settings. You can keep the existing auth cache in the same dedicated trial state directory.
- For unattended operation, run the loop inside tmux and append its output to a private log. `Ctrl-b d` detaches. `dc stop codex-dev` stops the isolated trial service. For live systems, disable the host watcher and timer before responding to pending deployment requests. Check for a running host deployment. Use the app's previous known-good image for immediate rollback and a reviewed revert for a durable rollback. The sample deploy command attempts to restore the previous image; investigate any failure to recover.
- To switch agents, stop the loop, review the request, and use the Claude development image, separate state and the [config for the same wrapper](../container/config.claude.example) ([guide](claude.md)). The older [Claude skill](../examples/claude-code/autocycle.md) and [config](../container/config.example) also work. Both variants use `AUTOLOOP_CYCLE_CMD`. To return to Codex, install the current Codex scripts and templates together, then run preflight and bundled-skill initialization before one trial cycle.
- On a host with several projects, register this workspace, state directory and image ID under `codex` in `~/.config/autoloop/projects/<name>.json` and start with `./run.sh --project <name> --agent codex`. Run it with `--check` first. When both agents share one workspace, switching changes `.autoloop/config`, which needs a reviewed deploy before the next cycle. See [Several projects](../README.md#several-projects---project).

`make test` runs stubs and local Git fixtures. `make lint` runs ShellCheck. `sh tests/test-codex-offline.sh` uses the installed Codex CLI and gitleaks with synthetic credentials and without model invocation. Other host environments and longer-duration tests remain unverified.
