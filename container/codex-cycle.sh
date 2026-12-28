#!/bin/sh
# Runs in the dev container, via AUTOLOOP_CYCLE_CMD. Only the wrapper writes cycle.json.
# The agent only edits the working tree. AUTOLOOP_AGENT selects it: codex (default) or claude (Claude Code).
# Git writes, BACKLOG.md, the secret scan, the fast-forward and cycle.json stay in this script for both.

# Source once at loop startup so post-cycle checks use the original functions.
autoloop_agent() {
  case ${AUTOLOOP_AGENT:-codex} in
    codex | claude) printf '%s\n' "${AUTOLOOP_AGENT:-codex}" ;;
    *) return 1 ;;
  esac
}

codex_policy_path() {
  if [ ! -e "$1" ] && [ ! -L "$1" ]; then
    printf 'absent %s\n' "$1"
    return
  fi
  find "$1" \( -type d -printf 'dir %m %p\n' \) -o \
    \( -type f -links 1 -printf 'file %m %p\n' -exec sha256sum -- {} + \) -o -exec false {} +
}

codex_guard() (
  # Auth, sessions, history, SQLite state and logs may change normally.
  set -f
  for path in ${CODEX_GUARD_FILES:-}; do
    codex_policy_path "$path" || exit 1
  done
  set +f
  for path in .autoloop .git/config .git/hooks .git/info/attributes \
    "${CODEX_CONTROL_SCRIPT:-.autoloop/autoloop.sh}" "${CODEX_LOOP_CONFIG:-.autoloop/config}" \
    "$HOME/.agents" /etc/codex \
    "$CODEX_HOME"/config.toml "$CODEX_HOME"/*.config.toml "$CODEX_HOME"/requirements.toml \
    "$CODEX_HOME"/AGENTS.md "$CODEX_HOME"/AGENTS.override.md "$CODEX_HOME"/rules \
    "$CODEX_HOME"/skills "$CODEX_HOME"/agents "$CODEX_HOME"/hooks.json \
    "$CODEX_HOME"/prompts "$CODEX_HOME"/plugins "$CODEX_HOME"/.agents \
    /etc/claude-code "$HOME"/.claude/settings.json "$HOME"/.claude/settings.local.json \
    "$HOME"/.claude/CLAUDE.md "$HOME"/.claude/agents "$HOME"/.claude/skills \
    "$HOME"/.claude/commands "$HOME"/.claude/output-styles "$HOME"/.claude/rules; do
    codex_policy_path "$path" || exit 1
  done
  find . \( -path './.git' -o -path './.deploy' \) -prune -o \
    \( -name AGENTS.md -o -name AGENTS.override.md -o -name .gitattributes \
       -o -name .codex -o -path '*/.codex/*' -o -name .agents -o -path '*/.agents/*' \
       -o -name CLAUDE.md -o -name CLAUDE.local.md -o -name .mcp.json \
       -o -name .claude -o -path '*/.claude/*' \) \
    \( -type d -printf 'dir %m %p\n' -o \
       -type f -links 1 -printf 'file %m %p\n' -exec sha256sum -- {} + -o -exec false {} + \)
)

codex_snapshot() {
  policy=$(codex_guard 2>/dev/null) || return 1
  printf '%s\n' "$policy" | LC_ALL=C sort | sha256sum
}

codex_positive_seconds() {
  case $1 in "" | 0* | *[!0123456789]*) return 1 ;; esac
  [ "${#1}" -le 9 ]
}

codex_check_docker() (
  [ "${AUTOLOOP_CODEX_ISOLATION:-}" = docker ] ||
    fail "set AUTOLOOP_CODEX_ISOLATION=docker to opt in to the Docker-only Codex mode"
  [ -f "/.dockerenv" ] || fail "Docker container marker /.dockerenv is missing"
  awk '
    $1 == "Uid:" { nonroot = $3 ~ /^[1-9][0-9]*$/ }
    $1 == "CapPrm:" { permitted = $2 ~ /^0+$/ }
    $1 == "CapEff:" { effective = $2 ~ /^0+$/ }
    $1 == "CapBnd:" { bounding = $2 ~ /^0+$/ }
    $1 == "NoNewPrivs:" { no_new_privs = $2 == 1 }
    $1 == "Seccomp:" { seccomp_filter = $2 == 2 }
    END { exit !(nonroot && permitted && effective && bounding && no_new_privs && seccomp_filter) }
  ' /proc/self/status ||
    fail "Docker isolation check requires non-root, no capabilities, no-new-privileges and a seccomp filter"
)

codex_cli() {
  subcommand=$1
  shift
  if [ "$subcommand" = exec ]; then
    codex_check_docker || return 1
    set -- --dangerously-bypass-approvals-and-sandbox "$@"
  fi
  project=$(jq -Rn --arg root "$(pwd -P)" '$root | @json' -r) || return 1
  set -- env -i PATH="$PATH" HOME="$HOME" CODEX_HOME="$CODEX_HOME" TMPDIR="${TMPDIR:-/tmp}" LANG=C.UTF-8 \
    codex "$subcommand" -c "projects={ $project = { trust_level = \"untrusted\" } }" \
    -c 'approval_policy="never"' -c 'forced_login_method="chatgpt"' -c 'mcp_servers={}' -c 'notify=[]' \
    --disable hooks --disable apps --disable plugins "$@"
  if [ "$subcommand" = exec ]; then
    python3 -I .autoloop/codex-supervise.py "${AUTOLOOP_CODEX_TIMEOUT:-900}" "$@"
  elif [ "$subcommand" = app-server ]; then
    python3 -I .autoloop/codex-supervise.py 30 python3 -I .autoloop/codex-usage.py "${CODEX_USAGE_CEILING:-}" "$@"
  else
    "$@" 9>&-
  fi
}

# Prints "allowed", "limited", "limited <UTC time>" or "unknown". Reading must not change a watched file, so the
# bundled skills (written to CODEX_HOME/skills by default) stay off here. $1: optional highest usage in percent.
# The percentages go to stderr (the private log), where the launcher picks up exactly this line.
codex_usage() {
  usage=$(CODEX_USAGE_CEILING=${1:-} codex_cli app-server -c skills.bundled.enabled=false 2>/dev/null) || usage=unknown
  windows=$(printf '%s\n' "$usage" | sed -n 2p)
  usage=$(printf '%s\n' "$usage" | sed -n 1p)
  case $windows in
    "" | *[!0123456789:\ ]*) ;;
    *) printf '%s\n' "codex cycle: usage $windows" >&2 ;;
  esac
  case $usage in
    allowed | limited) printf '%s\n' "$usage" ;;
    "limited "*)
      reset=${usage#limited }
      case $reset in
        "" | *[!0123456789]*) echo limited ;;
        *) date -u -d "@$reset" '+limited %Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo limited ;;
      esac ;;
    *) echo unknown ;;
  esac
}

codex_lock_workspace() {
  lock=.deploy/.codex-loop.lock
  if [ -L "$lock" ] || { [ -e "$lock" ] && [ ! -f "$lock" ]; }; then return 1; fi
  # Keep this inode for the life of the workspace. Control children inherit
  # the lock so an interrupted parent cannot admit a competing cycle.
  exec 9>>"$lock"
  [ "$(stat -c %h -- "$lock")" -eq 1 ] && flock -n 9
}

claude_preflight() (
  set -eu
  command -v claude >/dev/null 2>&1 || exit 1
  # Only user and managed settings load (--setting-sources user). Commands configured there would run
  # outside the wrapper's control, so this profile must define no hooks, helper or status commands,
  # environment block or enabled plugins. New Claude Code versions add such settings, so besides the
  # known names this also refuses any key that is named like one, and "command" at any depth.
  # Booleans pass: switches such as disableAllHooks run nothing.
  for settings in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json" \
    /etc/claude-code/managed-settings.json /etc/claude-code/managed-settings.d/*.json; do
    [ ! -L "$settings" ] || exit 1
    [ -e "$settings" ] || continue
    [ -f "$settings" ] || exit 1
    jq -e '
      type == "object" and ((.hooks // {}) == {}) and ((.env // {}) == {}) and
      ([has("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "customHeadersHelper", "fileSuggestion",
        "gcpAuthRefresh", "otelHeadersHelper", "policyHelper", "processWrapper", "sshHostCommands", "statusLine",
        "subagentStatusLine", "prependPlugins", "appendPlugins")] | any | not) and
      ([to_entries[] | select(.key | test("(Helper|Refresh|Export|Wrapper|Commands?|StatusLine)$")) |
        select(.value | type != "boolean" and . != null)] | length == 0) and
      ([.. | objects | has("command", "headersHelper", "bwrapPath", "socatPath")] | any | not) and
      ([(.enabledPlugins // {})[] | select(. != false and . != null)] | length == 0)
    ' "$settings" >/dev/null 2>&1 || exit 1
  done
)

claude_exec() (
  # $1 prompt file, $2 normalized report file. Claude Code runs with the same Docker-only isolation
  # as Codex, without its own permission prompts, MCP servers, project settings, saved sessions or auto memory
  # (memory under ~/.claude/projects would carry instructions into later cycles unwatched).
  codex_check_docker || exit 1
  raw=$2.raw
  python3 -I .autoloop/codex-supervise.py "${AUTOLOOP_CODEX_TIMEOUT:-900}" \
    env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" LANG=C.UTF-8 CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 \
    claude -p --output-format json --dangerously-skip-permissions --strict-mcp-config \
    --setting-sources user --no-session-persistence <"$1" >"$raw" 2>/dev/null || exit
  # Keep only the final message. Drop Markdown fences so a fenced JSON object still parses.
  jq -er 'select(type == "object" and .type == "result" and .is_error == false) | .result |
    select(type == "string")' "$raw" 2>/dev/null | sed '/^[[:blank:]]*```/d' >"$2"
)

codex_preflight() (
  set -eu
  codex_check_docker || exit 1
  command -v timeout >/dev/null 2>&1 || exit 1
  python3 -I .autoloop/codex-supervise.py --check >/dev/null 2>&1 || exit 1
  agent=$(autoloop_agent) || exit 1
  if [ "$agent" = claude ]; then
    claude_preflight
    exit
  fi
  [ -f .autoloop/codex-usage.py ] && [ ! -L .autoloop/codex-usage.py ] || exit 1
  # Keep this unattended profile free of local execution rules and MCP servers.
  for rules in "$CODEX_HOME/rules" /etc/codex/rules; do
    [ ! -L "$rules" ] || exit 1
    if [ -d "$rules" ]; then
      rules_files=$(find "$rules" -name '*.rules' -print -quit) || exit 1
      [ -z "$rules_files" ] || exit 1
    fi
  done
  mcp=$(codex_cli mcp list --json 2>/dev/null) || exit 1
  printf '%s\n' "$mcp" | jq -es 'length == 1 and .[0] == []' >/dev/null 2>&1 || exit 1
)

# Only at startup under the workspace lock. Rename even dangling links as-is.
codex_archive_stale_request() (
  [ -d .deploy ] && [ ! -L .deploy ] || return 1
  [ -e .deploy/request ] || [ -L .deploy/request ] || return 0
  stamp=$(date -u +%Y%m%dT%H%M%SZ) || return 1
  archive=.deploy/request-stale-$stamp-$$
  # GNU mv -n can return success on a collision.
  mv -nT -- .deploy/request "$archive" && codex_request_absent || return 1
  log "archived startup request as $archive"
)

codex_request_absent() {
  [ -d .deploy ] && [ ! -L .deploy ] &&
    [ ! -e .deploy/request ] && [ ! -L .deploy/request ]
}

codex_report_field() {
  [ "$(stat -c %h -- .deploy/cycle.json)" -eq 1 ] &&
    jq -er --arg key "$1" '.[$key] | select(type == "string")' .deploy/cycle.json 2>/dev/null
}

codex_request_matches() {
  [ -d .deploy ] && [ ! -L .deploy ] && [ -f .deploy/request ] &&
    [ ! -L .deploy/request ] && [ "$(stat -c %h -- .deploy/request)" -eq 1 ] &&
    printf '%s\n' "$1" | cmp -s - .deploy/request
}

codex_result_status() {
  result_file=.deploy/result-$1
  codex_request_matches "$1" && [ -f "$result_file" ] && [ ! -L "$result_file" ] &&
    [ "$(stat -c %h -- "$result_file")" -eq 1 ] && [ "$result_file" -nt .deploy/request ] ||
    return 1
  jq -ers --arg sha "$1" '
    if length == 1 and .[0].sha == $sha then .[0].status else null end
    | select(. == "ok" or . == "fail" or . == "needs-human")
  ' "$result_file" 2>/dev/null
}

codex_archive_request() {
  [ "$(codex_result_status "$1")" = ok ] || return 1
  # Only hand off a request this invocation published and saw acknowledged.
  archive=.deploy/request-$1
  [ ! -e "$archive" ] && [ ! -L "$archive" ] &&
    mv -nT -- .deploy/request "$archive" && codex_request_absent
}

codex_publish_request() (
  codex_request_absent || exit 1
  [ ! -e ".deploy/result-$1" ] && [ ! -L ".deploy/result-$1" ] || exit 1
  head=$(git rev-parse --verify HEAD) || exit 1
  workspace=$(git status --porcelain) || exit 1
  [ "$head" = "$1" ] && [ -z "$workspace" ] || exit 1
  # A same-directory link publishes the complete content atomically and fails if the name exists.
  request_tmp=$(mktemp .deploy/.request.XXXXXX) || exit 1
  trap 'rm -f -- "$request_tmp"' EXIT
  printf '%s\n' "$1" >"$request_tmp" && ln -T -- "$request_tmp" .deploy/request
)

# Say the result before saving work or writing the report, so that a signal in between cannot hide it.
announce() {
  printf '%s\n' "codex cycle: result $1" >&2
}

fail() {
  announce error
  printf '%s\n' "codex cycle: $1" >&2
  exit 1
}

git_quiet() {
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c commit.gpgsign=false "$@" >/dev/null 2>&1
}

scan_staged() {
  gitleaks git --pre-commit --staged --redact --ignore-gitleaks-allow \
    --config "$scratch/gitleaks.toml" --gitleaks-ignore-path "$scratch" . >/dev/null 2>&1
}

report() {
  announce "$1"
  [ -d .deploy ] && [ ! -L .deploy ] || fail "invalid report directory"
  report_tmp=$(mktemp .deploy/.cycle.XXXXXX)
  jq -n --arg status "$1" --arg sha "${2:-}" --arg item "$item" --arg summary "${3:-}" \
    --arg resets_at "${resets_at:-}" '
    {status: $status, item: $item, summary: $summary}
    + (if $status == "ready" then {sha: $sha} else {} end)
    + (if $status == "usage-limited" and $resets_at != "" then {resets_at: $resets_at} else {} end)
  ' >"$report_tmp"
  mv -fT -- "$report_tmp" .deploy/cycle.json
  exit 0
}

preserve_work() {
  # Like the skill mode: keep the agent's partial work on the feature branch as a wip commit for a human,
  # then return to the target branch so the workspace is clean. Anything unexpected leaves it as it is.
  [ "$(git branch --show-current)" = "$feature" ] && [ "$(git rev-parse HEAD)" = "$base" ] || return 0
  git diff --cached --quiet && cmp -s BACKLOG.md "$scratch/backlog" || return 0
  workspace=$(git status --porcelain) || return 0
  if [ -n "$workspace" ]; then
    [ -z "$(find . -name .git -prune -o \( -path '*/.codex/auth.json' -o -path '*/.claude/.credentials.json' \) \
      -print -quit)" ] || return 0
    git_quiet add -A -- . || return 0
    if ! scan_staged; then
      git_quiet reset || :
      return 0
    fi
    git_quiet commit -m "wip: $1: $item_text" || return 0
    git_quiet switch "$branch" || :
  elif git_quiet switch "$branch"; then
    git_quiet branch -d "$feature" || :
  fi
}

