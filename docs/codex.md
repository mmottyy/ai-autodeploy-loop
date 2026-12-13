# Run the loop with OpenAI Codex CLI

[日本語](codex.ja.md)

Codex implements and tests one backlog item in a fresh `codex exec` session. The development container's cycle script handles Git writes. It scans each staged commit with gitleaks, checks off the item in `BACKLOG.md`, fast-forwards the target app's branch (`main` by default), verifies it and publishes `.deploy/cycle.json`. The shared loop verifies the result again before requesting deployment. The host's checks, push and deployment use the existing [host setup](install-host.md).

## Oracle Linux 8/9 on OCI Ampere ARM64

Use a non-root account and a current kernel and container runtime. Run `uname -m` on the VM and expect `aarch64`. Check that the host Git is at least 2.39 before configuring host-side deployment. Rootless memory and CPU limits require cgroups v2 and suitable systemd delegation. Check `podman info` after installation. [Oracle Linux Podman setup](https://docs.oracle.com/en/learn/ol-podman-intro/index.html), [Podman run options](https://docs.podman.io/en/latest/markdown/podman-run.1.html).

```sh
# Oracle Linux 8
sudo dnf module install -y container-tools:ol8
# Oracle Linux 9
sudo dnf install -y container-tools
# Both releases
sudo dnf install -y git tmux
podman info
git --version
```

From a reviewed checkout of ai-autodeploy-loop, build the development image. The example installs Codex CLI 0.177.4 via npm, gitleaks v8.30.1, Git, jq and bubblewrap. For additional app tools or dependencies, extend the Containerfile and install them at image build time. Place tools needed by the sandbox in system paths or configure specific read access. Use pinned images and dependencies for repeatable builds. [Codex installation](https://github.com/openai/codex#quickstart), [Codex CLI 0.177.4 release](https://github.com/openai/codex/releases/tag/rust-v0.177.4).

```sh
LOOP_SOURCE=$PWD
build_context=$(mktemp -d)
podman build -f "$LOOP_SOURCE/examples/codex/Containerfile" -t myapp-codex-dev "$build_context"
rmdir "$build_context"
```

### Prepare the target app and container

For the first run, use a disposable standalone clone of the **target application** with its own directory and no autodeploy path or timer watching it. Replace `$HOME/myapp-reviewed` with a trusted local source. Set the Git author identity in the disposable clone so it is also available inside the container. Use a separate container and state volume per project.

```sh
APP_WORKSPACE="$HOME/myapp-codex-trial"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name 'Autoloop'
git config --local user.email 'autoloop@example.invalid'
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-cycle.sh" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
# For a repository without an existing AGENTS.md
cp -n "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
```

Adapt `AGENTS.md` to the app's reviewed `ALLOW`, `DENY` and `URL_CHECK_PATHS`. Add the app build and tests to `.autoloop/verify.sh`, keeping its history scan. Use a `## Next` heading and unchecked entries such as `- [ ] Add a regression test for the settings page` in `BACKLOG.md`. Add `/.deploy/` to `.gitignore` and keep it untracked. Set the loop name and branch in `.autoloop/config` if needed. Commit these setup files in the target clone. Copy the TOML to the private Codex volume via the container's stdin.

```sh
podman volume create myapp-codex-state
podman run -dit --name myapp-codex --userns=keep-id \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --cpus=2 --memory=2g --pids-limit=256 \
  -e HOME=/home/codex -e CODEX_HOME=/home/codex/.codex \
  -v "$APP_WORKSPACE:/workspace:Z" \
  -v myapp-codex-state:/home/codex:Z,U \
  myapp-codex-dev sleep infinity
podman exec -i myapp-codex sh -ec '
  umask 077
  mkdir -p "$CODEX_HOME"
  cat >"$CODEX_HOME/config.toml"
' <"$LOOP_SOURCE/examples/codex/config.toml.example"
podman exec myapp-codex codex --version
```

The sample limits the container to two CPUs, 2 GiB of RAM and 256 processes. Check the effective limits with `podman stats --no-stream` and track disk use with `podman system df`. Keep the SELinux mount labels and check Git ownership. If rootless resource limits or sandbox startup fail, resolve the host/runtime compatibility before enabling the loop. Keep the container unprivileged and keep its other security controls enabled.

### Verify isolation, then sign in to ChatGPT

Run the following in the disposable clone before sign-in. The probe checks workspace writes and denies writes to Git metadata and reads of the deployment directory and Codex configuration. It uses the CLI sandbox without invoking an AI model.

```sh
podman exec myapp-codex sh -ec '
  mkdir -p .deploy
  TMPDIR=$(mktemp -d)
  export TMPDIR
  trap '\''rm -rf -- "$TMPDIR"; rm -f .autoloop-sandbox-probe'\'' EXIT
  codex sandbox -P autoloop -- sh -ec '\''
    test -r .autoloop/autocycle.md
    test ! -w .git
    test ! -r .deploy
    test ! -r "$CODEX_HOME/config.toml"
    touch .autoloop-sandbox-probe
  '\''
'
```

Enable device code login in your ChatGPT security settings or ask your workspace admin. Run login interactively, open the displayed URL on a trusted browser, and enter the one-time code. Use a terminal without log capture for this step. The file-based credentials live at `$CODEX_HOME/auth.json`, with the default directory `$HOME/.codex` when `CODEX_HOME` is unset. The loop configuration uses ChatGPT credentials and clears API key and access-token environment overrides. [ChatGPT sign-in on a headless device](https://learn.chatgpt.com/docs/auth#login-on-headless-devices), [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables).

```sh
podman exec -it myapp-codex sh -c 'umask 077; codex login --device-auth'
podman exec myapp-codex codex login status
```

## Run once, then run unattended

Run one cycle with the host watcher still disabled for the trial checkout.

```sh
podman exec -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  myapp-codex sh .autoloop/autoloop.sh
```

A successful implementation produces `ready` with the target branch's current SHA and writes a request. With no watcher, the loop then stops on timeout (exit 1). Inspect the local commits, backlog and `.deploy/cycle.json`. A `no-work` result exits successfully without a request. Other statuses stop the loop. Resolve an authentication failure interactively. On an execution error, check login status, ChatGPT usage limits, connectivity and the sandbox before starting again. Interrupted or failed work can remain uncommitted on the feature branch. Review it and restore a clean target branch before restarting.

After reviewing your trial and setting up the target app's separate host deployment with [the host guide](install-host.md), start the loop in a tmux session on the host.

```sh
tmux new -s myapp-codex
```

Run these commands inside that session. `Ctrl-b d` detaches and `tmux attach -t myapp-codex` returns to it.

```sh
umask 077
mkdir -p "$HOME/.local/state/myapp-codex"
podman exec myapp-codex sh .autoloop/autoloop.sh \
  >>"$HOME/.local/state/myapp-codex/loop.log" 2>&1
```

Use `tail -f "$HOME/.local/state/myapp-codex/loop.log"` for loop progress and `journalctl --user-unit autodeploy@myapp.service -f` on the host for deployment. The Codex example discards raw model, authentication, and verification output. Inspect the report's fixed summary with `jq -r '.summary' .deploy/cycle.json` in a private terminal. Run failing verification commands interactively in the same profile when more detail is needed. Treat Codex's private state and the backlog text in cycle reports as sensitive. Rotate or expire loop log files according to your retention requirements.

### Stop, roll back or switch agents

- Stop the host path and timer with `systemctl --user disable --now autodeploy@myapp.path autodeploy@myapp.timer`. Check `systemctl --user status autodeploy@myapp.service` for a deployment already in progress. Stopping the watchers leaves an already running service to finish its own rollback handling.
- Stop the dev container with `podman stop myapp-codex`. Before restarting, inspect any pending request with the host disabled so a stale request cannot trigger a deployment.
- For an immediate rollback, use the previous known-good image and the app's rollback command in the production clone. With the example deployment, run `APP_TAG=<previous-sha> docker compose up -d --no-build` there, replacing the placeholder first. For a durable rollback, review a new `git revert` commit and deploy that commit through the host workflow. After failed post-merge verification, review the local target branch and revert the faulty changes before resuming.
- To switch to Claude Code, stop the loop, use a Claude development image and separate state volume, install its [skill](../examples/claude-code/autocycle.md) and replace `.autoloop/config` with the reviewed [Claude Code example](../container/config.example). Switch back with the Codex example. Commit the setup change on the target project and start with one cycle.

## Security and validation

- Give the development container only the app workspace and the dedicated Codex state volume. Keep Docker and Podman sockets, GitHub credentials, SSH keys and agents, cloud credentials, host homes, and the production clone outside it. Avoid host networking and limit development container egress. Only the CLI itself needs ChatGPT connectivity during a cycle.
- The permission profile protects `.git`, `.autoloop`, root instructions and the backlog from writes, and denies access to `.deploy`. Agent commands and project verification use the same profile with network disabled. Keep project configuration untrusted and use a fresh Codex home without MCP servers, hooks, command approval rules, or external integrations. Preserve isolation when adapting the profile to your toolchain. [Codex permissions](https://learn.chatgpt.com/docs/permissions), [Codex instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md).
- The Codex guard watches repository instructions including nested `AGENTS.md` and `AGENTS.override.md`, project `.codex` and `.agents` settings and skills, user-level policy files and directories in the effective `CODEX_HOME`, `$HOME/.agents`, and `/etc/codex`. It also watches local Git config and hooks. Add any custom instruction or policy paths to the guard lists. Auth files, sessions, history, logs and SQLite state in the private Codex directory are excluded from hashing because the CLI can update them normally.
- Keep the host allowlist, history scan, and offline production tests. The local guard compares snapshots and can miss a change restored between checks. A compromised development container can forge requests, and a host allowlist can still permit harmful code. Secret scanning is heuristic. Treat code and command outputs sent to ChatGPT as data disclosed to the configured workspace.
- `make test` uses a Codex stub, Git fixtures and a fake host, with no API calls. `make lint` uses ShellCheck. The sandbox probe above uses the real CLI offline. The one-cycle trial uses a real agent, consumes your ChatGPT plan allowance and must be run separately on the intended VM.
