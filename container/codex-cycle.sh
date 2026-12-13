#!/bin/sh
# Runs in the dev container, via AUTOLOOP_CYCLE_CMD. Only the wrapper writes cycle.json.

# Source once at loop startup so post-cycle checks use the original functions.
codex_policy_path() {
  if [ ! -e "$1" ] && [ ! -L "$1" ]; then
    printf 'absent %s\n' "$1"
    return
  fi
  find "$1" \( -type d -printf 'dir %m %p\n' \) -o \
    \( -type f -links 1 -printf 'file %m %p\n' -exec sha256sum -- {} + \) -o -exec false {} +
}

codex_acceptance_tracked() {
  git ls-files --error-unmatch -- "$1" >/dev/null || return 1
  git diff --quiet --no-ext-diff --no-textconv HEAD -- "$1" || return 1
  untracked=$(git ls-files --others -- "$1") || return 1
  [ -z "$untracked" ]
}

codex_acceptance_paths() (
  [ "${AUTOLOOP_CODEX_ACCEPTANCE:-no}" = yes ] || exit 0
  [ -f .autoloop/acceptance.sh ] || exit 1
  codex_acceptance_tracked .autoloop/acceptance.sh && codex_acceptance_tracked .autoloop || exit 1
  set -f
  for dependency in ${AUTOLOOP_CODEX_ACCEPTANCE_DEPS:-}; do
    # Only canonical paths inside the checkout are accepted, including their ancestors.
    case $dependency in /* | -* | .deploy | .deploy/* | .git | .git/*) exit 1 ;; esac
    canonical=$(realpath -e -- "$dependency") || exit 1
    [ "$canonical" = "$PWD/$dependency" ] || exit 1
    codex_acceptance_tracked "$dependency" || exit 1
    codex_policy_path "$dependency" || exit 1
  done
)

codex_guard() (
  # Auth, sessions, history, SQLite state and logs may change normally.
  codex_acceptance_paths || exit 1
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
    "$CODEX_HOME"/prompts "$CODEX_HOME"/plugins "$CODEX_HOME"/.agents; do
    codex_policy_path "$path" || exit 1
  done
  find . \( -path './.git' -o -path './.deploy' \) -prune -o \
    \( -name AGENTS.md -o -name AGENTS.override.md -o -name .gitattributes \
       -o -name .codex -o -path '*/.codex/*' -o -name .agents -o -path '*/.agents/*' \) \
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

codex_cli() {
  subcommand=$1
  shift
  project=$(jq -Rn --arg root "$(pwd -P)" '$root | @json' -r) || return 1
  set -- env -i PATH="$PATH" HOME="$HOME" CODEX_HOME="$CODEX_HOME" TMPDIR="${TMPDIR:-/tmp}" LANG=C.UTF-8 \
    codex "$subcommand" -c "projects={ $project = { trust_level = \"untrusted\" } }" \
    -c 'approval_policy="never"' -c 'default_permissions="autoloop"' \
    -c 'forced_login_method="chatgpt"' -c 'mcp_servers={}' -c 'notify=[]' \
    --disable hooks --disable apps --disable plugins "$@"
  if [ "$subcommand" = exec ]; then
    python3 -I .autoloop/codex-supervise.py "${AUTOLOOP_CODEX_TIMEOUT:-900}" "$@"
  else
    "$@" 9>&-
  fi
}

codex_lock_workspace() {
  lock=.deploy/.codex-loop.lock
  if [ -L "$lock" ] || { [ -e "$lock" ] && [ ! -f "$lock" ]; }; then return 1; fi
  # Keep this inode for the life of the workspace. Control children inherit
  # the lock so an interrupted parent cannot admit a competing cycle.
  exec 9>>"$lock"
  [ "$(stat -c %h -- "$lock")" -eq 1 ] && flock -n 9
}

codex_acceptance_sandbox() {
  codex_cli sandbox -P autoloop-acceptance --include-managed-config -- "$@"
}

codex_preflight() (
  set -eu
  command -v timeout >/dev/null 2>&1 || exit 1
  python3 -I .autoloop/codex-supervise.py --check >/dev/null 2>&1 || exit 1
  # Active execution rules can allow commands outside the sandbox.
  for rules in "$CODEX_HOME/rules" /etc/codex/rules; do
    [ ! -L "$rules" ] || exit 1
    if [ -d "$rules" ]; then
      rules_files=$(find "$rules" -name '*.rules' -print -quit) || exit 1
      [ -z "$rules_files" ] || exit 1
    fi
  done
  mcp=$(codex_cli mcp list --json 2>/dev/null) || exit 1
  printf '%s\n' "$mcp" | jq -es 'length == 1 and .[0] == []' >/dev/null 2>&1 || exit 1
  [ -d .deploy ] && [ ! -L .deploy ] && [ -d .git ] && [ ! -L .git ] || exit 1
  probe=$(mktemp -d ./.autoloop-probe.XXXXXX) || exit 1
  leaf=${probe##*/}
  trap 'rm -f -- "$probe/write" "$probe/acceptance" ".deploy/$leaf" ".git/$leaf" ".autoloop/$leaf"; rmdir -- "$probe"' EXIT
  trap 'exit 1' HUP INT TERM
  netns=$(readlink /proc/self/ns/net) || exit 1
  # shellcheck disable=SC2016 # the probe runs in the child shell
  codex_cli sandbox -- sh -ec '
    # Open existing files without writing bytes, and only create uniquely named canaries.
    ! ls -A .deploy >/dev/null 2>&1 || exit 1
    for protected_dir in .deploy .git .autoloop; do
      if (: >"$protected_dir/$1") 2>/dev/null; then exit 1; fi
    done
    for protected_file in "$2" .autoloop/codex-cycle.sh .autoloop/codex-supervise.py .autoloop/verify.sh \
      .autoloop/acceptance.sh .git/config .git/HEAD .gitignore .gitattributes BACKLOG.md AGENTS.md AGENTS.override.md; do
      if [ -f "$protected_file" ] && (: >>"$protected_file") 2>/dev/null; then exit 1; fi
    done
    if [ -r "$3/config.toml" ] || [ -r "$3/auth.json" ]; then exit 1; fi
    sandbox_netns=$(readlink /proc/self/ns/net)
    [ "$sandbox_netns" != "$4" ]
    printf "ok\n" >"./$1/write"
  ' sh "$leaf" "${CODEX_CONTROL_SCRIPT:-.autoloop/autoloop.sh}" "$CODEX_HOME" "$netns" >/dev/null 2>&1 || exit 1
  [ "$(cat "$probe/write")" = ok ] || exit 1
  if [ "${AUTOLOOP_CODEX_ACCEPTANCE:-no}" = yes ]; then
    # shellcheck disable=SC2016 # variables belong to the sandboxed shell
    codex_acceptance_sandbox sh -ec '
      [ -r .autoloop/acceptance.sh ]
      ! ls -A .deploy >/dev/null 2>&1 || exit 1
      if (: >>"$1") 2>/dev/null; then exit 1; fi
      [ "$(readlink /proc/self/ns/net)" != "$2" ]
      printf "ok\n"
    ' sh "$probe/write" "$netns" >"$probe/acceptance" 2>/dev/null || exit 1
    [ "$(cat "$probe/acceptance")" = ok ] || exit 1
  fi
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

