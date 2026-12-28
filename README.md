# ai-autodeploy-loop

[日本語](README.ja.md)

An unattended loop that lets an AI coding agent pick a backlog item, implement it, verify it, merge it into
`main`, and **deploy it to production without a human in between** — with the dangerous parts (pushing,
deploying, deciding what may go out) kept on the host, outside the agent's reach.

It is a small set of POSIX shell scripts, systemd units and one Python launcher (standard library only), extracted from a real single-host setup
(a dev container and production on the same small VM) where the whole chain has completed cycles with no human action.

Once a project is set up and registered, one command on the host runs the loop in a fresh, isolated container:

```sh
./run.sh --list-projects                                # registered projects
./run.sh --project myapp --agent codex --check          # check only: no container, no deploy
./run.sh --project myapp --agent codex --cycles 1       # implement, verify and deploy one backlog item
```

New here? Read the [risks](#read-this-first-risks) first. Then [install the host side](#install-summary), prepare the
dev container for [Codex](docs/codex.md) or [Claude Code](docs/claude.md), and
[register the project](#several-projects---project).

Choose Claude Code or OpenAI Codex CLI through `AUTOLOOP_CYCLE_CMD`. Codex uses `codex exec` and ChatGPT account
sign-in. See [Codex setup on Oracle Linux 8/9 and OCI Ampere ARM64](docs/codex.md) or the [Japanese guide](docs/codex.ja.md).
Claude Code can also run through the same Codex-style wrapper, where the script owns Git, `BACKLOG.md` and `cycle.json`
and the agent only edits files: set `AUTOLOOP_AGENT=claude` ([guide](docs/claude.md), [日本語](docs/claude.ja.md)).

---

## Read this first: risks

- **AI-written commits reach production without human review.** Every cycle that passes the checks is pushed
  and deployed. The checks limit *which files* may change and run your tests; they do not judge whether the
  change is good. Use this only for a project where a bad deploy is acceptable and quickly reversible.
- **Inside the dev container, the agent can do anything its user can do.** Permission settings of the agent are
  a convenience, not a boundary: the agent can edit files, run scripts, and **forge `.deploy/request` or
  `.deploy/result-*`** directly, skipping the loop. Assume the container is hostile.
- **The real defense is the host.** `host/bin/autodeploy.sh` decides, from a config file the agent cannot touch,
  whether a SHA may go out: only allowlisted paths changed, no denylisted path changed, no new external URLs,
  no secrets (gitleaks), and the SHA must be the head of the workspace branch. Your production build must run
  your tests, so code that skipped the loop's verification still cannot be deployed with failing tests.
- **Known gaps.** The URL check only sees literal `http://`/`https://` strings (not `wss://`, `//host`, or URLs
  built at run time); it is a tripwire, and a strict CSP in DENY is the real control. gitleaks can be evaded on purpose
  (for example with `gitleaks:allow`). A tiny race remains between checking `.deploy/` and writing the result
  (the file name and content are fixed, so the damage is limited).
  A forged request still goes through all host checks, but it skips the loop's verification (only the tests in
  the production build remain). A forged result can make the loop continue. Watch both the loop's output and
  the host's journal.

### How to stop it

- Loop: `Ctrl+C` in the terminal where you started it: on the host for `run.sh` (it also removes its container), or in the
  container for `autoloop.sh`. The loop also stops by itself on any failure, `needs-human`, or the cycle limit.
  A deploy request that was already written is still handled by the host.
- Automatic starts, if enabled: `./auto.sh --pause`. [More ways](#look-at-it-and-stop-it)
- Host (stops all deploys for the project, including requests already written):
  ```
  systemctl --user disable --now autodeploy@myapp.path autodeploy@myapp.timer
  ```

### How to roll back

- Right away: in the production clone, start the previous SHA's image (with `examples/docker/deploy.sh`,
  images are tagged with the commit SHA):
  ```
  cd /srv/myapp && APP_TAG=<previous SHA> docker compose up -d --no-build
  ```
- For good: revert the commit in the workspace (`git revert`, inside the container), then let the loop deploy it,
  or deploy it by hand with `~/bin/autodeploy.sh myapp --reviewed <SHA>` after reviewing the diff.
- A failed deploy rolls itself back: the deploy command must exit non-zero only after restoring the previous version.

---

## What it does

The loop always runs in the dev container. Start it from the host with `run.sh`, which creates that container, checks its
isolation and the login, and removes it afterwards. Or run `autoloop.sh` yourself in a container you manage.

```
 dev container (agent; no docker.sock, no git credentials)        host (systemd --user)
 ------------------------------------------------------------      ---------------------------------------------
 container/autoloop.sh
   1. AUTOLOOP_CYCLE_CMD  (e.g. claude -p /autocycle)
        implements one item on feat/, merges main (ff-only),
        writes .deploy/cycle.json {"status":"ready","sha":...}
   2. checks cycle.json, branch, clean tree, watched files
   3. AUTOLOOP_VERIFY_CMD again (does not trust the agent)
   4. writes .deploy/request  <SHA>  ------------------------->  autodeploy@myapp.path (or .timer, every 5 min)
                                                                  ~/bin/autodeploy.sh myapp
                                                                    reads ~/.config/autodeploy/myapp.conf
                                                                    fetch file://workspace -> host-only bare repo
                                                                    SHA == head of the workspace branch?
                                                                    remote not ahead? free disk space?
                                                                    changed paths within ALLOW, none in DENY?
                                                                    no new external URLs? gitleaks clean?
                                                                    push (from the bare repo)
                                                                    cd PROD && DEPLOY_CMD <SHA>
   5. waits for .deploy/result-<SHA>  <------------------------    writes .deploy/result-<SHA>
      ok -> next cycle; anything else -> stop                         {"status":"ok|fail|needs-human", ...}
```

The only interface between the two sides is the `.deploy/` directory in the workspace.
The cycle never writes `request` or `result-*`: it reports through `cycle.json`, and the loop writes the request
only after its own verification passes.

## Design (and why)

- **The host never runs git inside the workspace.** The agent controls `.git/` there: `.git/hooks`,
  `core.fsmonitor`, `core.sshCommand` and friends would run with the host's privileges (and your keys) the moment
  you type `git status`. The host fetches the workspace branch into a **host-only bare repository** over
  `file://` and pushes from there. The tests plant hooks and config in the workspace and check that none of them run.
- **Changed paths are checked against an allowlist (ALLOW), not a denylist.** With a denylist, a new file
  (a new CI workflow, a new compose override, a new script) goes through unnoticed. Everything outside ALLOW is
  `needs-human`. The core of your defenses (for example the code that sets the Content-Security-Policy, and the
  code that calls it) goes in **DENY**, so it needs a human even when it matches ALLOW. Every commit since the last
  deploy is checked, not only the end result (everything in between is pushed, too); merge commits, symbolic links
  and submodules always need a human, and a workspace whose `.git` uses alternates is refused.
- **The allowlist lives only in the host's config file.** If it lived in the repository, the agent could widen
  it in the same commit. The host reads the config only if it owns it and nobody else can write to it.
- **The production build runs the tests.** A forged request skips the loop's verification; tests in the
  `Dockerfile` (in their own stage, with `RUN --network=none`) close most of that gap. The `.dockerignore` is an
  allowlist too (exclude everything, let back in what `COPY` needs), and a test checks that the two agree, so
  `.env` files and keys never reach the build.
- **The loop watches the agent's own permission files.** The agent can edit its settings, instructions, skills,
  the verify script, and the loop itself. The loop hashes the watched files at start (always including its config
  file and itself) and stops if anything changes, before writing a request.
- **Unattended QA uses fixed commands only.** An agent composing shell on the spot (heredocs, curl loops,
  ad-hoc browser scripts) either stops at a permission prompt or needs broad permissions. Pre-approve one fixed
  script with validated arguments instead (`examples/qa/qa-screenshot.js`), and watch it.
- **Small, boring parts.** POSIX `sh`, `git`, `jq`, `flock`, systemd user units. Results are written via a temp
  file in host storage. A fresh copy in `.deploy` inherits its SELinux label. Before publishing the copy with a local
  rename, the host checks again that no symlink has replaced `.deploy`. Request files are read with a
  timeout (FIFOs) and must be exactly 40 lowercase hex digits; each SHA is tried at most `MAX_ATTEMPTS` times.

## Repository layout

| Path | What |
|---|---|
| `host/bin/autodeploy.sh` | host side: checks, push, deploy, result. Install as `~/bin/autodeploy.sh` |
| `host/systemd/autodeploy@.path` `.service` `.timer` | template units (instance name = project name). The timer is a safety net for requests the path unit missed |
| `host/config/example.conf` | example of `~/.config/autodeploy/<name>.conf`, every setting commented |
| `run.sh`, `host/bin/launch.py` | host launcher: runs the loop in a fresh isolated container |
| `auto.sh`, `host/bin/auto.py`, `host/systemd/autoloop@.*`, `host/config/auto.example.json` | optional: looks for tasks every 10 minutes and starts at most one cycle |
| `host/config/project.example.json` | example of `~/.config/autoloop/projects/<name>.json` for `run.sh --project` |
| `container/autoloop.sh` | the loop in the dev container |
| `container/config.example` `verify.sh.example` | examples of `.autoloop/config` and `.autoloop/verify.sh` |
| `examples/claude-code/autocycle.md` | a self-contained `/autocycle` skill for Claude Code |
| `container/config.codex.example`, `container/codex-cycle.sh`, `examples/codex/` | Codex loop config, cycle runner, instructions, CLI settings and Docker development image |
| `container/config.claude.example` | Loop config for Claude Code through the same cycle runner (`AUTOLOOP_AGENT=claude`, [docs/claude.md](docs/claude.md)) |
| `examples/qa/qa-screenshot.js` | a fixed screenshot command for unattended QA |
| `examples/docker/` | `Dockerfile` with a test stage, allowlist `.dockerignore`, `test-dockerignore.sh`, `compose.yaml`, an example `deploy.sh` |
| `tests/`, `scripts/test.sh` | tests with stubs (no docker, no network, no real agent) |
| `docs/` | [installing on the host](docs/install-host.md), [the loop](docs/container.md), [adopting it in a project](docs/adopting.md) |

## Requirements

| Component | Version | Why / notes |
|---|---|---|
| Linux + systemd | systemd with user instances and `loginctl enable-linger` | template units (`autodeploy@.path/.service/.timer`) run as your user, also while logged out |
| git (host) | **2.39 or newer** | the `file://` fetch from the agent's workspace is only trusted from this version on (nothing from the workspace's config may run) |
| gitleaks | **v8.30.1** (pinned as `GITLEAKS_IMAGE`; the version these scripts were used with) | the host scans the history before every push; the container's verify script runs `gitleaks git` too |
| Docker | Docker Engine with **BuildKit** (default since 23.0) and **Compose v2** (`docker compose`) | `RUN --network=none` in the Dockerfile needs BuildKit; the example deploy uses `docker compose`; gitleaks runs as `docker run` |
| Podman (instead of Docker) | not tested | set `GITLEAKS_CMD` (a wrapper called as `GITLEAKS_CMD <bare repo> <SHA>`) and `PRUNE_CMD` (e.g. `podman image prune -f`), use `podman compose` in your deploy command, and check that your podman/buildah version honors `RUN --network=none` |
| `run.sh` (optional) | Python **3.9+** on the host, Docker Engine **29** at `/var/run/docker.sock` | only for starting the loop from the host. No Python packages are needed |
| other host tools | `flock` and, for backlog imports, `setsid --wait` (util-linux). `jq` is not needed on the host | |
| dev container | the agent CLI, git, `jq`, `flock`, gitleaks (same version), node 18+ for the QA example. `python3` for `run.sh` and the Codex/Claude wrapper | the loop and its tests use `jq`; the tests ran with git 2.39.5 and node 22 |

