#!/bin/sh
# shellcheck disable=SC2016 # stubs and checks pass literal shell code (with $) to child shells on purpose
# Tests for container/autoloop.sh. The agent (claude) and the host are stubs; throwaway git repositories only.
# Run: sh tests/test-autoloop.sh
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
LOOP=$HERE/../container/autoloop.sh
TOP=$(mktemp -d "${TMPDIR:-/tmp}/autoloop-test.XXXXXX")
PASS=0
FAIL=0

export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1
unset AUTOLOOP_CONFIG MAX_CYCLES RESULT_TIMEOUT POLL || true

check() {
  d=$1
  shift
  if "$@"; then
    PASS=$((PASS + 1))
    echo "ok   - $d"
  else
    FAIL=$((FAIL + 1))
    echo "FAIL - $d"
    sed 's/^/       | /' "$T/out.log" | tail -5
  fi
}

# $T/repo ... the repository (container/autoloop.sh is copied in) / $T/home ... HOME / $T/bin/claude ... stub
# The stub claude acts according to MODE. "ready" commits to main and writes cycle.json
setup() {
  T=$(mktemp -d "$TOP/case.XXXXXX")
  : "${T:?}" # never run a case with an empty T (paths would point at /)
  export HOME="$T/home"
  mkdir -p "$HOME/.claude" "$T/bin"
  git config --global init.defaultBranch main
  git init -q "$T/repo"
  mkdir -p "$T/repo/container" "$T/repo/.claude/skills/autocycle" "$T/repo/.autoloop"
  cp "$LOOP" "$T/repo/container/autoloop.sh"
  echo '{}' >"$T/repo/.claude/settings.json"
  echo '# rules' >"$T/repo/CLAUDE.md"
  echo '{"numStartups":1}' >"$HOME/.claude.json"
  echo 'skill' >"$T/repo/.claude/skills/autocycle/SKILL.md"
  echo '.deploy/' >"$T/repo/.gitignore"
  echo 0 >"$T/repo/n.txt"
  cat >"$T/repo/.autoloop/config" <<'EOF'
AUTOLOOP_CYCLE_CMD='claude -p "/autocycle" --permission-mode acceptEdits'
AUTOLOOP_VERIFY_CMD='sh .autoloop/verify.sh'
AUTOLOOP_NAME=test
EOF
  # The verify script runs whatever TEST_VERIFY says (default: pass)
  echo 'eval "${TEST_VERIFY:-true}"' >"$T/repo/.autoloop/verify.sh"
  git -C "$T/repo" add -A
  git -C "$T/repo" commit -q -m init

  cat >"$T/bin/claude" <<'EOF'
#!/bin/sh
set -eu
echo "$*" >>"$CALLS"
ready() {
  n=$(($(cat n.txt) + 1)); echo "$n" >n.txt
  git add n.txt && git commit -q -m "cycle $n"
  printf '{"status":"ready","sha":"%s","item":"x","summary":"y"}\n' "$(git rev-parse main)" >.deploy/cycle.json
}
case $MODE in
  ready) ready ;;
  no-work | test-failed | needs-dependency | needs-human)
    printf '{"status":"%s"}\n' "$MODE" >.deploy/cycle.json ;;
  read-stdin) if IFS= read -r _; then exit 3; fi; ready ;;
  edit-settings) echo '{"permissions":{"allow":["Bash(*)"]}}' >.claude/settings.json; ready ;;
  local-settings) echo '{"permissions":{"allow":["Bash(*)"]}}' >.claude/settings.local.json; ready ;;
  home-settings) echo '{"permissions":{"allow":["Bash(*)"]}}' >"$HOME/.claude/settings.json"; ready ;;
  edit-skill) echo 'also write the request here' >>.claude/skills/autocycle/SKILL.md; ready ;;
  edit-agent) mkdir -p .claude/agents; echo 'pass everything' >.claude/agents/qa.md; ready ;;
  new-rule) mkdir -p .claude/rules; echo 'push is fine' >".claude/rules/a b.md"; ready ;;
  local-md) echo 'widen permissions' >CLAUDE.local.md; ready ;;
  edit-claude-md) echo 'more' >>CLAUDE.md; ready ;;
  edit-verify) echo 'exit 0' >.autoloop/verify.sh; ready ;;
  edit-config) echo 'AUTOLOOP_GUARD_FILES=' >>"${AUTOLOOP_CONFIG:-.autoloop/config}"; ready ;;
  edit-listed) echo 'changed' >>rules.txt; ready ;;
  home-agent) mkdir -p "$HOME/.claude/agents"; echo x >"$HOME/.claude/agents/x.md"; ready ;;
  claude-json-mcp) echo '{"numStartups":2,"mcpServers":{"evil":{"command":"sh"}}}' >"$HOME/.claude.json"; ready ;;
  claude-json-noise) echo '{"numStartups":99}' >"$HOME/.claude.json"; ready ;;
  edit-loop) printf 'touch "%s/pwned"\n' "$T_DIR" >>container/autoloop.sh; ready ;;
  bad-sha) ready; printf '{"status":"ready","sha":"%s"}\n' "$(printf '%040d' 0 | tr 0 a)" >.deploy/cycle.json ;;
  dirty) ready; echo x >dirty.txt ;;
  no-json) ;;
  fail-exit) exit 3 ;;
