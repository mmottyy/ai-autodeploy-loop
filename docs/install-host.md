# Installing the host side

The host side is `host/bin/autodeploy.sh` plus three systemd **user** template units. The instance name is the
project name, so one copy of the script and units serves every project on the host; each project only adds a
config file, a deploy key, and a bare repository.

Example values used below: host user `deploy` (home `/home/deploy`), project `myapp`, workspace `~/myapp`
(bind-mounted into the dev container), production clone `/srv/myapp`, repository `git@github.com:<owner>/<repo>.git`.

```
N=myapp
B=$HOME/.local/share/autodeploy/$N.git    # host-only bare repository
P=/srv/myapp                              # production clone (PROD)
```

`N` may contain only `[a-z0-9-]` (it becomes the systemd instance name and the config file name).

## 1. Check users and file systems

The dev container's user must look like the owner of the workspace on the host, so the container can write
`.deploy/request` and the host can write `.deploy/result-*`.

```
id "$(whoami)"
stat -c '%u:%g %n' ~/"$N" ~/"$N"/.git
docker info -f '{{.SecurityOptions}}'    # no rootless / userns entries expected
git --version                            # 2.39 or newer
mkdir -p ~/.local/state && stat -c '%d %n' ~/.local/state ~/"$N"   # same device number (results are moved with mv -T)
docker info -f '{{.DockerRootDir}}'      # on another partition? set DISK_PATH to it
```

If the uid differs, or docker runs rootless / with userns-remap, stop here and decide how `.deploy/` gets shared
(for example ACLs) before going on.

## 2. A deploy key for this repository only

systemd services cannot use your ssh-agent, so use a dedicated key without a passphrase. Make it a
**deploy key of this one repository** (not an account key), so a leak affects only this repository.

```
ssh-keygen -t ed25519 -N '' -C "autodeploy-$N" -f ~/.ssh/autodeploy_"$N"
cat ~/.ssh/autodeploy_"$N".pub
```

On GitHub: the repository's Settings -> Deploy keys -> Add deploy key, with "Allow write access".

## 3. The host-only bare repository

```
mkdir -p ~/.local/share/autodeploy
git init --bare "$B"
git --git-dir="$B" remote add origin git@github.com:<owner>/<repo>.git
git --git-dir="$B" config core.sshCommand "ssh -i $HOME/.ssh/autodeploy_$N -o IdentitiesOnly=yes"
git --git-dir="$B" fetch origin '+refs/heads/main:refs/remotes/origin/main'   # must work
```

## 4. Let the production clone fetch with the same key

If your deploy command fetches in the production clone (the example does), make that work from systemd too:

```
git -C "$P" config core.sshCommand "ssh -i $HOME/.ssh/autodeploy_$N -o IdentitiesOnly=yes"
git -C "$P" fetch origin   # must work
```

## 5. Install the script, the units and the config

Install from a checkout of **this** repository that you reviewed (pin a commit or tag). Never copy them from the
agent's workspace: the agent can change files there after you looked at them.

```
git clone https://github.com/<owner>/ai-autodeploy-loop.git ~/src/ai-autodeploy-loop
cd ~/src/ai-autodeploy-loop && git log -1      # the commit you reviewed
mkdir -p ~/bin ~/.config/systemd/user ~/.config/autodeploy && chmod 700 ~/.config/autodeploy
install -m 755 host/bin/autodeploy.sh ~/bin/autodeploy.sh
install -m 644 host/systemd/autodeploy@.service host/systemd/autodeploy@.path host/systemd/autodeploy@.timer ~/.config/systemd/user/
[ -e ~/.config/autodeploy/"$N".conf ] || install -m 600 host/config/example.conf ~/.config/autodeploy/"$N".conf
${EDITOR:-vi} ~/.config/autodeploy/"$N".conf
```

Set at least `REPO`, `PROD`, `BARE`, `ALLOW`, `DENY`, `URL_CHECK_PATHS`, `GITLEAKS_IMAGE`, `MIN_FREE_KB`, and
`DEPLOY_CMD` if your deploy command is not `deploy/deploy.sh`. Every setting is explained in the example.

If the workspace is not `~/<name>`, point the path unit at it (same directory as `REPO`):

```
systemctl --user edit "autodeploy@$N.path"
# [Path]
# PathChanged=
# PathChanged=/home/deploy/work/myapp/.deploy/request
```

## 6. Dry run (no push, no deploy, no result file)

