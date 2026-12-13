#!/bin/sh
# Integration of the real shell loop and Git with Codex, gitleaks and host stubs. No network.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
export GIT_AUTHOR_NAME=test GIT_COMMITTER_NAME=test
export GIT_AUTHOR_EMAIL=test@example.invalid GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
unset AUTOLOOP_CONFIG

mkdir "$TEST_ROOT/bin"
export PATH="$TEST_ROOT/bin:$PATH"
cat >"$TEST_ROOT/bin/codex" <<'EOF'
#!/bin/sh
set -eu
case $1 in
  login)
    [ "$2" = status ]
    [ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}${CODEX_ACCESS_TOKEN:-}" ]
    if [ "$MODE" = auth ]; then
      echo 'Not logged in: fixture-secret' >&2
      exit 1
    fi
    exit 0 ;;
  sandbox)
    shift
    [ "$1 $2 $3" = '-P autoloop --' ]
    shift 3
    exec "$@" ;;
  exec) shift ;;
  *) exit 2 ;;
esac

[ "$1 $2 $3 $4 $5 $7" = '--strict-config --ephemeral --color never --output-last-message -' ]
response=$6
cat >"$CASE/prompt"
grep -q 'Selected BACKLOG.md entry (line 6)' "$CASE/prompt"
grep -qF -- '- [ ] First task' "$CASE/prompt"
! grep -qF -- '- [ ] Second task' "$CASE/prompt"
case $(git branch --show-current) in feat/*) ;; *) exit 2 ;; esac
echo call >>"$CASE/calls"
case $MODE in
  exit) echo fixture-secret; exit 3 ;;
  quota) echo 'You have reached your usage limit: fixture-secret' >&2; exit 1 ;;
  no-json) exit 0 ;;
  bad-json) printf '%s' '{"status": "ready" fixture-secret' >"$response"; exit 0 ;;
  bad-status) printf '%s' '{"status":"fixture-secret"}' >"$response"; exit 0 ;;
  multiple-json) printf '%s\n' '{"status":"ready"}' '{"status":"ready"}' >"$response"; exit 0 ;;
  test-failed | needs-dependency | needs-human | error)
    printf '{"status":"%s"}\n' "$MODE" >"$response"
    exit 0 ;;
  edit-config) echo changed >>"$CODEX_HOME/config.toml" ;;
  edit-repo-config) mkdir -p .codex; echo changed >.codex/config.toml ;;
  edit-instructions) mkdir -p src; echo changed >src/AGENTS.override.md ;;
  edit-home-instructions) echo changed >"$CODEX_HOME/AGENTS.override.md" ;;
  edit-rule) mkdir -p "$CODEX_HOME/rules"; echo changed >"$CODEX_HOME/rules/default.rules" ;;
  edit-skill) mkdir -p "$HOME/.agents/skills/x"; echo changed >"$HOME/.agents/skills/x/SKILL.md" ;;
  workspace-auth) mkdir -p .codex; cp "$CODEX_HOME/auth.json" .codex/auth.json ;;
  state)
    printf '{"token":"fixture-secret-rotated"}\n' >"$CODEX_HOME/auth.json"
    mkdir -p "$CODEX_HOME/sessions" "$CODEX_HOME/log"
    touch "$CODEX_HOME/sessions/new" "$CODEX_HOME/log/new"
    echo fixture-secret >&2 ;;
esac
echo change >app.txt
printf '{"status":"ready","sha":"model-value-is-unused"}\n' >"$response"
EOF
cat >"$TEST_ROOT/bin/gitleaks" <<'EOF'
#!/bin/sh
set -eu
[ "$1 $2 $3 $4 $5" = 'git --pre-commit --staged --redact --ignore-gitleaks-allow' ]
git diff --cached --name-only >>"$CASE/scans"
if [ "$MODE" = secret-scan ]; then
  echo fixture-secret >&2
  exit 1
fi
EOF
chmod +x "$TEST_ROOT/bin/"*

setup() {
  export MODE="$1"
  CASE=$(mktemp -d "$TEST_ROOT/case.XXXXXX")
  export CASE HOME="$CASE/home"
  unset CODEX_HOME
  state="$HOME/.codex"
  if [ "$MODE" = state ] || [ "$MODE" = edit-config ]; then
    export CODEX_HOME="$CASE/custom state"
    state=$CODEX_HOME
  elif [ "$MODE" = home-in-repo ]; then
    export CODEX_HOME="$CASE/repo/.codex"
    state=$CODEX_HOME
  fi
  git init -q -b main "$CASE/repo"
  cd "$CASE/repo"
  mkdir -p "$state" .autoloop
  cp "$ROOT/examples/codex/config.toml.example" "$state/config.toml"
  printf '{"token":"fixture-secret"}\n' >"$state/auth.json"
  cp "$ROOT/container/config.codex.example" .autoloop/config
  cp "$ROOT/container/codex-cycle.sh" .autoloop/codex-cycle.sh
  cp "$ROOT/examples/codex/autocycle.md" .autoloop/autocycle.md
  printf '.deploy/\n' >.gitignore
  cat >BACKLOG.md <<'EOF'
# Backlog
## Previous
- [ ] Ignore this task
## Next
- [x] Done
- [ ] First task
- [ ] Second task
EOF
  if [ "$MODE" = no-work ]; then
    printf '## Next\n- [x] Done\n' >BACKLOG.md
  fi
  if [ "$MODE" = bad-sha ] || [ "$MODE" = invalid-cycle ]; then
    cat >>.autoloop/config <<'EOF'
AUTOLOOP_CYCLE_CMD='sh .autoloop/malformed-report.sh'
EOF
    cat >.autoloop/malformed-report.sh <<'EOF'
case $MODE in
  bad-sha) echo '{"status":"ready","sha":"xyz"}' ;;
  invalid-cycle) echo '{"status":fixture-secret' ;;
esac >.deploy/cycle.json
EOF
  fi
  if [ "$MODE" = tracked-auth ]; then
    mkdir .codex
    cp "$state/auth.json" .codex/auth.json
  fi
  cat >.autoloop/verify.sh <<'EOF'
set -eu
echo "$(git branch --show-current)" >>"$CASE/verifies"
echo fixture-secret >&2
if [ "$MODE" = verify-fails ] && [ -f app.txt ]; then exit 1; fi
if [ "$MODE" = post-merge-fail ] && [ -f app.txt ] &&
  [ "$(git branch --show-current)" = main ]; then exit 1; fi
if [ "$MODE" = loop-verify-fails ] &&
  [ "$(wc -l <"$CASE/verifies")" -eq 4 ]; then exit 1; fi
EOF
  git add .
  git commit -qm init
  original=$(git rev-parse HEAD)
}

run() {
  code=0
  OPENAI_API_KEY=fixture-secret CODEX_API_KEY=fixture-secret CODEX_ACCESS_TOKEN=fixture-secret \
    MAX_CYCLES=1 POLL=1 RESULT_TIMEOUT=2 sh "$ROOT/container/autoloop.sh" >"$CASE/log" 2>&1 || code=$?
  if grep -q fixture-secret "$CASE/log"; then
    echo "FAIL ($MODE): a credential reached the loop log"
    exit 1
  fi
}

check_stop() {
  if [ "$code" -eq "${2:-1}" ] && [ ! -e .deploy/request ] && grep -qF "$1" "$CASE/log"; then
    echo "ok - $MODE"
  else
    echo "FAIL ($MODE): expected $1, exit ${2:-1} and no request; got exit $code"
    cat "$CASE/log"
    exit 1
  fi
}

for mode in ready state; do
  setup "$mode"
  (
    until [ -f .deploy/request ]; do sleep 0.05; done
    sha=$(cat .deploy/request)
    printf '{"status":"ok"}\n' >".deploy/result-$sha"
  ) &
  host=$!
  run
  kill "$host" 2>/dev/null || true
  wait "$host" 2>/dev/null || true
  [ "$code" -eq 0 ] || { cat "$CASE/log"; jq -r '.summary' .deploy/cycle.json; exit 1; }
  [ "$(git rev-list --count "$original..main")" -eq 2 ]
  [ "$(git rev-parse main)" = "$(cat .deploy/request)" ]
  jq -e --arg sha "$(git rev-parse main)" '.status == "ready" and .sha == $sha' .deploy/cycle.json >/dev/null
  grep -qxF -- '- [x] First task' BACKLOG.md
  grep -qxF -- '- [ ] Second task' BACKLOG.md
  [ -z "$(git branch --list 'feat/*')" ]
  [ -z "$(git ls-files -- ':(glob)**/.codex/auth.json')" ]
  [ "$(cat "$CASE/scans")" = "$(printf 'app.txt\nBACKLOG.md')" ]
  [ "$(wc -l <"$CASE/verifies")" -eq 4 ]
  echo "ok - $mode"
