#!/bin/sh
# autodeploy.sh: check the SHA that the dev container wrote to .deploy/request, then push it and deploy it.
# It holds no project-specific values. They come from ~/.config/autodeploy/<name>.conf (see host/config/example.conf).
# Started by the per-user systemd units autodeploy@<name>.path / .timer -> autodeploy@<name>.service.
# Install a reviewed copy to ~/bin/autodeploy.sh. Never run the copy inside the agent's workspace.
#
#   autodeploy.sh <name>                   ... handle .deploy/request (from systemd)
#   autodeploy.sh <name> --dry-run         ... checks only. No result file, no push, no deploy. Logs the verdict
#   autodeploy.sh <name> --reviewed <SHA>  ... a human reviewed the diff; deploy even if it touches paths outside ALLOW
#
# Contract:
# - Deploying means running DEPLOY_CMD <SHA> inside the production clone (PROD). Exit code 0 means success.
#   Image names, container names and rollback live in that command, not here.
# - The only interface with the dev container is $REPO/.deploy/: request (written by the container)
#   and result-<SHA> (written by this script).
#
# Safety rules:
# - The workspace ($REPO) is writable by the agent in the container. Apart from a file:// fetch into
#   the host-only bare repository ($BARE), never run git against $REPO (hooks, core.fsmonitor, ... would run here).
# - Proceed automatically only if the history since the last deploy is linear, every path changed by every
#   commit in it matches ALLOW and none matches DENY, no symlink or submodule changed, and no new external URL
#   appeared under URL_CHECK_PATHS. Anything else is needs-human.
# - Refuse a workspace whose .git is not a plain directory or uses alternates; fetch with fsck.
# - Check that the SHA is the workspace head before counting attempts or contacting the remote, and keep
#   MIN_INTERVAL seconds between attempts (a flood of made-up or real requests cannot flood the host or the remote).
# - Config values are validated (numbers, absolute paths, ref names); errors exit with 2. Nothing is inherited
#   from the environment.
# - Read the config file only if we own it and nobody else can write to it.
# - Accept only a 40-hex-digit SHA on the first line of request. Write results via a temp file + mv -T.
# - Result JSON contains fixed messages and numbers only (file names go to journald, not to the result).
set -eu

SHA=""
PREV=""
DONE=0
NAME=""
IMPORT_BRANCH=
SHARED=
MODE=request # request | dry-run | reviewed | sync

log() {
  echo "autodeploy${NAME:+[$NAME]}: $*"
}

usage() {
  echo "usage: autodeploy.sh <name> [--dry-run | --reviewed <SHA>]" >&2
  exit 2
}

# Character classes are spelled out (no ranges such as a-f), so the result does not depend on the locale
is_sha() {
  case $1 in
    *[!0123456789abcdef]* | "") return 1 ;;
  esac
  [ "${#1}" -eq 40 ]
}

# A git ref component we are willing to put into refspecs (no spaces, no "..", no leading "-")
is_ref_name() {
  case $1 in
    "" | -* | *..* | *[!-._/0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz]*) return 1 ;;
  esac
  return 0
}

is_uint() {
  case $1 in
    "" | *[!0123456789]*) return 1 ;;
  esac
  return 0
}

config_error() {
  log "config: $*" >&2
  exit 2
}