# Whether the next start would pass: the target branch at the original commit, and nothing left over.
workspace_restored() {
  [ "$(git branch --show-current)" = "$branch" ] && [ "$(git rev-parse HEAD)" = "$base" ] &&
    leftover=$(git status --porcelain) && [ -z "$leftover" ]
}

stop_on_feature() {
  announce "$1"
  check_policy
  preserve_work "$1"
  # "Try again later" is only true when the work is saved and the workspace is ready again.
  if [ "$1" = usage-limited ] && ! workspace_restored; then
    report needs-human "" "Codex usage limit reached, but the workspace could not be restored; check $feature"
  fi
  report "$1" "" "$2"
}

# Succeeds only when Codex itself says that the included usage is used up, or has reached $1 percent.
usage_limited() {
  [ "$(autoloop_agent)" = codex ] || return 1
  usage=$(codex_usage "${1:-}")
  resets_at=
  case $usage in
    limited) ;;
    "limited "*) resets_at=${usage#limited } ;;
    unknown)
      printf '%s\n' "codex cycle: could not read the Codex usage state" >&2
      return 1 ;;
    *) return 1 ;;
  esac
}

check_policy() {
  current=$(codex_snapshot) || report error "" "A watched file became unreadable or unsafe"
  [ "$current" = "$baseline" ] || report error "" "A watched file changed"
  codex_request_absent || report error "" "An existing deploy request needs human review"
}