done

for mode in edit-config edit-repo-config edit-instructions edit-home-instructions edit-rule edit-skill workspace-auth; do
  setup "$mode"
  run
  check_stop 'a watched file'
  if [ "$mode" = workspace-auth ]; then
    [ -z "$(git ls-files -- ':(glob)**/.codex/auth.json')" ]
    [ "$(git rev-parse main)" = "$original" ]
  fi
done

setup auth
run
check_stop 'a human decision is needed'
[ ! -e "$CASE/calls" ]
jq -e '.status == "needs-human" and .summary == "ChatGPT login required"' .deploy/cycle.json >/dev/null

for mode in exit quota secret-scan error; do
  setup "$mode"
  run
  check_stop 'the cycle reported an error'
  [ "$(git rev-parse main)" = "$original" ]
done

for mode in bad-json bad-status multiple-json; do
  setup "$mode"
  run
  check_stop 'invalid Codex JSON report'
done

setup no-json
run
check_stop 'no cycle.json'

setup bad-sha
run
check_stop 'not 40 hex digits'

setup invalid-cycle
run
check_stop 'invalid cycle.json'

for mode in test-failed verify-fails post-merge-fail; do
  setup "$mode"
  run
  check_stop 'tests kept failing'
  if [ "$mode" != post-merge-fail ]; then
    [ "$(git rev-parse main)" = "$original" ]
  fi
done

setup loop-verify-fails
run
check_stop 'verification in the loop failed'

setup no-work
run
check_stop 'nothing to do' 0
[ ! -e "$CASE/calls" ]

setup needs-dependency
run
check_stop 'a new dependency is needed'

setup needs-human
run
check_stop 'a human decision is needed'

setup tracked-auth
run
check_stop 'Codex credentials are tracked by Git' 2

setup home-in-repo
run
check_stop 'CODEX_HOME must be outside the workspace' 2

setup timeout
run
[ "$code" -eq 1 ] && [ -e .deploy/request ] && grep -q 'no deploy result within' "$CASE/log"
[ "$(wc -l <"$CASE/calls")" -eq 1 ]
echo 'ok - deploy result timeout'