# Read the config: a regular file we own, not writable by group or others
load_config() {
  conf=$HOME/.config/autodeploy/$NAME.conf
  if [ -L "$conf" ] || [ ! -f "$conf" ]; then
    log "config file $conf is missing (or is a symlink)" >&2
    exit 2
  fi
  if [ "$(stat -c '%u' "$conf")" != "$(id -u)" ]; then
    log "config file is not owned by us; not reading it" >&2
    exit 2
  fi
  case $(stat -c '%a' "$conf") in
    *[2367]? | *[2367]) # group or others can write
      log "config file is writable by group or others; not reading it (chmod 600)" >&2
      exit 2
      ;;
  esac
  # Only the config file may set these (never inherit them from the environment)
  unset REPO PROD BARE ALLOW DENY URL_CHECK_PATHS GITLEAKS_IMAGE GITLEAKS_CMD MIN_FREE_KB DISK_PATH \
    MAX_ATTEMPTS MIN_INTERVAL STATE_DIR PRUNE_CMD DEPLOY_CMD BRANCH REMOTE
  # shellcheck disable=SC1090 # the config path is only known at run time
  . "$conf"

  val="" # set through eval below (shellcheck does not look inside eval)
  for v in REPO PROD BARE ALLOW GITLEAKS_IMAGE MIN_FREE_KB; do
    eval "val=\${$v:-}"
    if [ -z "$val" ]; then
      config_error "the config file does not set $v"
    fi
  done
  DENY=${DENY:-}
  URL_CHECK_PATHS=${URL_CHECK_PATHS:-}
  DISK_PATH=${DISK_PATH:-/}
  MAX_ATTEMPTS=${MAX_ATTEMPTS:-2}
  MIN_INTERVAL=${MIN_INTERVAL:-60}
  STATE_DIR=${STATE_DIR:-$HOME/.local/state/autodeploy/$NAME}
  PRUNE_CMD=${PRUNE_CMD:-docker builder prune -f --filter until=72h}
  GITLEAKS_CMD=${GITLEAKS_CMD:-}
  DEPLOY_CMD=${DEPLOY_CMD:-deploy/deploy.sh}
  BRANCH=${BRANCH:-main}
  REMOTE=${REMOTE:-origin}
  if ! is_ref_name "$BRANCH" || ! is_ref_name "$REMOTE"; then
    config_error "BRANCH or REMOTE contains characters we do not accept"
  fi
  # Numbers: a non-number would make the comparisons below silently false (and disable the check)
  for v in MIN_FREE_KB MAX_ATTEMPTS MIN_INTERVAL; do
    eval "val=\$$v"
    is_uint "$val" || config_error "$v must be a non-negative integer"
  done
  # Paths: absolute; BARE also goes into docker run -v, which splits on ":" and ","
  for v in REPO PROD BARE STATE_DIR DISK_PATH; do
    eval "val=\$$v"
    case $val in
      /*) ;;
      *) config_error "$v must be an absolute path" ;;
    esac
  done
  case $BARE in
    *[:,]*) config_error "BARE must not contain \":\" or \",\"" ;;
  esac
  if [ -n "$IMPORT_BRANCH" ]; then
    URL_CHECK_PATHS="BACKLOG.md $URL_CHECK_PATHS"
  fi
  if [ -z "$URL_CHECK_PATHS" ]; then
    log "note: URL_CHECK_PATHS is empty, so new external URLs are not checked" >&2
  fi
  REQ_DIR=$REPO/.deploy
  REQ=$REQ_DIR/request
  WS_REF=refs/autodeploy/workspace-$BRANCH
  UP_REF=refs/remotes/$REMOTE/$BRANCH
}

# Does the path match one of the patterns? "dir/" matches everything below it, a pattern without "/"
# matches files at the repository root only, anything else is matched against the whole path.
matches() { # matches <path> <space-separated patterns>
  set -f
  for p in $2; do
    case $p in
      */)
        case $1 in "$p"*)
          set +f
          return 0
          ;;
        esac
        ;;
      */*)
        # shellcheck disable=SC2254 # $p is meant to be a glob pattern
        case $1 in $p)
          set +f
          return 0
          ;;
        esac
        ;;
      *)
        # shellcheck disable=SC2254 # $p is meant to be a glob pattern
        case $1 in
          */*) ;;
          $p)
            set +f
            return 0
            ;;
        esac
        ;;
    esac
  done
  set +f
  return 1
}

# DENY is stricter than ALLOW: a pattern without "/" matches that file name at any depth
# (DENY="Dockerfile" also catches sub/Dockerfile), so a misplaced copy does not slip through.
is_denied() {
  if matches "$1" "$DENY"; then
    return 0
  fi
  base=${1##*/}
  [ "$base" = "$1" ] && return 1
  set -f
  for p in $DENY; do
    case $p in
      */*) ;;
      *)
        # shellcheck disable=SC2254 # $p is meant to be a glob pattern
        case $base in $p)
          set +f
          return 0
          ;;
        esac
        ;;
    esac
  done
  set +f
  return 1
}

is_allowed() {
  if is_denied "$1"; then
    return 1
  fi
  matches "$1" "$ALLOW"
}

# needs a human: stop with needs-human, unless a human already reviewed this SHA (--reviewed)
needs_review() { # needs_review <reason>
  if [ "$MODE" = reviewed ]; then
    log "--reviewed: a human reviewed this ($1), continuing"
  else
    finish needs-human "$1. Review, then deploy with --reviewed"
  fi
}

# Do not pass the flock fd (9) to children (an ssh master connection must not keep holding the lock)
bgit() {
  git --git-dir="$BARE" "$@" 9>&-
}

result_paths_ok() {
  [ ! -L "$REQ_DIR" ] && [ -d "$REQ_DIR" ] && [ ! -L "$final" ] && [ ! -d "$final" ]
}

# Write .deploy/result-<SHA>. status: ok | fail | needs-human. reason: fixed text and numbers only
write_result() {
  status=$1
  reason=$2
  DONE=1
  log "result: $status ($reason) sha=$SHA prev=$PREV"
  tmp=$(mktemp "$STATE_DIR/result.XXXXXXXXXX") || return 1
  staged=$REQ_DIR/.${tmp##*/}
  final=$REQ_DIR/result-$SHA
  # Complete the JSON on the host. Never open an agent-controlled path for writing
  # via redirection, even if we reserved the name with mktemp a moment earlier.
  if ! printf '{"sha":"%s","status":"%s","reason":"%s","prev":"%s","finished_at":"%s"}\n' \
    "$SHA" "$status" "$reason" "$PREV" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$tmp" ||
    ! chmod 644 "$tmp"; then
    rm -f -- "$tmp"
    log "could not prepare the result"
    return 1
  fi
  # Create a fresh inode under .deploy for its SELinux label, then rename locally.
  # Unlink a substituted destination before copying, never follow it.
  if ! result_paths_ok; then
    log "the result location looks wrong; not writing it (see the line above in journald)"
  elif ! (umask 022 && cp -T --remove-destination -- "$tmp" "$staged") ||
       ! result_paths_ok || [ -L "$staged" ] || [ ! -f "$staged" ] ||
       ! mv -fT -- "$staged" "$final"; then
    log "could not write the result"
    if [ ! -L "$REQ_DIR" ] && [ -d "$REQ_DIR" ]; then
      rm -f -- "$staged"
    fi
  fi
  rm -f -- "$tmp"
}