```
git --git-dir="$B" fetch "file://$HOME/$N" '+refs/heads/main:refs/autodeploy/workspace-main'
SHA=$(git --git-dir="$B" rev-parse refs/autodeploy/workspace-main)
mkdir -p ~/"$N"/.deploy
echo "$SHA" > ~/"$N"/.deploy/request
~/bin/autodeploy.sh "$N" --dry-run      # the last line shows "dry-run verdict: ..."
rm ~/"$N"/.deploy/request
```

`--dry-run` writes no result and does not count as an attempt, so the real request is not marked as handled.
If the commits since production touch files outside ALLOW (for example while you are setting this up),
`needs-human` with the list of files is the right answer. gitleaks and push run for the first time in the next step.

## 7. First deploy by hand (as a reviewed deploy)

```
PREV=$(git -C "$P" rev-parse HEAD)
git --git-dir="$B" log --oneline "$PREV..$SHA"
git --git-dir="$B" diff "$PREV" "$SHA"          # review it
~/bin/autodeploy.sh "$N" --reviewed "$SHA"      # gitleaks -> push -> DEPLOY_CMD <SHA>
```

## 8. Enable the units

```
sudo loginctl enable-linger "$(whoami)"   # keep user units running while logged out (once per host)
systemctl --user daemon-reload
systemctl --user enable --now "autodeploy@$N.path" "autodeploy@$N.timer"
systemctl --user list-timers "autodeploy@$N.timer"
journalctl --user-unit "autodeploy@$N" -n 50
```

The path unit starts the service when `.deploy/request` changes. The timer starts it every 5 minutes as a safety
net, in case the path unit missed a change; a request that already has a result makes the script exit at once.

## Day to day

- Logs: `journalctl --user-unit "autodeploy@$N"` (on Oracle Linux and similar, `journalctl --user -u` shows nothing).
- Stop: `systemctl --user disable --now "autodeploy@$N.path" "autodeploy@$N.timer"`.
- `systemctl --user status "autodeploy@$N"` fails (exit 2) only for configuration errors (missing or unsafe config,
  missing required values, invalid name). `fail` and `needs-human` are normal exits; read the `result:` line in the
  journal or `.deploy/result-<SHA>`.
- **needs-human**: read the reason, review in the bare repository (never run git in the workspace), then deploy:
  ```
  git --git-dir="$B" fetch "file://$HOME/$N" '+refs/heads/main:refs/autodeploy/workspace-main'
  SHA=$(git --git-dir="$B" rev-parse refs/autodeploy/workspace-main)
  PREV=$(git -C "$P" rev-parse HEAD)
  git --git-dir="$B" log --oneline "$PREV..$SHA"
  git --git-dir="$B" diff "$PREV" "$SHA"
  ~/bin/autodeploy.sh "$N" --reviewed "$SHA"
  ```
- A SHA with a `fail` or `needs-human` result is handled and not retried. After fixing the cause, deploy it with
  `--reviewed` (otherwise a change can stay out of production while the loop has stopped with `no-work`).
- Low disk space: check `docker system df`, clean up, then `--reviewed`.
- The remote was ahead (someone pushed): merge those commits into the workspace from inside the container
  (not on the host). That gives a new SHA; restart the loop.
- Updating this tool: review the new version, re-run step 5, then `systemctl --user daemon-reload`.

## Limits to keep in mind

- The URL check sees only literal `http://` / `https://` strings. URLs that are split, built at run time,
  compressed or encoded are missed. Treat it as a tripwire behind a strict CSP, not as the defense itself.
  Files containing NUL bytes are searched as text too.
- The config file is sourced as shell, which is why the script insists that you own it and that nobody else can
  write to it. Keep `~/.config/autodeploy` at mode 700.
- gitleaks misses secrets marked `gitleaks:allow`, secrets in files it treats as binary, and secrets hidden on purpose.
- The agent can write `.deploy/request` without the loop. All host checks still apply, but the loop's verification
  is skipped: run the tests in the production build. The agent can also forge a result and make the loop continue.
- `PRUNE_CMD`'s default prunes docker's build cache for the whole host (entries older than 72 h).
- A request is checked against the workspace head before anything else, then `MIN_INTERVAL` applies. A request that
  arrives too early gets no result and is picked up by the timer later.
- A tiny race remains between checking `.deploy/` (not a symlink) and writing the result. The file name and the
  content are fixed, so at worst a small fixed JSON file lands elsewhere.