- The workspace is bind-mounted from the host with the same uid as the host user. **No docker socket and no git
  credentials** inside the container.
- The repository needs a deploy key with write access (one key per repository, on the host only).
- Your project needs a verify script, a deploy command that follows the contract, and a production build that runs
  the tests. See [docs/adopting.md](docs/adopting.md).

## Install (summary)

Full steps: [docs/install-host.md](docs/install-host.md). In short, as the host user (here `deploy`, project `myapp`):

```
N=myapp
B=$HOME/.local/share/autodeploy/$N.git
# 1. a deploy key for this repository only, and the host-only bare repository
ssh-keygen -t ed25519 -N '' -C "autodeploy-$N" -f ~/.ssh/autodeploy_$N
git init --bare "$B"
git --git-dir="$B" remote add origin git@github.com:<owner>/<repo>.git
git --git-dir="$B" config core.sshCommand "ssh -i $HOME/.ssh/autodeploy_$N -o IdentitiesOnly=yes"
# 2. the script and units, from a reviewed checkout of this repository (never from the agent's workspace)
install -m 755 host/bin/autodeploy.sh ~/bin/autodeploy.sh
install -m 644 host/systemd/autodeploy@.* ~/.config/systemd/user/
install -m 600 host/config/example.conf ~/.config/autodeploy/$N.conf   # then edit it
# 3. try it, deploy once by hand, then enable
~/bin/autodeploy.sh $N --dry-run
~/bin/autodeploy.sh $N --reviewed <SHA>
systemctl --user daemon-reload
systemctl --user enable --now autodeploy@$N.path autodeploy@$N.timer
```