finish() {
  if [ "$MODE" = sync ]; then
    trap '' TERM INT HUP
    echo # the output before may lack its last newline
    log "backlog sync stopped: $2"
    exit 1
  fi
  if [ "$MODE" = dry-run ]; then
    # Never write a result for a real request in dry-run (it would mark the SHA as done forever)
    DONE=1
    log "dry-run verdict: $1 ($2) sha=$SHA prev=$PREV (no result file written)"
    exit 0
  fi
  write_result "$1" "$2"
  exit 0
}

# Leave a result even if we stop unexpectedly (so the loop in the container does not wait for its timeout)
# shellcheck disable=SC2329 # invoked via trap on_exit EXIT (line ~356)
on_exit() {
  code=$?
  if [ "$DONE" -eq 0 ] && [ -n "$SHA" ] && [ "$MODE" != dry-run ]; then
    write_result fail "autodeploy.sh stopped unexpectedly. Check journald" || true
  fi
  exit "$code"
}

# Sync only. The exit code alone tells the launcher what happened: 0 is done, 143 is "cut off, and nothing had
# failed", anything else is a failure. Never derive this from the log: the output of any command may end up
# in front of our lines. While $undecided exists, a command is running (or failed) whose result matters.
undecided=

# A deferred signal. The shell runs this right after the foreground command, before it looks at the result.
# (Do not use $? here: in bash it can still hold an older status.)
# shellcheck disable=SC2329 # invoked via trap
on_sync_signal() {
  if [ -n "$undecided" ] && [ -e "$undecided" ]; then
    finish fail "$(cat "$undecided")"
  fi
  exit 143
}

# Run a command whose failure decides the outcome. The reason is on disk before the command starts and goes away
# only after a good end, so that it also survives the death of this subshell.
decided() ( # decided <reason> <command...>
  reason=$1
  shift
  if [ "$MODE" = sync ]; then
    trap : TERM INT HUP # wait for the command; it gets the signal itself
    printf '%s\n' "$reason" >"$undecided" || exit 1
  fi
  exit_code=0
  "$@" || exit_code=$?
  case $1:$exit_code in
    # Cut off by the signal: harmless, except for a deployment. That may have failed and been in its rollback.
    deploy_production:129 | deploy_production:130 | deploy_production:143) ;;
    *:0 | *:129 | *:130 | *:143) [ "$MODE" != sync ] || rm -f -- "$undecided" ;;
  esac
  exit "$exit_code"
)

scan_secrets() (
  if [ -n "$GITLEAKS_CMD" ]; then
    set -f # split on spaces only; no glob expansion
    # shellcheck disable=SC2086 # split into command and arguments on purpose
    exec $GITLEAKS_CMD "$BARE" "$SHA" 9>&-
  fi
  exec docker run --rm -v "$BARE:/repo:ro" "$GITLEAKS_IMAGE" git /repo --redact -v --log-opts="$SHA" 9>&-
)

deploy_production() (
  # shellcheck disable=SC2086 # split into command and arguments on purpose
  set -f && cd "$PROD" && exec $DEPLOY_CMD "$SHA" 9>&-
)

# Read the first line of request (do not block if it was replaced by a FIFO). Logs go to stderr (journald)
read_request() {
  if [ -L "$REQ_DIR" ] || [ ! -d "$REQ_DIR" ]; then
    log ".deploy is missing (or is a symlink); nothing to do" >&2
    return 0
  fi
  if [ -L "$REQ" ] || [ ! -f "$REQ" ]; then
    log "request is missing (or not a regular file); nothing to do" >&2
    return 0
  fi
  timeout 5 head -c 200 "$REQ" 2>/dev/null | head -n 1 | tr -d '\r' || true
}