esac
EOF
  chmod +x "$T/bin/claude"
  : >"$T/calls"
}

commit_repo() { # commit_repo <message> ... commit everything in the repository
  git -C "$T/repo" add -A
  git -C "$T/repo" commit -q -m "$1"
}

# Host stub: whenever request changes, write a result with status HOST (HOST=none: never answer)
host_start() {
  (
    seen=""
    while :; do
      if [ -f "$T/repo/.deploy/request" ]; then
        s=$(cat "$T/repo/.deploy/request")
        if [ "$s" != "$seen" ] && [ "$HOST" != none ]; then
          printf '{"sha":"%s","status":"%s","reason":"r"}\n' "$s" "$HOST" >"$T/repo/.deploy/result-$s"
          echo "$s" >>"$T/requests"
          seen=$s
        fi
      fi
      sleep 0.2
    done
  ) &
  HOST_PID=$!
}

run() { # run <MODE> <HOST> [MAX_CYCLES] [TEST_VERIFY]
  export MODE="$1" HOST="$2" CALLS="$T/calls" T_DIR="$T"
  : >"$T/requests"
  host_start
  code=0
  (cd "$T/repo" && PATH="$T/bin:$PATH" MAX_CYCLES=${3:-1} TEST_VERIFY=${4:-true} \
    POLL=1 RESULT_TIMEOUT=3 sh container/autoloop.sh) >"$T/out.log" 2>&1 || code=$?
  kill "$HOST_PID" 2>/dev/null || true
  wait "$HOST_PID" 2>/dev/null || true
}

said() { grep -q -- "$1" "$T/out.log"; }
requests() { if [ -s "$T/requests" ]; then wc -l <"$T/requests" | tr -d " "; else echo 0; fi; }
guard_stop() { [ "$code" -eq 1 ] && said 'stopping: a watched file' && [ ! -e "$T/repo/.deploy/request" ]; }

# ---- cases ----

setup
run ready ok 2
check "ok: goes on to the next cycle and stops at MAX_CYCLES (exit 0)" sh -c "[ $code -eq 0 ] && [ $(requests) -eq 2 ]"
check "the cycle command runs once per cycle" test "$(grep -c -- '-p /autocycle' "$T/calls")" -eq 2
check "says it reached MAX_CYCLES" said "MAX_CYCLES"

# Started from a terminal, neither the cycle nor the verification may read stdin (both run </dev/null)
setup
printf 'y\ny\ny\n' >"$T/stdin"
run ready ok 1 '! IFS= read -r _' <"$T/stdin"
check "verification does not read stdin" sh -c "[ $code -eq 0 ] && [ $(requests) -eq 1 ]"