Then put `.autoloop/config` and `.autoloop/verify.sh` in the project and start with one cycle: from the host with
`run.sh` (next section), or in the dev container with `MAX_CYCLES=1 container/autoloop.sh` inside tmux
([docs/container.md](docs/container.md)).

## Start a guarded loop from the host

Run `./run.sh` from a trusted, separate checkout on a Linux host (Python 3.9+,
local Docker Engine 29 at `/var/run/docker.sock`, non-root user with Docker access).
The host deployment service must already be set up. A successful cycle can
trigger its normal push and deployment. The default launch does not push or deploy directly.

Prepare a reviewed local image and a clean, standalone development clone without
Git remotes following [Codex](docs/codex.md) or [Claude Code](docs/claude.md).
Install the matching `container/config.<agent>.example` as `.autoloop/config`
and keep the wrapper guard enabled. The config selects the cycle and verification
commands. The selected agent must match. Existing in-container entry points still work.

```sh
# Set these once in the trusted host shell. Use your own reviewed image tags.
export APP_WORKSPACE="$HOME/myapp-dev"
export AUTOLOOP_CODEX_STATE="$HOME/myapp-codex-home"
export AUTOLOOP_CODEX_IMAGE="$(docker image inspect -f '{{.Id}}' myapp-codex:reviewed)"
./run.sh --agent codex --cycles 1 --timeout 3600

# Alternative for a Claude-configured clone
export APP_WORKSPACE="$HOME/myapp-claude-dev"
export AUTOLOOP_CLAUDE_STATE="$HOME/myapp-claude-home"
export AUTOLOOP_CLAUDE_IMAGE="$(docker image inspect -f '{{.Id}}' myapp-claude:reviewed)"
./run.sh --agent claude
```