# Count attempts per SHA and give up after MAX_ATTEMPTS
count_attempt() {
  f=$STATE_DIR/attempts-$SHA
  n=$(cat "$f" 2>/dev/null || echo 0)
  n=$((n + 1))
  echo "$n" >"$f"
  if [ "$n" -gt "$MAX_ATTEMPTS" ]; then
    log "$SHA was tried $MAX_ATTEMPTS times without writing a result; giving up (a human should look)"
    DONE=1
    exit 0
  fi
}

# Unique external URLs (http:// https://) under URL_CHECK_PATHS at <rev>. Returns 1 if git grep fails.
# -a: treat files with NUL bytes as text (with -I, one NUL byte would hide a file from this check)
URL_RE='https?://[A-Za-z0-9._~:/?#@!$&*+,;=%-]+'
list_urls() { # list_urls <rev> <output file>
  rc=0
  set -f
  # shellcheck disable=SC2086 # the path list is split into words on purpose
  bgit grep -a -h -o -E "$URL_RE" "$1" -- $URL_CHECK_PATHS >"$2.raw" || rc=$?
  set +f
  # git grep exits 1 for "no match"; anything higher is an error
  if [ "$rc" -gt 1 ]; then
    rm -f "$2.raw"
    return 1
  fi
  LC_ALL=C sort -u "$2.raw" >"$2"
  rm -f "$2.raw"
}

# Only the launcher invokes this mode, holding the workspace and profile locks.
# Feed the pack to a separate offline container without the agent HOME.
sync_workspace() (
  pack=$(mktemp "$STATE_DIR/pack.XXXXXXXX")
  # A failed update must not leave with 143 either: set -e would pass that on before the signal is handled.
  trap 'rm -f -- "$pack"; [ ! -e "$undecided" ] || exit 1' EXIT
  trap : TERM INT HUP # wait for the container; the caller handles the signal
  printf '%s\n' "$PREV..$SHA" | bgit pack-objects --revs --stdout >"$pack"
  set --
  if [ "$level" != none ]; then
    set -- --security-opt "$level"
  fi
  if [ -n "$SHARED" ]; then
    verify_lock
    # Defer cancellation in this subshell until Git releases index.lock.
    # Keep docker exec outside the launcher's signal group so that cleanup
    # cannot remove the shared container mid-checkout.
    trap '' TERM INT HUP
    set -- setsid --wait docker --host unix:///var/run/docker.sock exec -i "$SHARED" /bin/sh
  else
    set -- docker --host unix:///var/run/docker.sock run --rm -i --pull=never --network=none \
      --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges "$@" \
      --user "$(id -u):$(id -g)" -w /workspace --env HOME=/tmp \
      --mount "type=bind,src=$REPO,dst=/workspace,bind-recursive=disabled" \
      --entrypoint /bin/sh "$image"
  fi
  # Any other end than success leaves the workspace in a state that nobody knows, also after a signal.
  echo "cannot update the workspace" >"$undecided"
  # shellcheck disable=SC2016 # positional arguments belong to the isolated shell
  "$@" -ec '
      stop() { echo "backlog sync stopped: $1" >&2; exit 1; }
      test ! -L .deploy && test -d .deploy || stop "invalid deployment directory"
      test ! -L .deploy/.codex-loop.lock || stop "invalid workspace lock"
      if [ -z "$4" ]; then
        exec 8>>.deploy/.codex-loop.lock
        flock -n 8 || stop "workspace locked"
      fi
      test "$(id -u)" != 0 || stop "root refused"
      test "$(git branch --show-current)" = "$1" || stop "wrong workspace branch"
      remotes=$(git remote) || stop "cannot inspect workspace"
      changes=$(git status --porcelain) || stop "cannot inspect workspace"
      test -z "$remotes" || stop "workspace has remotes"
      test -z "$changes" || stop "uncommitted workspace changes"
      head=$(git rev-parse HEAD) || stop "cannot inspect workspace"
      case "$head" in
        "$2"|"$3") ;;
        *)
          if test "$2" != "$3" && git merge-base --is-ancestor "$2" "$head"; then
            stop "unreleased workspace commits and upstream advanced; reconcile before retrying"
          fi
          stop "workspace history diverged" ;;
      esac
      git unpack-objects -q || stop "cannot unpack backlog"
      git -c core.hooksPath=/dev/null merge --ff-only "$3" || stop "cannot fast-forward workspace"
      test "$(git rev-parse HEAD)" = "$3" || stop "workspace HEAD mismatch"
    ' sync "$BRANCH" "$PREV" "$SHA" "$SHARED" <"$pack" 9>&-
  rm -f -- "$undecided"
)