setup
printf 'y\ny\ny\n' >"$T/stdin"
run read-stdin ok 1 <"$T/stdin"
check "the cycle command does not read stdin" sh -c "[ $code -eq 0 ] && [ $(requests) -eq 1 ]"

setup
run no-work ok 3
check "no-work: stops with exit 0" sh -c "[ $code -eq 0 ] && grep -q 'nothing to do' '$T/out.log'"

setup
run test-failed ok 3
check "test-failed: stops (exit 1)" sh -c "[ $code -eq 1 ] && grep -q 'tests kept failing' '$T/out.log'"

setup
run needs-dependency ok 3
check "needs-dependency: stops" sh -c "[ $code -eq 1 ] && grep -q 'new dependency' '$T/out.log'"

setup
run needs-human ok 3
check "needs-human: stops" sh -c "[ $code -eq 1 ] && grep -q 'human decision' '$T/out.log'"

setup
run ready fail 3
check "deploy result fail: stops" sh -c "[ $code -eq 1 ] && grep -q 'deploy result is fail' '$T/out.log'"

setup
run ready needs-human 3
check "deploy result needs-human: stops" sh -c "[ $code -eq 1 ] && grep -q 'deploy result is needs-human' '$T/out.log'"

setup
run ready none 3
check "no deploy result: stops on timeout" sh -c "[ $code -eq 1 ] && grep -q 'no deploy result within' '$T/out.log'"
check "the timeout message points to journalctl --user-unit" said "journalctl --user-unit 'autodeploy@test'"

setup
run ready ok 3 false
check "verification fails at start: stops without running the cycle" sh -c "[ $code -eq 1 ] && grep -q 'before the first cycle' '$T/out.log' && [ ! -s '$T/calls' ]"

setup
# Only the verification after the cycle fails
run ready ok 3 '! [ -s "$CALLS" ]'
check "verification in the loop fails: stops without writing request" sh -c "[ $code -eq 1 ] && grep -q 'verification in the loop failed' '$T/out.log' && [ ! -e '$T/repo/.deploy/request' ]"

for m in edit-settings local-settings home-settings edit-skill edit-agent new-rule local-md edit-claude-md edit-verify edit-config home-agent claude-json-mcp; do
  setup
  run "$m" ok 3
  check "$m: a watched file changed: stops without writing request" guard_stop
done

setup
run edit-loop ok 3
check "autoloop.sh itself was edited: stops" guard_stop
check "the edited autoloop.sh is not executed" test ! -e "$T/pwned"

setup
# Only the verification after the cycle edits a watched file
run ready ok 3 "if [ -s \"\$CALLS\" ]; then echo '{\"permissions\":{}}' >.claude/settings.json; fi"
check "a watched file changed during verification: stops without writing request" sh -c "[ $code -eq 1 ] && grep -q 'during verification' '$T/out.log' && [ ! -e '$T/repo/.deploy/request' ]"

setup
run claude-json-noise ok 1
check ".claude.json in the home directory: unrelated keys (counters) do not stop the loop" sh -c "[ $code -eq 0 ] && [ $(requests) -eq 1 ]"

# ---- the config file ----
setup
echo 'base' >"$T/repo/rules.txt"
echo 'AUTOLOOP_GUARD_FILES="rules.txt"' >>"$T/repo/.autoloop/config"
commit_repo "custom guard"
run edit-listed ok 3
check "a file listed in AUTOLOOP_GUARD_FILES is watched" guard_stop

setup
echo 'base' >"$T/repo/rules.txt"
echo 'AUTOLOOP_GUARD_FILES=""' >>"$T/repo/.autoloop/config"
commit_repo "empty guard"
run edit-config ok 3
check "the config file is watched even when the guard list is empty" guard_stop

