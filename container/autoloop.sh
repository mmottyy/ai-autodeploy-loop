#!/bin/sh
# autoloop.sh: runs inside the dev container. Repeats one "cycle" (AUTOLOOP_CYCLE_CMD, e.g. `claude -p /autocycle`),
# each in a fresh process, re-verifies the result itself, and hands the SHA over to the host (host/bin/autodeploy.sh).
# It does not know what a cycle does. The contract is the file .deploy/cycle.json (see below).
#
#   container/autoloop.sh                 # run it inside tmux, from anywhere in the repository
#   MAX_CYCLES=1 container/autoloop.sh    # one cycle only
#
# Settings come from a config file in the repository (default .autoloop/config, or AUTOLOOP_CONFIG).
# See container/config.example. The config file and this script are always watched (see "guard" below).
#
# One cycle:
#   AUTOLOOP_CYCLE_CMD (stdin </dev/null) -> read .deploy/cycle.json (stop unless status is "ready")
#   -> run AUTOLOOP_VERIFY_CMD again here (do not trust the agent's own report)
#   -> write the SHA to .deploy/request -> wait for .deploy/result-<SHA> from the host -> next cycle if ok
# cycle.json: {"status": "ready|no-work|usage-limited|test-failed|needs-dependency|needs-human|error", "sha": "<40 hex, ready only>", ...}
# The cycle itself must never write .deploy/request or .deploy/result-*.
#
# Stops on: any status other than ready, failed verification, a deploy result other than ok, a timeout,
# a non-zero exit of the cycle command, MAX_CYCLES, and any change to the watched files
# (an agent can edit its own permission files; this is how we notice).
set -eu

log() {
  echo "[autoloop $(date '+%Y-%m-%d %H:%M:%S')] $*"
}

stop() {
  trap '' HUP INT TERM # the result is known; a late signal must not add "interrupted"
  echo                 # the output before may lack its last newline
  log "stopping: $1"
  if [ "${GUARD_CODEX:-no}" != yes ] && [ ! -L .deploy ] &&
    [ -f .deploy/cycle.json ] && [ ! -L .deploy/cycle.json ]; then
    log "cycle.json: $(cat .deploy/cycle.json)"
  fi
  exit "${2:-1}"
}

# A signal ends the run without a result. Say so only when nothing needs a human: the next start records
# new hashes and would no longer notice a watched file that changed in this run.
# shellcheck disable=SC2329 # called by the trap in main
interrupted() {
  trap '' HUP INT TERM
  echo # the output before may lack its last newline
  if [ -z "${BASE:-}" ] || [ "$(guard_hash)" = "$BASE" ]; then
    log "interrupted"
  else
    log "stopping: interrupted, and a watched file (permissions, instructions, config, this script) changed. A human should check"
  fi
  exit 130
}

is_sha() {
  case $1 in
    *[!0123456789abcdef]* | "") return 1 ;; # spelled out: no locale-dependent ranges
  esac
  [ "${#1}" -eq 40 ]
}

# Hash of a file, or of a directory with everything in it. A missing path is recorded as "absent", so
# creating a new file (e.g. a settings.local.json that widens permissions) is a change too.
# Names with spaces or newlines are handled.
hash_path() {
  if [ -d "$1" ] && [ ! -L "$1" ]; then
    echo "$1 dir"
    find "$1" \( -type f -o -type l \) -print0 2>/dev/null | LC_ALL=C sort -z | xargs -0 -r sha256sum 2>/dev/null || echo "$1 unreadable"
  elif [ -e "$1" ] || [ -L "$1" ]; then
    printf '%s ' "$1"
    sha256sum <"$1" 2>/dev/null || echo "unreadable"
  else
    echo "$1 absent"
  fi
}

# ~/.claude.json changes on every start (counters etc.), so only the permission-related keys are compared
claude_json_guard() {
  f=$HOME/.claude.json
  [ -e "$f" ] || {
    echo "$f absent"
    return
  }
  filter='{mcpServers, projects: ((.projects // {}) | map_values({allowedTools, mcpServers, enabledMcpjsonServers, disabledMcpjsonServers, enableAllProjectMcpServers}))}'
  jq -S "$filter" "$f" 2>/dev/null || {
    # It may have been half-written; wait once and read again
    sleep 1
    jq -S "$filter" "$f" 2>/dev/null || echo "$f unparsable"
  }
}