main() {
  NAME=${1:-}
  case $NAME in
    "" | -* | *[!-0123456789abcdefghijklmnopqrstuvwxyz]*) usage ;;
  esac
  shift
  case ${1:-} in
    --sync-backlog|--import-backlog)
      if [ "$1" = --import-backlog ]; then
        [ "$#" -eq 5 ] && [ -n "$5" ] || usage
        IMPORT_BRANCH=$5
        # Only the checked preview goes to the terminal.
        exec 6>&1 1>&2
      else
        [ "$#" -eq 4 ] || usage
      fi
      MODE=sync
      # Defer termination until the foreground command (deploy: with its rollback) has finished.
      trap on_sync_signal TERM INT HUP
      workspace=$2
      image=$3
      level=$4
      ;;
    --dry-run) MODE=dry-run ;;
    --config)
      # For auto.sh: the settings exactly as this service uses them. Runs no check and changes nothing.
      MODE=config
      exec 6>&1 1>&2
      ;;
    --reviewed)
      MODE=reviewed
      SHA=${2:-}
      is_sha "$SHA" || usage
      ;;
    "") ;;
    *) usage ;;
  esac

  load_config
  if [ "$MODE" = config ]; then
    printf '%s\0' "$PROD" "$BARE" "$DENY" "$BRANCH" "$REMOTE" >&6
    exit 0
  fi
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  exec 9>"$STATE_DIR/lock"
  if ! flock -n 9; then
    [ "$MODE" != sync ] || finish fail "deployment busy"
    log "another autodeploy is running; nothing to do"
    exit 0
  fi

  # Forget attempt counters of old SHAs
  find "$STATE_DIR" -maxdepth 1 -name 'attempts-*' -mtime +30 -exec rm -f {} + 2>/dev/null || true

  if [ "$MODE" = sync ]; then
    marker=$STATE_DIR/sync-deploying
    rm -f -- "$STATE_DIR/sync-undecided" # we hold the lock, so this is a leftover
    undecided=$STATE_DIR/sync-undecided
    [ "$REPO" = "$workspace" ] || finish fail "workspace mismatch"
    changes=$(git -C "$PROD" status --porcelain)
    [ -z "$changes" ] || finish fail "dirty production checkout"
    # Never acknowledge, archive or displace a pending deployment.
    if [ -L "$REQ_DIR" ] || [ -L "$REQ" ]; then
      finish fail "unexpected request link"
    fi
    if [ -e "$REQ" ]; then
      pending=$(read_request)
      is_sha "$pending" && [ -f "$REQ_DIR/result-$pending" ] &&
        [ ! -L "$REQ_DIR/result-$pending" ] || finish fail "pending request"
    fi
  elif [ "$MODE" != reviewed ]; then
    line=$(read_request)
    if ! is_sha "$line"; then
      log "request is not a 40-digit lowercase hex SHA; ignoring it"
      exit 0
    fi
    SHA=$line
    if [ -e "$REQ_DIR/result-$SHA" ] || [ -L "$REQ_DIR/result-$SHA" ]; then
      log "$SHA was already handled"
      exit 0
    fi
  fi
  if [ "$MODE" != sync ]; then
    trap on_exit EXIT
    # dash does not run the EXIT trap when killed by a signal, so turn signals into exit
    trap 'exit 143' TERM INT HUP
    log "start: $SHA ($MODE)"

    if [ ! -d "$BARE" ]; then
      finish fail "the host-only bare repository does not exist. Check the installation steps"
    fi

    # 1. Take the workspace branch (fetch only; never run git inside the workspace).
    # First, so that a made-up SHA costs one local fetch: no attempt counter, no remote access.
    # Refuse a workspace whose object store borrows objects from elsewhere (alternates could pull other
    # repositories' objects on this host into what we push). Checked with test(1), not with git.
    if [ -L "$REPO/.git" ] || [ ! -d "$REPO/.git" ] || [ -e "$REPO/.git/objects/info/alternates" ] ||
      [ -L "$REPO/.git/objects/info/alternates" ] || [ -L "$REPO/.git/objects" ]; then
      finish fail "the workspace .git is not a plain directory, or it uses alternates. A human should check"
    fi
    if ! bgit -c fetch.fsckObjects=true fetch --quiet --no-tags --no-recurse-submodules "file://$REPO" "+refs/heads/$BRANCH:$WS_REF"; then
      finish fail "could not fetch the workspace branch"
    fi
    head_sha=$(bgit rev-parse --verify --quiet "$WS_REF^{commit}" || true)
    if [ "$head_sha" != "$SHA" ]; then
      log "the workspace branch head is $head_sha"
      finish fail "the SHA is not the head of the workspace branch"
    fi

    # Rate limit and attempt counter (requests only; dry-run and --reviewed are run by a human)
    if [ "$MODE" = request ]; then
      last=$STATE_DIR/last-attempt
      if [ "$MIN_INTERVAL" -gt 0 ] && [ -f "$last" ]; then
        age=$(($(date +%s) - $(stat -c %Y "$last")))
        if [ "$age" -lt "$MIN_INTERVAL" ]; then
          # No result: the request stays, and the timer picks it up later
          DONE=1
          log "the previous attempt was ${age}s ago (MIN_INTERVAL=$MIN_INTERVAL); leaving the request for later"
          exit 0
        fi
      fi
      count_attempt
      touch "$last"
    fi

  fi

  if [ -n "$IMPORT_BRANCH" ]; then
    import_backlog
  else
    process_revision
  fi
}