codex_main() {
  codex_positive_seconds "${AUTOLOOP_CODEX_TIMEOUT:-900}" || fail "invalid AUTOLOOP_CODEX_TIMEOUT"
  if [ ! .deploy/.codex-loop.lock -ef "/proc/$$/fd/9" ] || ! flock -n 9; then
    fail "start the Codex cycle through the locked loop"
  fi
  branch=$(git branch --show-current)
  workspace=$(git status --porcelain) || fail "could not read the working tree"
  [ -n "$branch" ] && [ -z "$workspace" ] || fail "expected a clean branch"
  [ -d .git ] && [ ! -L .git ] || fail "expected a standalone clone"
  if [ -n "$(git ls-files -- .deploy)" ] || ! git check-ignore -q .deploy/cycle.json; then
    fail "the deploy directory must be ignored and untracked"
  fi
  [ -n "${CODEX_HOME:-}" ] && [ -n "${AUTOLOOP_VERIFY_CMD:-}" ] || fail "start through the Codex loop config"
  agent=$(autoloop_agent) || fail "AUTOLOOP_AGENT must be codex or claude"
  if [ "$agent" = claude ]; then
    agent_name="Claude Code"
    scratch_parent=${TMPDIR:-/tmp}
  else
    agent_name=Codex
    scratch_parent=$CODEX_HOME
  fi
  base=$(git rev-parse HEAD)
  scratch=$(mktemp -d "$scratch_parent/.autoloop.XXXXXX")
  report_tmp=
  trap 'rm -rf -- "$scratch"; if [ -n "$report_tmp" ]; then rm -f -- "$report_tmp"; fi' EXIT
  trap 'exit 130' HUP INT TERM
  printf '[extend]\nuseDefault = true\n' >"$scratch/gitleaks.toml"

  item=
  resets_at=
  [ -f BACKLOG.md ] && [ ! -L BACKLOG.md ] && [ "$(stat -c %h -- BACKLOG.md)" -eq 1 ] ||
    report needs-human "" "BACKLOG.md must be a regular file"
  cp BACKLOG.md "$scratch/backlog"
  # Accept level 1–6 ATX headings and standard Markdown list markers under Next.
  selection=$(awk '
    /^#+[[:blank:]]/ {
      heading = $0
      sub(/^#+[[:blank:]]+/, "", heading)
      sub(/[[:blank:]]+#+[[:blank:]]*$/, "", heading)
      sub(/[[:blank:]]+$/, "", heading)
      next_section = (heading == "Next")
    }
    next_section && /^[[:blank:]]*[-+*][[:blank:]]+\[ \][[:blank:]]+[^[:blank:]]/ {
      print NR
      exit
    }
  ' "$scratch/backlog")
  [ -n "$selection" ] || report no-work "" "No unchecked item under Next"
  item=$(sed -n "${selection}p" "$scratch/backlog")
  # The human-written item text names the commits (one line, list marker and checkbox removed).
  item_text=$(printf '%s\n' "$item" | sed 's/^[[:blank:]]*[-+*][[:blank:]]*\[ \][[:blank:]]*//' | cut -c1-72)
  feature=

  baseline=$(codex_snapshot) || report error "" "A watched file could not be recorded"
  codex_preflight || report error "" "$agent_name preflight failed"
  check_policy
  # Claude Code has no separate login check; a missing login fails the run below.
  if [ "$agent" = codex ]; then
    if ! login=$(codex_cli login status 2>&1) || ! printf '%s\n' "$login" | grep -qxF 'Logged in using ChatGPT'; then
      report needs-human "" "ChatGPT login required"
    fi
  fi
  # Before the first prompt: no branch and no model call without included usage.
  max_usage=${AUTOLOOP_MAX_USAGE:-}
  if usage_limited "$max_usage"; then
    check_policy
    echo "codex cycle: agent not started" >&2
    report usage-limited "" "Codex usage limit reached; nothing was started"
  fi
  if [ -n "$max_usage" ] && [ "$usage" = unknown ]; then
    # An unattended start needs a known state. A start by hand goes on.
    check_policy
    echo "codex cycle: agent not started" >&2
    report usage-limited "" "Could not read the Codex usage state; nothing was started"
  fi
  check_policy
  feature="feat/autocycle-$(date -u +%Y%m%d-%H%M%S)-$$"
  git_quiet switch --no-track -c "$feature" || report error "" "Could not create the feature branch"

  {
    cat .autoloop/autocycle.md
    printf '\nSelected BACKLOG.md entry (line %s)\n%s\n' "$selection" "$item"
  } >"$scratch/prompt"
  check_policy
  # From here on usage may be spent, whatever the result is.
  printf '%s\n' "$agent cycle: agent started" >&2
  agent_status=0
  if [ "$agent" = claude ]; then
    claude_exec "$scratch/prompt" "$scratch/response.json" >/dev/null 2>&1 || agent_status=$?
  else
    codex_cli exec --strict-config --ephemeral --color never \
      --output-last-message "$scratch/response.json" - <"$scratch/prompt" >/dev/null 2>&1 || agent_status=$?
  fi
  check_policy
  case $agent_status in
    0) ;;
    124 | 137)
      printf '%s\n' "$agent cycle: execution timed out or was killed" >&2
      stop_on_feature error "$agent_name execution timed out or was killed" ;;
    *)
      if usage_limited; then
        stop_on_feature usage-limited "Codex usage limit reached; partial work is kept on $feature"
      fi
      stop_on_feature error "$agent_name exec failed (check login, usage limits and connectivity)" ;;
  esac
  [ -s "$scratch/response.json" ] || fail "no cycle.json ($agent_name returned no report)"
  status=$(jq -ers '
    if length == 1 and (.[0] | type == "object") then .[0].status else null end
    | select(. == "ready" or . == "test-failed" or . == "needs-dependency" or . == "needs-human" or . == "error")
  ' "$scratch/response.json" 2>/dev/null) || fail "invalid $agent_name JSON report"
  [ "$status" = ready ] || stop_on_feature "$status" "$agent_name stopped; partial work is kept on $feature"

  if [ "$(git branch --show-current)" != "$feature" ] || [ "$(git rev-parse HEAD)" != "$base" ] ||
    ! git diff --cached --quiet || ! cmp -s BACKLOG.md "$scratch/backlog"; then
    report error "" "Branch, index, or backlog changed unexpectedly"
  fi
  if ! sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null >/dev/null 2>&1; then
    stop_on_feature test-failed "Verification failed; the work is kept on $feature"
  fi
  check_policy
  if [ "$(git branch --show-current)" != "$feature" ] || [ "$(git rev-parse HEAD)" != "$base" ] ||
    ! git diff --cached --quiet || ! cmp -s BACKLOG.md "$scratch/backlog" ||
    [ -L BACKLOG.md ] || [ "$(stat -c %h -- BACKLOG.md)" -ne 1 ]; then
    report error "" "Verification changed the branch, index, or backlog"
  fi

  [ -z "$(find . -name .git -prune -o -path '*/.codex/auth.json' -print -quit)" ] ||
    report error "" "Codex credentials must stay outside Git"
  [ -z "$(find . -name .git -prune -o -path '*/.claude/.credentials.json' -print -quit)" ] ||
    report error "" "Claude credentials must stay outside Git"
  git_quiet add -A -- . || report error "" "Could not stage the implementation"
  git diff --cached --quiet && report needs-human "" "The implementation made no changes"
  scan_staged || report error "" "Staged secret scan failed"
  check_policy
  git_quiet commit -m "feat: $item_text" || report error "" "Implementation commit failed"

  if [ ! -f BACKLOG.md ] || [ -L BACKLOG.md ] || [ "$(stat -c %h -- BACKLOG.md)" -ne 1 ] ||
    ! cmp -s BACKLOG.md "$scratch/backlog"; then
    report error "" "Backlog changed unexpectedly"
  fi
  sed "${selection}s/\[ \]/[x]/" "$scratch/backlog" >BACKLOG.md
  if ! git_quiet add -- BACKLOG.md || ! scan_staged; then
    report error "" "Backlog staging or secret scan failed"
  fi
  check_policy
  git_quiet commit -m "docs: mark backlog item complete: $item_text" || report error "" "Backlog commit failed"

  check_policy
  [ "$(git rev-parse --verify "refs/heads/$branch")" = "$base" ] || report error "" "Target branch changed"
  if ! git_quiet switch "$branch" || ! git_quiet merge --ff-only "$feature"; then
    report error "" "Could not fast-forward the target branch"
  fi
  sha=$(git rev-parse HEAD)
  if ! sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null >/dev/null 2>&1; then
    check_policy
    report test-failed "" "Verification failed after fast-forward"
  fi
  check_policy
  workspace=$(git status --porcelain) || report error "" "Could not read the verified workspace"
  [ "$(git branch --show-current)" = "$branch" ] && [ "$(git rev-parse HEAD)" = "$sha" ] &&
    [ -z "$workspace" ] || report error "" "Final verification changed the branch or workspace"
  git_quiet branch -d "$feature" || report error "" "Could not remove the merged feature branch"
  report ready "$sha" "Implemented and verified one backlog item"
}

if [ "${CODEX_SOURCE_ONLY:-no}" != yes ]; then
  set -eu
  umask 077
  case ${1:-} in
    --verify)
      codex_check_docker || exit 1
      exec env -i PATH="$PATH" HOME="$HOME" CODEX_HOME="$CODEX_HOME" TMPDIR="${TMPDIR:-/tmp}" LANG=C.UTF-8 \
        sh .autoloop/verify.sh </dev/null >/dev/null 2>&1 9>&- ;;
    --preflight) codex_preflight ;;
    *) codex_main ;;
  esac
fi