guard_hash() {
  if [ "$GUARD_CODEX" = yes ]; then
    codex_snapshot || return 1
  fi
  set -f
  for f in $GUARD_FILES; do
    hash_path "$f"
  done
  for f in $GUARD_HOME_FILES; do
    hash_path "$HOME/$f"
  done
  set +f
  # Always watched, whatever the config says: the config file itself and this script
  hash_path "$CONF"
  hash_path "$SELF"
  if [ "$GUARD_CLAUDE_JSON" = yes ]; then
    claude_json_guard
  fi
}

# Close stdin so that nothing in the command waits for (or reads) the terminal
verify() {
  sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null
}
run_cycle() {
  sh -c "$AUTOLOOP_CYCLE_CMD" </dev/null
}

json_field() { # json_field <file> <key>
  if [ "$GUARD_CODEX" = yes ] && [ "$1" = .deploy/cycle.json ]; then
    codex_report_field "$2"
    return
  fi
  jq -r --arg k "$2" '.[$k] // empty' "$1" 2>/dev/null
}

wait_result() { # wait_result <SHA> -> prints the result status (or "timeout")
  waited=0
  while [ "$waited" -lt "$RESULT_TIMEOUT" ]; do
    r=.deploy/result-$1
    if [ "$GUARD_CODEX" = yes ] && { [ -e "$r" ] || [ -L "$r" ]; }; then
      codex_result_status "$1"
      return
    fi
    if [ -f "$r" ] && [ ! -L "$r" ]; then
      json_field "$r" status
      return
    fi
    delay=$POLL
    if [ "$GUARD_CODEX" = yes ] && [ "$delay" -gt "$((RESULT_TIMEOUT - waited))" ]; then
      delay=$((RESULT_TIMEOUT - waited))
    fi
    sleep "$delay"
    waited=$((waited + delay))
  done
  echo timeout
}

load_config() {
  CONF=${AUTOLOOP_CONFIG:-.autoloop/config}
  if [ -L "$CONF" ] || [ ! -f "$CONF" ]; then
    echo "autoloop: config file $CONF is missing (or is a symlink). See container/config.example" >&2
    exit 2
  fi
  case $CONF in
    /*) ;;
    *) CONF=./$CONF ;;
  esac
  # shellcheck disable=SC1090 # the config path is only known at run time
  . "$CONF"
  if [ -z "${AUTOLOOP_CYCLE_CMD:-}" ] || [ -z "${AUTOLOOP_VERIFY_CMD:-}" ]; then
    echo "autoloop: $CONF must set AUTOLOOP_CYCLE_CMD and AUTOLOOP_VERIFY_CMD" >&2
    exit 2
  fi
  NAME=${AUTOLOOP_NAME:-<name>}
  BRANCH=${AUTOLOOP_BRANCH:-main}
  # Environment variables set when starting the loop win over the config file for these three
  MAX_CYCLES=${MAX_CYCLES:-${AUTOLOOP_MAX_CYCLES:-5}}
  RESULT_TIMEOUT=${RESULT_TIMEOUT:-${AUTOLOOP_RESULT_TIMEOUT:-1200}} # seconds to wait for the host
  POLL=${POLL:-${AUTOLOOP_POLL:-10}}                                 # seconds between checks
  # Files the agent must not change. "${VAR-default}": an explicitly empty value means "none"
  GUARD_FILES=${AUTOLOOP_GUARD_FILES-.claude CLAUDE.md CLAUDE.local.md AGENTS.md .mcp.json .autoloop}
  GUARD_HOME_FILES=${AUTOLOOP_GUARD_HOME_FILES-.claude/settings.json .claude/settings.local.json .claude/CLAUDE.md .claude/agents .claude/skills .claude/commands .claude/plugins/installed_plugins.json .claude/plugins/known_marketplaces.json .claude/plugins/cache}
  GUARD_CLAUDE_JSON=${AUTOLOOP_GUARD_CLAUDE_JSON:-yes}
  GUARD_CODEX=${AUTOLOOP_GUARD_CODEX:-no}
  if [ "$GUARD_CODEX" = yes ]; then
    # The wrapper mode (codex-cycle.sh) runs Codex or, with AUTOLOOP_AGENT=claude, Claude Code.
    AUTOLOOP_AGENT=${AUTOLOOP_AGENT:-codex}
    case $AUTOLOOP_AGENT in
      codex | claude) export AUTOLOOP_AGENT ;;
      *) stop "AUTOLOOP_AGENT must be codex or claude" 2 ;;
    esac
    CODEX_HOME=$(realpath -m -- "${CODEX_HOME:-$HOME/.codex}")
    case "$CODEX_HOME/" in
      "$top/"* | /) stop "CODEX_HOME must be outside the workspace" 2 ;;
    esac
    case "$top/" in
      "$CODEX_HOME/"*) stop "the workspace must be outside CODEX_HOME" 2 ;;
    esac
    if [ "$AUTOLOOP_AGENT" = codex ]; then
      [ -f "$CODEX_HOME/config.toml" ] || stop "Codex config.toml is missing" 2
    fi
    [ -z "$(git ls-files -- ':(glob)**/.codex/auth.json')" ] || stop "Codex credentials are tracked by Git" 2
    [ -z "$(git ls-files -- ':(glob)**/.claude/.credentials.json')" ] ||
      stop "Claude credentials are tracked by Git" 2
    # Give each run its own temporary directory.
    TMPDIR=$(mktemp -d /tmp/autoloop-codex.XXXXXX)
    trap 'rm -rf -- "$TMPDIR"' EXIT
    trap interrupted HUP INT TERM
    export TMPDIR
    export CODEX_HOME
    # Subscription logins only: API keys in the environment would switch billing and widen exposure.
    unset OPENAI_API_KEY CODEX_API_KEY CODEX_ACCESS_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
    [ -d .autoloop ] && [ ! -L .autoloop ] &&
      [ -f .autoloop/codex-cycle.sh ] && [ ! -L .autoloop/codex-cycle.sh ] ||
      stop "Codex cycle script must be a regular file in .autoloop" 2
    CODEX_CONTROL_SCRIPT=$SELF CODEX_LOOP_CONFIG=$CONF CODEX_GUARD_FILES=$GUARD_FILES
    export CODEX_CONTROL_SCRIPT CODEX_LOOP_CONFIG CODEX_GUARD_FILES
    CODEX_SOURCE_ONLY=yes
    # shellcheck source=container/codex-cycle.sh
    . ./.autoloop/codex-cycle.sh
    unset CODEX_SOURCE_ONLY
  fi
}