fail() {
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
  [ -d .deploy ] && [ ! -L .deploy ] || fail "invalid report directory"
  report_tmp=$(mktemp .deploy/.cycle.XXXXXX)
  jq -n --arg status "$1" --arg sha "${2:-}" --arg item "$item" --arg summary "${3:-}" '
    {status: $status, item: $item, summary: $summary}
    + (if $status == "ready" then {sha: $sha} else {} end)
  ' >"$report_tmp"
  mv -fT -- "$report_tmp" .deploy/cycle.json
  exit 0
}

check_policy() {
  current=$(codex_snapshot) || report error "" "A watched file became unreadable or unsafe"
  [ "$current" = "$baseline" ] || report error "" "A watched file changed"
  codex_request_absent || report error "" "An existing deploy request needs human review"
}

codex_sandbox_verify() {
  if [ "${AUTOLOOP_CODEX_ACCEPTANCE:-no}" != yes ]; then
    codex_cli sandbox -- sh .autoloop/verify.sh </dev/null >/dev/null 2>&1
    return
  fi
  acceptance_before=$(codex_snapshot) || return 1
  codex_cli sandbox -- sh .autoloop/verify.sh </dev/null >/dev/null 2>&1 || return 1
  acceptance_after=$(codex_snapshot) || return 1
  [ "$acceptance_before" = "$acceptance_after" ] || return 1
  codex_acceptance_sandbox sh .autoloop/acceptance.sh </dev/null >/dev/null 2>&1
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
  base=$(git rev-parse HEAD)
  scratch=$(mktemp -d "$CODEX_HOME/.autoloop.XXXXXX")
  report_tmp=
  trap 'rm -rf -- "$scratch"; if [ -n "$report_tmp" ]; then rm -f -- "$report_tmp"; fi' EXIT
  trap 'exit 130' HUP INT TERM
  printf '[extend]\nuseDefault = true\n' >"$scratch/gitleaks.toml"

  item=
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

  baseline=$(codex_snapshot) || report error "" "A watched file could not be recorded"
  codex_preflight || report error "" "Codex sandbox preflight failed"
  check_policy
  if ! login=$(codex_cli login status 2>&1) || ! printf '%s\n' "$login" | grep -qxF 'Logged in using ChatGPT'; then
    report needs-human "" "ChatGPT login required"
  fi
  feature="feat/autocycle-$(date -u +%Y%m%d-%H%M%S)-$$"
  git_quiet switch --no-track -c "$feature" || report error "" "Could not create the feature branch"

  {
    cat .autoloop/autocycle.md
    printf '\nSelected BACKLOG.md entry (line %s)\n%s\n' "$selection" "$item"
  } >"$scratch/prompt"
  check_policy
  agent_status=0
  codex_cli exec --strict-config --ephemeral --color never \
    --output-last-message "$scratch/response.json" - <"$scratch/prompt" >/dev/null 2>&1 || agent_status=$?
  check_policy
  case $agent_status in
    0) ;;
    124 | 137)
      printf '%s\n' 'codex cycle: execution timed out or was killed' >&2
      report error "" "Codex execution timed out or was killed" ;;
    *) report error "" "Codex exec failed (check login, usage limits, connectivity and sandbox)" ;;
  esac
  [ -s "$scratch/response.json" ] || fail "no cycle.json (Codex returned no report)"
  status=$(jq -ers '
    if length == 1 and (.[0] | type == "object") then .[0].status else null end
    | select(. == "ready" or . == "test-failed" or . == "needs-dependency" or . == "needs-human" or . == "error")
  ' "$scratch/response.json" 2>/dev/null) || fail "invalid Codex JSON report"
  [ "$status" = ready ] || report "$status" "" "Codex stopped on the feature branch"

  if [ "$(git branch --show-current)" != "$feature" ] || [ "$(git rev-parse HEAD)" != "$base" ] ||
    ! git diff --cached --quiet || ! cmp -s BACKLOG.md "$scratch/backlog"; then
    report error "" "Branch, index, or backlog changed unexpectedly"
  fi
  if ! sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null >/dev/null 2>&1; then
    check_policy
    report test-failed "" "Verification failed on the feature branch"
  fi
  check_policy
  if [ "$(git branch --show-current)" != "$feature" ] || [ "$(git rev-parse HEAD)" != "$base" ] ||
    ! git diff --cached --quiet || ! cmp -s BACKLOG.md "$scratch/backlog" ||
    [ -L BACKLOG.md ] || [ "$(stat -c %h -- BACKLOG.md)" -ne 1 ]; then
    report error "" "Verification changed the branch, index, or backlog"
  fi

  [ -z "$(find . -name .git -prune -o -path '*/.codex/auth.json' -print -quit)" ] ||
    report error "" "Codex credentials must stay outside Git"
  git_quiet add -A -- . || report error "" "Could not stage the implementation"
  git diff --cached --quiet && report needs-human "" "The implementation made no changes"
  scan_staged || report error "" "Staged secret scan failed"
  check_policy
  git_quiet commit -m "feat: implement one backlog item" || report error "" "Implementation commit failed"

  if [ ! -f BACKLOG.md ] || [ -L BACKLOG.md ] || [ "$(stat -c %h -- BACKLOG.md)" -ne 1 ] ||
    ! cmp -s BACKLOG.md "$scratch/backlog"; then
    report error "" "Backlog changed unexpectedly"
  fi
  sed "${selection}s/\[ \]/[x]/" "$scratch/backlog" >BACKLOG.md
  if ! git_quiet add -- BACKLOG.md || ! scan_staged; then
    report error "" "Backlog staging or secret scan failed"
  fi
  check_policy
  git_quiet commit -m "docs: mark backlog item complete" || report error "" "Backlog commit failed"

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
    --verify) codex_sandbox_verify ;;
    --preflight) codex_preflight ;;
    *) codex_main ;;
  esac
fi