check_space() {
  # 0. Free disk space (before building; a human cleans up if it is low)
  free_kb=$(df -Pk "$DISK_PATH" 2>/dev/null | awk 'NR==2 {print $4}')
  case $free_kb in
    "" | *[!0123456789]*) finish needs-human "could not check free disk space" ;;
  esac
  if [ "$free_kb" -lt "$MIN_FREE_KB" ]; then
    finish needs-human "only $((free_kb / 1024))MB of free disk space ($((MIN_FREE_KB / 1024))MB required). Clean up, e.g. check docker system df"
  fi
}

check_revision() {
  if ! bgit merge-base --is-ancestor "$PREV" "$SHA"; then
    finish needs-human "the production commit is not an ancestor of the SHA"
  fi
  # 3a. Linear history only (a merge can bring in a second parent with history we never compared)
  if ! merges=$(bgit rev-list --min-parents=2 "$PREV..$SHA"); then
    finish fail "could not list the commits since the last deploy"
  fi
  if [ -n "$merges" ]; then
    log "merge commits since the last deploy:"
    printf '%s\n' "$merges" | sed 's/^/  /'
    needs_review "merge commits since the last deploy"
  fi
  # 3b. Symbolic links and submodules (gitlinks): their targets are not covered by the path check
  if ! raw=$(bgit log --raw --no-renames --no-abbrev --format= "$PREV..$SHA"); then
    finish fail "could not list the changes since the last deploy"
  fi
  links=$(printf '%s\n' "$raw" | grep -E '^:(120000|160000) |^:[0-7]{6} (120000|160000) ' || true)
  if [ -n "$links" ]; then
    log "symbolic links or submodules changed:"
    printf '%s\n' "$links" | sed 's/^/  /'
    needs_review "symbolic links or submodules changed"
  fi
  # 3c. Every changed path of every commit must be in ALLOW (and not in DENY).
  # -z lists every file; --no-renames checks both sides of a rename. If listing fails, do not let it through.
  difffile=$(mktemp "$STATE_DIR/diff.XXXXXX")
  if ! commits=$(bgit rev-list --reverse "$PREV..$SHA"); then
    rm -f "$difffile"
    finish fail "could not list the commits since the last deploy"
  fi
  for c in $commits; do
    if ! bgit diff --name-only -z --no-renames "$c^" "$c" >>"$difffile"; then
      rm -f "$difffile"
      finish fail "could not list the changes since the last deploy"
    fi
  done
  # A newline anywhere in the NUL-separated list means a file name contains one: needs a human
  newlines=$(tr -cd '\n' <"$difffile" | wc -c)
  names=$(tr '\000' '\n' <"$difffile" | LC_ALL=C sort -u)
  rm -f "$difffile"
  outside=""
  if [ "$newlines" -ne 0 ]; then
    outside="(a file name containing a newline)"
  else
    outside=$(printf '%s\n' "$names" | while IFS= read -r f; do
      [ -z "$f" ] && continue
      is_allowed "$f" || printf '%s\n' "$f"
    done)
  fi
  if [ -n "$outside" ]; then
    log "changes outside the allowlist (or in the denylist):"
    printf '%s\n' "$outside" | sed 's/^/  /'
    needs_review "files outside the allowlist changed"
  fi

  if [ "$MODE" = sync ]; then
    if [ "$PREV" = "$SHA" ] && [ "$retry" = no ]; then
      return 0
    fi
    [ "$PREV" = "$SHA" ] || [ "$names" = BACKLOG.md ] || finish fail "expected only BACKLOG.md"
    entry=$(bgit ls-tree "$SHA" -- BACKLOG.md)
    case $entry in
      "100644 blob "*) ;;
      *) finish fail "expected a regular backlog file" ;;
    esac
  fi

  # 4. No new external URLs (only under URL_CHECK_PATHS)
  if [ -n "$URL_CHECK_PATHS" ]; then
    u_old=$STATE_DIR/urls-prev
    u_new=$STATE_DIR/urls-new
    if ! list_urls "$PREV" "$u_old" || ! list_urls "$SHA" "$u_new"; then
      rm -f "$u_old" "$u_new"
      finish fail "could not check external URLs"
    fi
    added=$(LC_ALL=C comm -13 "$u_old" "$u_new")
    rm -f "$u_old" "$u_new"
    if [ -n "$added" ]; then
      log "new external URLs:"
      printf '%s\n' "$added" | sed 's/^/  /'
      if [ "$MODE" = sync ]; then
        finish needs-human "new external URLs require review"
      fi
      needs_review "new external URLs (http:// https://) appeared"
    fi
  fi

  # 5. Secret scanning (all history up to the SHA)
  no_scan="gitleaks found a secret (or could not run). Nothing was pushed"
  decided "$no_scan" scan_secrets || finish fail "$no_scan"
}