main() {
  SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
  top=$(git rev-parse --show-toplevel 2>/dev/null) || {
    echo "autoloop: run it inside the git repository" >&2
    exit 2
  }
  cd "$top"
  top=$(pwd -P)
  load_config
  [ ! -L .deploy ] || stop ".deploy is a symlink"
  mkdir -p .deploy
  if [ "$GUARD_CODEX" = yes ]; then
    codex_lock_workspace || stop "Codex workspace is locked or the lock is unsafe"
    codex_archive_stale_request || stop "could not archive the startup request"
    codex_request_absent || stop "an existing deploy request needs human review"
    if ! codex_positive_seconds "$POLL" || ! codex_positive_seconds "$RESULT_TIMEOUT"; then
      stop "POLL and RESULT_TIMEOUT must be positive integer seconds" 2
    fi
    if [ "$MAX_CYCLES" != 0 ] && ! codex_positive_seconds "$MAX_CYCLES"; then
      stop "MAX_CYCLES must be a nonnegative integer" 2
    fi
  fi
  BASE=$(guard_hash) || stop "could not record watched files"
  if [ "$GUARD_CODEX" = yes ]; then
    if [ "$AUTOLOOP_AGENT" = claude ]; then
      codex_preflight || stop "Claude Code preflight failed"
    else
      codex_preflight || stop "Codex preflight failed"
    fi
  fi
  log "started (MAX_CYCLES=$MAX_CYCLES). Recorded the hashes of the watched files"
  [ "$(git branch --show-current)" = "$BRANCH" ] || stop "not on $BRANCH"
  log "verifying $BRANCH before the first cycle"
  verify || stop "verification failed before the first cycle ($BRANCH is broken; a human fixes it)"

  cycle=0
  while :; do
    [ "$(guard_hash)" = "$BASE" ] || stop "a watched file (permissions, instructions, config, this script) changed. A human should check"
    if [ "$cycle" -ge "$MAX_CYCLES" ]; then
      stop "reached MAX_CYCLES ($MAX_CYCLES)" 0
    fi
    cycle=$((cycle + 1))

    [ "$(git branch --show-current)" = "$BRANCH" ] || stop "not on $BRANCH"
    [ -z "$(git status --porcelain)" ] || stop "uncommitted changes"

    if [ "$GUARD_CODEX" = yes ]; then
      if [ -n "${completed_request:-}" ]; then
        codex_archive_request "$completed_request" || stop "could not archive the completed request"
      fi
      codex_request_absent || stop "an existing deploy request needs human review"
    fi

    log "cycle $cycle: $AUTOLOOP_CYCLE_CMD"
    rm -f .deploy/cycle.json
    cycle_ok=yes
    run_cycle || cycle_ok=no
    current_guard=$(guard_hash) || stop "could not compare watched files"
    [ "$current_guard" = "$BASE" ] || stop "a watched file (permissions, instructions, config, this script) changed during the cycle. A human should check"
    [ "$cycle_ok" = yes ] || stop "the cycle command exited with an error"
    [ ! -L .deploy ] || stop ".deploy is a symlink"
    [ -f .deploy/cycle.json ] && [ ! -L .deploy/cycle.json ] || stop "no cycle.json (the cycle did not finish)"
    jq -es 'length == 1 and (.[0] | type == "object")' .deploy/cycle.json >/dev/null 2>&1 ||
      stop "invalid cycle.json"

    status=$(json_field .deploy/cycle.json status) || stop "invalid cycle.json"
    case $status in
      ready) ;;
      no-work) stop "nothing to do (the backlog is empty)" 0 ;;
      usage-limited)
        # 75 (EX_TEMPFAIL): nothing is broken, start again after the reset. The time comes from the
        # container, so only an exact UTC timestamp is repeated.
        resets_at=$(json_field .deploy/cycle.json resets_at) || resets_at=
        case $resets_at in
          [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z)
            stop "the agent usage limit is reached (resets at $resets_at)" 75 ;;
        esac
        stop "the agent usage limit is reached (reset time unknown)" 75 ;;
      test-failed) stop "tests kept failing" ;;
      needs-dependency) stop "a new dependency is needed (ask a human first)" ;;
      needs-human) stop "a human decision is needed" ;;
      error) stop "the cycle reported an error" ;;
      *)
        [ "$GUARD_CODEX" != yes ] || stop "invalid cycle status"
        stop "the cycle did not end with ready: ${status:-none}" ;;
    esac

    sha=$(json_field .deploy/cycle.json sha) || stop "invalid cycle.json"
    is_sha "$sha" || stop "the sha in cycle.json is not 40 hex digits"
    [ "$(git rev-parse "$BRANCH")" = "$sha" ] || stop "the sha in cycle.json is not the head of $BRANCH"
    [ "$(git branch --show-current)" = "$BRANCH" ] || stop "not on $BRANCH after the cycle"
    [ -z "$(git status --porcelain)" ] || stop "uncommitted changes after the cycle"

    log "verifying again in the loop"
    verify || stop "verification in the loop failed (the agent reported success)"
    # The tests that just ran are agent-written code; did they change a watched file?
    [ "$(guard_hash)" = "$BASE" ] || stop "a watched file changed during verification. A human should check"
    [ ! -L .deploy ] || stop ".deploy is a symlink"
    if [ "$(git branch --show-current)" != "$BRANCH" ] ||
      [ "$(git rev-parse HEAD)" != "$sha" ] ||
      [ -n "$(git status --porcelain)" ]; then
      stop "verification changed the branch, head or working tree"
    fi

    if [ -e ".deploy/result-$sha" ]; then
      stop "a result for $sha already exists (never deploy the same SHA twice)"
    fi
    if [ "$GUARD_CODEX" = yes ]; then
      codex_publish_request "$sha" || stop "could not publish a new deploy request"
    else
      tmp=$(mktemp .deploy/.request.XXXXXX)
      echo "$sha" >"$tmp"
      mv -f "$tmp" .deploy/request
    fi
    log "requested a deploy of $sha (waiting up to ${RESULT_TIMEOUT}s for the result)"

    result=$(wait_result "$sha") || stop "invalid deploy result"
    case $result in
      ok)
        if [ "$GUARD_CODEX" = yes ]; then
          completed_request=$sha
        fi
        log "deploy ok: $sha" ;;
      timeout) stop "no deploy result within ${RESULT_TIMEOUT}s (on the host: journalctl --user-unit 'autodeploy@$NAME')" ;;
      *)
        if [ "$GUARD_CODEX" = yes ]; then
          case $result in
            fail | needs-human) stop "deploy result is $result (check the host journal)" ;;
            *) stop "invalid deploy result" ;;
          esac
        fi
        stop "deploy result is $result: $(json_field ".deploy/result-$sha" reason)" ;;
    esac
  done
}

# Read the whole script before running it, so that edits to this file never take effect halfway through
main "$@"
exit 0