Use dedicated, user-owned directories without group/other write access or
symlinks. Give each agent a separate private HOME (0700). Sign in first with
`codex login` (ChatGPT) or `claude auth login` in an isolated setup container
using that HOME. Codex needs `.codex/config.toml`. Claude needs a CLI supporting
`claude auth status`. Neither mount nor image may contain host credentials,
sockets or unrelated data. Review the mount sources and their parents. Use
absolute paths with letters, digits, slash, dot, underscore and hyphen only.

Use a vendor-maintained Python 3.9 or newer. The dedicated Claude HOME
contains `<STATE>/.claude/` and `<STATE>/.claude.json` side by side. Only
`loggedIn: true` with `authMethod: claude.ai` passes the Claude login check.

On SELinux hosts enable Docker SELinux integration. During isolated setup,
mount both dedicated directories together with private `:Z` labels as in
[the setup guide](docs/codex.md). Stop that setup container before launching.
Check both with `ls -Zd "$APP_WORKSPACE" "$AUTOLOOP_CODEX_STATE"` (replace
the second variable for Claude). Both must have `container_file_t` and the
same private pair, e.g. `s0:c100,c200`. The launcher reads the labels and
passes that level using `--security-opt label=level:s0:c100,c200`. It never
relabels either mount. On mismatch stop and review the original provisioning.

**Run it inside tmux.** Closing the SSH session stops the loop. Nothing is printed between `starting <agent>` and the end.
To follow a run, use `tail -f` on the private log whose path is printed. `--timeout` covers all cycles together, so raise
it along with `--cycles`: one cycle can take 900 s for the agent and 1200 s for the deploy result, plus the verification.

The launcher locks both directories and checks isolation and login in a fresh
container. Defaults are one cycle and 3600 seconds before cleanup. The console
shows selected loop events on exit. The complete loop output in the printed
host-only 0600 log may contain secrets. Keep it private and rotate it.
Ctrl-C (130), termination (143) or a launcher timeout (124) requests TERM
for the loop process group and allows up to eight seconds before container
cleanup. Otherwise the loop status is returned. Only the new container is removed.
Exit 75 means the Codex usage limit is reached. Nothing is broken: run the same
command again after the reset time it shows (when known).

After interruption, inspect `docker ps -a --filter label=autoloop.run`.
Use `--filter label=autoloop.run=ID` with the printed ID to identify a specific
attempt, including a timed-out create. Check branch, status and pending requests
inside the isolated development environment. Preserve unfinished work, review
watched files in both mounts and restore a clean approved branch before retrying.
Stopping the loop cannot recall an issued deployment request.

### Several projects: `--project`

Register each project once on the host instead of exporting variables. The file is JSON
(`~/.config/autoloop/projects/<name>.json`, see `host/config/project.example.json`):

```sh
install -d -m 700 ~/.config/autoloop ~/.config/autoloop/projects
install -m 600 host/config/project.example.json ~/.config/autoloop/projects/myapp.json
# Edit it: absolute paths, and the full image ID printed by
#   docker image inspect -f '{{.Id}}' myapp-codex:reviewed
# Remove the agent you do not use.

./run.sh --list-projects
./run.sh --project myapp --agent codex --check
./run.sh --project myapp --agent codex --cycles 3
```