process_revision() {
  check_space
  # 2. Did someone push to the remote first? (the remote branch must be an ancestor of what we push)
  if ! bgit fetch --quiet --no-tags "$REMOTE" "+refs/heads/$BRANCH:$UP_REF"; then
    finish fail "could not fetch the branch from the remote"
  fi
  if [ "$MODE" = sync ]; then
    SHA=$(bgit rev-parse --verify "$UP_REF^{commit}")
    is_sha "$SHA" || finish fail "invalid upstream commit"
    if [ -n "${1:-}" ] && [ "$SHA" != "$1" ]; then
      finish fail "upstream changed during import"
    fi
    upstream=$SHA
    retry=no
    if [ -e "$marker" ] || [ -L "$marker" ]; then
      [ -f "$marker" ] && [ ! -L "$marker" ] || finish fail "invalid sync marker"
      SHA=$(cat "$marker")
      if ! is_sha "$SHA" || ! bgit merge-base --is-ancestor "$SHA" "$upstream"; then
        finish fail "invalid sync marker"
      fi
      retry=yes
    fi
  elif ! bgit merge-base --is-ancestor "$UP_REF" "$SHA"; then
    finish needs-human "the remote branch has commits we do not have. Merge them in, then deploy by hand"
  fi

  # 3. What changed since the last deploy. Everything pushed is checked, not only the end result:
  #    every commit in PREV..SHA, so a file added and removed again on the way is seen too.
  PREV=$(git -C "$PROD" rev-parse HEAD 9>&-)
  # A normal deployment may have passed an interrupted sync. Equality still
  # needs a retry: the failed command itself may have moved production HEAD.
  if [ "$MODE" = sync ] && [ "$retry" = yes ] && [ "$PREV" != "$SHA" ] &&
    bgit merge-base --is-ancestor "$SHA" "$PREV" &&
    bgit merge-base --is-ancestor "$PREV" "$upstream"; then
    rm -- "$marker"
    SHA=$upstream
    retry=no
  fi
  check_revision
  if [ "$MODE" = dry-run ]; then
    finish dry-run "checks only; nothing was pushed or deployed"
  fi

  # 6. Push (an explicit SHA, never a force push)
  if [ "$MODE" = sync ]; then
    sync_workspace
    if [ "$PREV" = "$SHA" ] && [ "$retry" = no ]; then return 0; fi
    # Keep this evidence across an interrupted deploy even if PROD already moved.
    staged=$(mktemp "$STATE_DIR/sync-deploying.XXXXXXXX")
    printf '%s\n' "$SHA" >"$staged"
    mv -fT -- "$staged" "$marker"
  elif ! bgit push --quiet "$REMOTE" "$SHA:refs/heads/$BRANCH"; then
    finish fail "push failed"
  fi

  # 7. Deploy (contract: DEPLOY_CMD <SHA> in PROD exits 0 on success and rolls back by itself on failure)
  # DEPLOY_CMD comes from the host-only config. It is split on spaces on purpose (fixed arguments are fine);
  # set -f stops glob expansion against file names in PROD, and shell syntax in it is never interpreted.
  no_deploy="deploy failed; check the private sync log"
  if ! decided "$no_deploy" deploy_production; then
    [ "$MODE" != sync ] || finish fail "$no_deploy"
    finish fail "deploy failed (the deploy command should have rolled back). Check journald"
  fi

  if [ "$MODE" = sync ]; then
    [ "$(git -C "$PROD" rev-parse HEAD)" = "$SHA" ] || finish fail "production HEAD mismatch"
    rm -- "$marker"
    [ "$upstream" = "$SHA" ] || finish fail "deployment recovered; rerun sync for newer upstream"
    log "backlog synced at $SHA"
    return 0
  fi

  # 8. Write the ok result first, then prune old build cache (a slow or failing prune keeps the result ok)
  write_result ok "pushed and deployed"
  set -f
  # shellcheck disable=SC2086 # split into command and arguments on purpose
  timeout 300 $PRUNE_CMD 9>&- || log "could not prune the build cache (the deploy itself succeeded)"
  set +f
  exit 0
}

local_docker() {
  docker --host unix:///var/run/docker.sock "$@" 9>&-
}