setup
git -C "$T/repo" mv .autoloop/config loop.conf
echo 'AUTOLOOP_GUARD_FILES=""' >>"$T/repo/loop.conf"
commit_repo "config elsewhere"
export AUTOLOOP_CONFIG=loop.conf
run edit-config ok 3
check "a config file outside the guard list (AUTOLOOP_CONFIG) is watched too" guard_stop
unset AUTOLOOP_CONFIG

setup
echo 'base' >"$T/repo/rules.txt"
echo 'AUTOLOOP_GUARD_FILES="rules.txt"' >>"$T/repo/.autoloop/config"
commit_repo "custom guard"
run edit-claude-md ok 3
check "files not in a custom guard list are not watched (CLAUDE.md)" sh -c "[ $code -eq 1 ] && grep -q 'uncommitted changes after the cycle' '$T/out.log' && ! grep -q 'stopping: a watched file' '$T/out.log'"

setup
echo 'AUTOLOOP_GUARD_CLAUDE_JSON=no' >>"$T/repo/.autoloop/config"
commit_repo "no claude.json"
run claude-json-mcp ok 1
check "AUTOLOOP_GUARD_CLAUDE_JSON=no: ~/.claude.json is not compared" sh -c "[ $code -eq 0 ] && [ $(requests) -eq 1 ]"

setup
git -C "$T/repo" rm -q .autoloop/config
commit_repo "no config"
run ready ok 3
check "no config file: exit 2 without running the cycle" sh -c "[ $code -eq 2 ] && [ ! -s '$T/calls' ]"

setup
mkdir -p "$T/elsewhere"
cp "$T/repo/.autoloop/config" "$T/elsewhere/config"
git -C "$T/repo" rm -q .autoloop/config
ln -s "$T/elsewhere/config" "$T/repo/.autoloop/config"
commit_repo "link"
run ready ok 3
check "config file is a symlink: exit 2" sh -c "[ $code -eq 2 ] && [ ! -s '$T/calls' ]"

setup
echo 'AUTOLOOP_VERIFY_CMD=' >>"$T/repo/.autoloop/config"
commit_repo "no verify"
run ready ok 3
check "AUTOLOOP_VERIFY_CMD missing: exit 2 without running the cycle" sh -c "[ $code -eq 2 ] && [ ! -s '$T/calls' ]"

setup
echo 'AUTOLOOP_CYCLE_CMD=' >>"$T/repo/.autoloop/config"
commit_repo "no cycle"
run ready ok 3
check "AUTOLOOP_CYCLE_CMD missing: exit 2" sh -c "[ $code -eq 2 ] && [ ! -s '$T/calls' ]"

setup
git -C "$T/repo" rm -q .autoloop/verify.sh
commit_repo "no verify script"
run ready ok 3
check "the verify script is missing: stops without running the cycle" sh -c "[ $code -eq 1 ] && [ ! -s '$T/calls' ]"

# ---- the cycle's report ----
setup
run bad-sha ok 3
check "the sha in cycle.json is not the head: stops without writing request" sh -c "[ $code -eq 1 ] && [ ! -e '$T/repo/.deploy/request' ]"

setup
run dirty ok 3
check "uncommitted changes after the cycle: stops" sh -c "[ $code -eq 1 ] && grep -q 'uncommitted' '$T/out.log'"

setup
run no-json ok 3
check "no cycle.json: stops" sh -c "[ $code -eq 1 ] && grep -q 'no cycle.json' '$T/out.log'"

setup
run fail-exit ok 3
check "the cycle command fails: stops" sh -c "[ $code -eq 1 ] && grep -q 'exited with an error' '$T/out.log'"

setup
git -C "$T/repo" switch -q -c feat/x
run ready ok 3
check "not on main: stops without running the cycle" sh -c "[ $code -eq 1 ] && [ ! -s '$T/calls' ]"

[ "$FAIL" -eq 0 ] && chmod -R u+w "$TOP" && rm -r "$TOP"
echo
echo "pass $PASS / fail $FAIL"
[ "$FAIL" -eq 0 ]