- **Precedence.** With `--project`, workspace, state and image come only from that file. Environment
  variables are ignored and never fill a gap. Without `--project`, the variables above work as before
  and the project files are not read. `--cycles` (1) and `--timeout` (3600) keep their defaults.
- **Names** follow the deploy service: `a-z`, `0-9` and `-`, not starting with `-`.
- **The file is data.** `$HOME`, `~` and `$(...)` are not expanded. Unknown or duplicate keys are refused,
  so there is no place for API keys or other credentials.
- **Permissions.** `autoloop` and `projects` must be 0700 and the files 0600, owned by you, without
  symbolic or hard links. `XDG_CONFIG_HOME` is not used.
- **No mix-ups.** All registered projects are read at every start. A workspace or state that another project uses,
  also partly (a parent or child directory), is refused. One broken file therefore stops every `--project` start
  until it is fixed. `--list-projects` shows which one it is.

#### Import tasks from one candidate branch and exit

```sh
./run.sh --project myapp --agent codex --import-backlog backlog/next
```

**This pushes and deploys without a confirmation prompt.** The agent selects the workspace
and image only. No agent login or development loop runs. Use the same setup as sync below.
Do not combine with `--check`, `--cycles` or `--sync-backlog`. Select one `backlog/` branch
(ASCII letters, digits and `_./-`) on the configured remote with one identical fetch and
push URL. No new token, PR operation, branch merge or deletion is involved.

1. Stop the loop first and avoid direct starts during import. Workspace, profile and service
   locks span the operation. One offline container holds the loop lock across both syncs
   and exits on EOF from the launcher. Initial sync can recover or deploy prior changes
   even if the candidate is later rejected.
2. Only the final diff from the unique merge base counts, so typo fixes and merges from
   the deployment branch are fine. Only insert `- [ ] text` lines under the single Next
   heading in the root regular file `BACKLOG.md`. Headings follow the loop's leading
   hash marks and whitespace rule. Use UTF-8, at most 20 additions before exclusions,
   at most 500 code points per line including the prefix, no controls, bidi overrides or duplicates.
3. Exclude task text found anywhere in the deployment history, including completed or
   removed tasks. Reword intentional repeats. Insert before trailing blank lines in the
   latest Next section. If the preceding line lacks a newline, fix it separately first.
4. For fresh tasks the host creates one single-parent commit and applies path, URL and
   Gitleaks checks before push. It displays candidate, excluded and new counts and only
   the checked new lines, pushes normally and syncs again. All known means counts only
   and no empty commit. Retry the same command after interruption or an ambiguous push.
   For divergent histories see the next section. Branch protection is never bypassed.

Writers to `backlog/` can direct future agent work. Restrict write access, protect paths
requiring approval with deployment `DENY` rules and keep terminal transcripts private.

#### Sync a merged backlog before launching

```sh
./run.sh --project myapp --agent codex --sync-backlog --cycles 3
```

**Merge only while the loop is stopped and its last deployment has finished.**
A concurrent merge can leave an unpublished workspace commit and a `needs-human` result.
Sync stops without rewriting either history. Keep the loop stopped and preserve the local
tip on a separate branch inside isolation. In a separate trusted clone, reconcile the
unpublished changes with the latest upstream, review conflicts and task completion,
test, then manually review and deploy. Once production and upstream agree, provision
a clean remote-free workspace at that SHA and verify the configuration with `--check`
before restarting. Never run host Git in the agent workspace.

Allow up to five minutes for rollback on interruption. Leave the in-progress marker intact.
If a later production commit already includes the recorded SHA and is on the upstream history, sync discards the obsolete record. Otherwise, the next sync redeploys that SHA even if production HEAD already matches, so use a deploy
command safe to repeat. If upstream advanced further, sync stops after recovery. Sync again.

Use after a reviewed squash merge changing only the root `BACKLOG.md`. No PR number
or SHA is required. **This can deploy before agent authentication.** Ordinary launches
skip sync. The flag requires a matching project deployment and excludes `--check`.

Under the service lock the trusted checkout's deploy helper sources the matched host
configuration and fetches the configured branch from the bare repository's remote.
Every intervening commit must be linear and touch only the backlog. The resulting file
must be a regular non-executable file. Path, URL and secret checks still apply.
Sync never pushes. A pending request, dirty checkout, divergence or other changes stop launch.