verify_lock() {
  local_docker exec "$SHARED" /bin/sh -ec 'test .deploy/.codex-loop.lock -ef /proc/1/fd/8' ||
    finish fail "workspace lock lost"
}

cleanup_import() {
  trap '' TERM INT HUP # the exit code is decided; a signal must neither change it nor cut this short
  if [ -s "$scratch/cid" ]; then
    if local_docker rm -f "$(cat "$scratch/cid")" >/dev/null 2>&1; then
      wait "$holder" || :
    fi
  fi
  rm -rf -- "$scratch"
}

start_import() {
  scratch=$(mktemp -d "$STATE_DIR/import.XXXXXXXX")
  trap cleanup_import EXIT
  set --
  if [ "$level" != none ]; then set -- --security-opt "$level"; fi
  # Only the launcher holds the write end. Even SIGKILL closes it, so read
  # gets EOF and the disposable container releases the loop lock.
  exec 5<&0 0</dev/null
  # shellcheck disable=SC2016 # runs inside the isolated container
  docker --host unix:///var/run/docker.sock run --rm -i --pull=never --network=none \
    --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges "$@" \
    --user "$(id -u):$(id -g)" -w /workspace --env HOME=/tmp \
    --mount "type=bind,src=$REPO,dst=/workspace,bind-recursive=disabled" \
    --cidfile "$scratch/cid" --entrypoint /bin/sh "$image" -ec '
      test "$(id -u)" != 0
      test -d .deploy && test ! -L .deploy || exit 1
      test ! -L .deploy/.codex-loop.lock
      exec 8>>.deploy/.codex-loop.lock
      test "$(stat -c %h .deploy/.codex-loop.lock)" = 1
      flock -n 8
      echo ready
      read -r unused || :
    ' <&5 5<&- 9>&- >"$scratch/ready" &
  holder=$!
  exec 5<&-
  while ! grep -qx ready "$scratch/ready" 2>/dev/null; do
    kill -0 "$holder" 2>/dev/null || finish fail "could not lock workspace; check the private log"
    sleep 0.1
  done
  SHARED=$(cat "$scratch/cid")
  verify_lock
}

remote_tip() {
  refs=$(bgit ls-remote --exit-code --refs "$REMOTE" "refs/heads/$1")
  [ "$refs" = "$(printf '%s\trefs/heads/%s' "$2" "$1")" ] ||
    finish fail "upstream changed during import"
}

import_backlog() {
  case $IMPORT_BRANCH in backlog/?*) ;; *) usage ;; esac
  [ "$IMPORT_BRANCH" != "$BRANCH" ] || usage
  git check-ref-format "refs/heads/$IMPORT_BRANCH" || usage
  # Refuse split push destinations and multiple URLs. A configured mirror
  # must never publish the candidate ref along with our single commit.
  fetch_url=$(bgit remote get-url --all "$REMOTE")
  push_url=$(bgit remote get-url --push --all "$REMOTE")
  case $fetch_url in
    ""|*'
'*) finish fail "ambiguous import remote" ;;
  esac
  [ "$fetch_url" = "$push_url" ] || finish fail "ambiguous import remote"
  start_import
  process_revision
  base_tip=$SHA
  remote_tip "$BRANCH" "$base_tip"
  candidate_ref=refs/autodeploy/import-candidate
  bgit -c fetch.fsckObjects=true fetch --quiet --no-tags --no-recurse-submodules "$REMOTE" \
    "+refs/heads/$IMPORT_BRANCH:$candidate_ref" || finish fail "cannot fetch backlog candidate"
  candidate=$(bgit rev-parse --verify "$candidate_ref^{commit}")
  check_space
  SHA=$(decided "invalid backlog changes" python3 -I "$(dirname "$0")/backlog.py" \
    "$BARE" "$base_tip" "$candidate" "$scratch/report")
  is_sha "$SHA" || finish fail "invalid backlog changes"
  if [ "$SHA" != "$base_tip" ]; then
    PREV=$base_tip
    retry=no
    check_revision
  fi
  remote_tip "$IMPORT_BRANCH" "$candidate"
  remote_tip "$BRANCH" "$base_tip"
  verify_lock
  # The tip that was really checked. The caller must not guess it from an earlier look at the remote.
  printf 'tip=%s\n' "$candidate" >&6
  cat "$scratch/report" >&6
  if [ "$SHA" != "$base_tip" ]; then
    decided "backlog push failed" bgit -c "remote.$REMOTE.mirror=false" -c push.followTags=false push --recurse-submodules=no --quiet "$REMOTE" "$SHA:refs/heads/$BRANCH" ||
      finish fail "backlog push failed"
    published=$SHA
    process_revision "$published"
    remote_tip "$BRANCH" "$published"
  fi
  verify_lock
}

main "$@"