The development image needs Git and flock, and the workspace needs an existing `.deploy`.
An offline disposable container without the agent HOME receives a Git pack and fast-forwards
the development clone. For new commits the helper runs `DEPLOY_CMD` and requires production
HEAD to match the fetched SHA. If both clones are current there is no redeploy. A failed
deploy can leave development ahead. Inspect production and the separate private sync log,
fix the cause and retry the same command if the remote tip is unchanged.

#### Which deploy service receives the request

There is no deploy setting in the JSON file, so nothing has to be kept in sync. The loop writes its request into the
workspace, and the service whose `REPO` is that workspace deploys it. The launcher reads `REPO` from
`~/.config/autodeploy/*.conf` as text during matching and stops if the workspace belongs to a service
other than `<project>` or `<project>-<agent>`, or to several services. It also stops if the services with those names
use another workspace, because nothing would answer the request. It understands plain values such as
`REPO=/srv/dev/myapp` or `REPO=$HOME/myapp-dev`. If there is no service with those names, or its `REPO` is written in
another way, the result is `NOT CHECKED` and the loop can start. The watched path of the systemd unit is not checked:
keep it equal to `REPO`.

Two layouts work for a project that uses both agents:

- **One workspace, agents take turns (simplest).** Give both agents the same `workspace` and separate `state`. One deploy
  service (`myapp`) is enough. The launcher refuses the agent that `.autoloop/config` does not name, so switch like this:
  1. Stop the loop. In the isolated development environment, replace `.autoloop/config` with the other agent's file
     and commit only that change on the target branch.
  2. `.autoloop/` is normally outside `ALLOW` or in `DENY`, and every commit since the last deploy is checked. With the
     commit alone, the next cycle would stop with `needs-human`. Review the change on the host as described under
     [needs-human](docs/install-host.md#day-to-day), then push and deploy it with
     `~/bin/autodeploy.sh myapp --reviewed <SHA>`. This also brings production to that commit.
  3. Run `--check`, then start the other agent.
- **One workspace per agent.** Each needs its own deploy service (`myapp-codex`, `myapp-claude`) with its own `REPO` and
  `BARE`. A service refuses to deploy when the other agent has already moved the remote branch, so bring the
  other workspace up to date before using it.

#### Startup checks and recovery after interruption

```sh
./run.sh --project myapp --agent codex --check
./run.sh --project myapp --agent codex --diagnose
```

- `--check` starts no container. It checks the configuration, both directories, running loops, deployment,
  Docker, image and SELinux. The branch and working tree, container isolation, loop config and authentication
  remain `NOT CHECKED`. Exit 0 means `READY FOR LAUNCH` and 1 means `NOT READY`.
- `--diagnose` mounts the workspace and agent state read-only in a disposable container with networking disabled.
  It runs the shared startup checks, including project configuration and wrapper preflight. It prints a fixed
  reason for the first failure and marks later checks `NOT CHECKED`. It skips write access, authentication
  and quota checks. It sends no prompt and performs no recovery, sync or deployment. Exit 0 means the checks
  passed. A failed check, including a recoverable branch, returns 1. Use it separately from `--check`,
  `--cycles`, `--list-projects`, sync and import.

A normal launch can recover a leftover branch matching exactly `feat/autocycle-YYYYMMDD-HHMMSS-PID`.
Before switching, the isolated container holds the loop lock and verifies both conditions:

- HEAD and the configured target branch (default `main`) point to the same commit.
- There are no staged, unstaged or untracked changes, Git index lock or operations in progress
  such as merge, rebase or cherry-pick.

With hooks disabled, the launcher switches to the target and deletes the old branch with `git branch -d`.
It reports recovery once and continues into development and deployment. If a condition cannot be verified,
it stops. If deletion fails after switching, both branches remain. It never discards pending changes or removes
locks. Use `--diagnose` and preserve any changes or commits before restarting. Sync runs before startup with
`--sync-backlog`, and `--import-backlog` exits without launching. Neither recovers a branch during sync.

#### Moving from the environment variables

1. Copy the current values into `myapp.json`: `APP_WORKSPACE` → `workspace`, `AUTOLOOP_<AGENT>_STATE` → `state`,
   `AUTOLOOP_<AGENT>_IMAGE` → `image`. Directories, logins and labels stay as they are.
2. Run `--check`, then start with `--cycles 1`.
3. Remove the old `export` lines. They are ignored with `--project`, but still used without it.

To add another project, prepare its own workspace, state, image and deploy service as for the first one, then add one
file. On SELinux hosts, mount the new workspace and state together with `:Z` in one setup container. Do not mount directories of
different projects in the same container: they would get the same category. After an image rebuild, update `image`.

### Start automatically: `auto.sh`

Notices new tasks and starts the loop by itself. **Off by default**: it runs only for a project with its own settings
file. Codex only.

A systemd timer calls `./auto.sh NAME` every 10 minutes. One step imports new tasks and runs at most one cycle.

1. New commits on the configured `backlog/` branch are imported with the checks of `--import-backlog`.
2. With an unchecked item under `Next` in the deployed `BACKLOG.md`, one cycle starts. Otherwise the step ends.
   **Up to here only Git decides: without work there is no container and no Codex.**
3. The usage is read right before the start. At or above the ceiling, or if it cannot be read, nothing starts.

| Result | What happens next |
|---|---|
| success, no work | look again in 10 minutes |
| usage limit, or unknown usage | no Codex before the reset (1 hour if unknown, at most 6), then read it again. Nothing to do for you. **New tasks are still imported meanwhile** |
| a loop started by hand is using the project | try again in 10 minutes |
| interrupted with a finished cleanup (normal reboot, `systemctl stop`) | the next step uses no Codex: it recovers a leftover branch and checks that workspace, remote and production agree, then goes on. Twice in a row stops it. **A failure that was already known (check, import) comes first and stops it. So does a deployment cut off before it succeeded** |
| killed or power loss, result unknown | **stopped** |
| any other failure (verification, deploy, needs a human, login) | **stopped**: nothing starts until `--resume` |

#### Enable it

**Anyone who can write to `backlog/` can direct the agent without a confirmation, and the result reaches production.**
First list everything that needs a human (money, authentication, orders, CI, deployment) in `DENY` of the deploy
config. With an empty `DENY` nothing starts.

```sh
# 1. Update .autoloop/ in the workspace to this version and deploy it with --reviewed
# 2. Settings
install -d -m 700 ~/.config/autoloop/auto
install -m 600 host/config/auto.example.json ~/.config/autoloop/auto/myapp.json
# 3. Units. Change ExecStart if the checkout is not ~/ai-autodeploy-loop
install -m 644 host/systemd/autoloop@.service host/systemd/autoloop@.timer ~/.config/systemd/user/
systemctl --user daemon-reload
# 4. Try one step by hand, then enable the timer
./auto.sh myapp
systemctl --user enable --now autoloop@myapp.timer
```

| Setting | Default | Meaning |
|---|---|---|
| `branch` | required | the one `backlog/` branch to import |
| `max_runs` | 9 | cycles started within 5 hours (1 to 100) |
| `max_usage` | 80 | do not start when any window has reached this percentage (1 to 100) |

`max_runs` counts every run that sent something to Codex, also one that ran out of usage. A start refused before that is
not counted.

**Production can change while usage is awaited.** Importing tasks pushes and deploys `BACKLOG.md`, including the build or
restart of your deploy command. Undeployed `BACKLOG.md` changes already on main go out at that time too. Undeployed changes
to any other file stop it before a deployment. Use `--pause` to hold deployments as well.

A cycle can still pass the ceiling while it runs, and purchased credits may then be used. Keep no balance if you do not
want that.

#### Look at it and stop it

```sh
./auto.sh myapp --status    # state, reason, next time, runs and the last usage read
./auto.sh myapp --resume    # clear a stop after looking at its reason; the next step checks the workspace first
./auto.sh --pause           # no new steps for any project (--unpause to go on)
systemctl --user disable --now autoloop@myapp.timer
journalctl --user-unit 'autoloop@myapp'
```

`--pause` lets a running cycle finish. To stop it now: `systemctl --user stop autoloop@myapp.service`. That waits up to
6 minutes for cleanup and rollback. The records live in `~/.local/state/autoloop/` and never enter a container.

## Settings

Host: `~/.config/autodeploy/<name>.conf` (sourced as shell; see `host/config/example.conf`).

| Name | Required | Meaning |
|---|---|---|
| `REPO` | yes | the agent's workspace. The path unit watches `~/<name>/.deploy/request` (override it otherwise) |
| `PROD` | yes | the production clone; `DEPLOY_CMD` runs here |
| `BARE` | yes | the host-only bare repository; pushes happen from here |
| `ALLOW` | yes | paths that may change without review. `dir/` = everything below, no `/` = repository root only, with `/` = whole path |
| `GITLEAKS_IMAGE` | yes | pinned gitleaks image |
| `MIN_FREE_KB` | yes | minimum free disk space before building (else `needs-human`) |
| `DENY` | | paths that always need a human, even inside ALLOW. A pattern without `/` matches that name at any depth |
| `URL_CHECK_PATHS` | | git pathspecs where a new external URL means `needs-human` (empty = no check) |
| `DEPLOY_CMD` | | default `deploy/deploy.sh`; run in `PROD` as `DEPLOY_CMD <SHA>` (split on spaces; see below) |
| `BRANCH` / `REMOTE` | | default `main` / `origin` |
| `DISK_PATH` | | where to measure free space (default `/`) |
| `MAX_ATTEMPTS` | | tries per SHA (default 2) |
| `MIN_INTERVAL` | | minimum seconds between deploy attempts (default 60; a request that comes too early waits for the timer) |
| `STATE_DIR` | | lock and temp files (default `~/.local/state/autodeploy/<name>`; may be on a different file system from `REPO`) |
| `PRUNE_CMD` | | cleanup after success (default `docker builder prune -f --filter until=72h`, host-wide) |
| `GITLEAKS_CMD` | | replaces the gitleaks `docker run` (tests) |

`DEPLOY_CMD`, `PRUNE_CMD` and `GITLEAKS_CMD` are run **unquoted** (`exec $DEPLOY_CMD "$SHA"`), so a command with fixed
arguments works. The value is only split on spaces: shell syntax (`;` `|` `&&` `>` `$(...)`, backticks, quotes)
is **not** interpreted and becomes literal arguments, and arguments cannot contain spaces. Put anything more complex
in a script and point the setting at it. This is acceptable only because the config file lives on the host and only
you can write it; never derive these values from the workspace.

Loop: `.autoloop/config` in the repository (or `AUTOLOOP_CONFIG`; see `container/config.example`).

| Name | Required | Meaning |
|---|---|---|
| `AUTOLOOP_CYCLE_CMD` | yes | one cycle, run with `</dev/null`; must end by writing `.deploy/cycle.json` |
| `AUTOLOOP_VERIFY_CMD` | yes | verification, run with `</dev/null` at start and after every cycle |
| `AUTOLOOP_GUARD_FILES` | | repository paths to watch (default: Claude Code settings and instruction files, `.autoloop`) |
| `AUTOLOOP_GUARD_HOME_FILES` | | paths under `$HOME` to watch (default: `~/.claude` settings, agents, skills, commands, plugins) |
| `AUTOLOOP_GUARD_CLAUDE_JSON` | | also compare permission keys of `~/.claude.json` (default `yes`) |
| `AUTOLOOP_GUARD_CODEX` | | use the wrapper mode (`codex-cycle.sh`): watch the agent's policy inputs and use fixed loop diagnostics (default `no`, enabled in the Codex and Claude wrapper examples) |
| `AUTOLOOP_AGENT` | | agent for the wrapper mode: `codex` (default) or `claude` |
| `AUTOLOOP_CODEX_ISOLATION` | wrapper mode | must be `docker`: confirms that the wrapper runs only in the isolated container (both agents) |
| `AUTOLOOP_CODEX_TIMEOUT` | | wrapper mode: seconds for one agent run, for both agents (default 900) |
| `AUTOLOOP_NAME` / `AUTOLOOP_BRANCH` | | name used in messages / branch (default `main`) |
| `MAX_CYCLES` `RESULT_TIMEOUT` `POLL` | | environment variables (or `AUTOLOOP_*` in the config): 5 cycles, 1200 s, 10 s. With `run.sh`, `--cycles` sets the number of cycles; set the other two in the config |

The config file and `autoloop.sh` itself are always watched, whatever the lists say.

## Caveats

- **The first deploy after changing the deploy script runs the old one.** `autodeploy.sh` runs the deploy script
  of the commit currently in production; that script merges the new commit and so replaces itself. A change to the
  deploy script takes effect from the following deploy. (This is also why the example runs everything inside `main()`.)
- **Use `journalctl --user-unit`.** On some distributions (for example Oracle Linux), `journalctl --user -u autodeploy@myapp`
  shows nothing. `journalctl --user-unit 'autodeploy@myapp'` works.
- `fail` and `needs-human` mark a SHA as handled; it is not retried automatically. Fix the cause, then deploy it
  with `--reviewed`, or let the next cycle produce a new SHA.
- On a single small host, do not run several loops at once: builds share the CPU, memory and docker's disk.

## Development

Rules for agents working on this repository, including merging: [AGENTS.md](AGENTS.md) (Japanese).

```
make test     # or ./scripts/test.sh
make lint     # shellcheck on every *.sh (CI runs both on every push and pull request)
```

## License

MIT. See [LICENSE](LICENSE). Security reports: [SECURITY.md](SECURITY.md).
Repository: <https://github.com/mmottyy/ai-autodeploy-loop>
