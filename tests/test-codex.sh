#!/bin/sh
# Integration of the real shell loop and Git with Codex, gitleaks and host stubs. No network.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
export GIT_AUTHOR_NAME=test GIT_COMMITTER_NAME=test
export GIT_AUTHOR_EMAIL=test@example.invalid GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
unset AUTOLOOP_CONFIG AUTOLOOP_CODEX_ISOLATION AUTOLOOP_CODEX_TIMEOUT

# A collision must preserve both files, and a linked workspace must stay untouched.
(
  cd "$TEST_ROOT"
  CODEX_SOURCE_ONLY=yes
  # shellcheck disable=SC1091
  . "$ROOT/container/codex-cycle.sh"
  date() { echo 20260101T000000Z; }
  log() { echo "$*"; }
  mkdir .deploy
  echo old >.deploy/request
  archive=.deploy/request-stale-20260101T000000Z-$$
  echo saved >"$archive"
  if codex_archive_stale_request; then exit 1; fi
  [ "$(cat "$archive")" = saved ]
  [ "$(cat .deploy/request)" = old ]
  mv .deploy outside
  ln -s outside .deploy
  if codex_archive_stale_request; then exit 1; fi
  [ "$(cat outside/request)" = old ]
)
echo 'ok - reject archive collision and linked .deploy'

mkdir "$TEST_ROOT/bin"
export PATH="$TEST_ROOT/bin:$PATH"
cat >"$TEST_ROOT/bin/codex" <<'EOF'
#!/bin/sh
set -eu
operation=$1
shift
CASE=$(dirname "$HOME")
MODE=$(cat "$CASE/mode")
export CASE MODE
printf '%s\n' "$operation" >>"$CASE/codex-operations"
[ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}${CODEX_ACCESS_TOKEN:-}${OTHER_TOKEN:-}" ]
[ ! -e "/proc/$$/fd/9" ]
[ "$1" = -c ]
case $2 in 'projects={ "'*'" = { trust_level = "untrusted" } }') ;; *) exit 2 ;; esac
shift 2
[ "$1 $2 $3 $4 $5 $6 $7 $8" = '-c approval_policy="never" -c forced_login_method="chatgpt" -c mcp_servers={} -c notify=[]' ]
shift 8
[ "$1 $2 $3 $4 $5 $6" = '--disable hooks --disable apps --disable plugins' ]
shift 6

case $operation in
  mcp)
    [ "$1 $2" = 'list --json' ]
    if [ "$MODE" = active-mcp ]; then printf '[{}]\n'; else printf '[]\n'; fi
    exit 0 ;;
  app-server)
    [ "$*" = '-c skills.bundled.enabled=false' ]
    read -r request
    case $request in *'"initialize"'*) ;; *) exit 2 ;; esac
    echo 'fixture-secret' >&2
    echo '{"method":"remoteControl/status/changed","params":{}}'
    echo '{"id":1,"result":{"codexHome":"fixture-secret"}}'
    read -r request
    [ "$request" = '{"method": "initialized"}' ]
    read -r request
    case $request in *'"account/rateLimits/read"'*) ;; *) exit 2 ;; esac
    allowed=true used=20
    # Only an unattended start sets a ceiling. It must not reach the check after a failed run.
    if [ "$MODE" = capped-fail ]; then used=70; [ ! -e "$CASE/calls" ] || used=85; fi
    case $MODE in
      limited-*) allowed=false used=100 ;;
      quota*) if [ -e "$CASE/calls" ]; then allowed=false used=100; fi ;;
      usage-null) allowed=null used=100 ;;
      usage-error) echo '{"id":2,"error":{"code":-32600,"message":"fixture-secret"}}'; exit 0 ;;
      usage-bad) echo 'fixture-secret {'; exit 0 ;;
      usage-exit) exit 1 ;;
      usage-hang)
        setsid sh -c 'trap "" TERM; echo "$$" >"$CASE/tool.pid"; exec sleep 20' &
        wait ;;
      usage-skills) mkdir -p "$CODEX_HOME/skills"; echo changed >"$CODEX_HOME/skills/new" ;;
    esac
    reset=$(($(date +%s) + 3600))
    if [ "$MODE" = limited-badtime ]; then reset=99999999999; fi
    echo "$reset" >"$CASE/reset"
    printf '{"id":2,"result":{"accountId":"fixture-secret","ordinaryUsageAllowed":%s,"rateLimits":{"primary":{"usedPercent":%s,"windowDurationMins":300,"resetsAt":%s},"secondary":null}}}\n' "$allowed" "$used" "$reset"
    # A real server stays up until its client leaves.
    cat >/dev/null
    exit 0 ;;
  login)
    [ "$1" = status ]
    [ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}${CODEX_ACCESS_TOKEN:-}" ]
    case $MODE in
      auth) echo 'Not logged in: fixture-secret' >&2; exit 1 ;;
      api-auth) echo 'API key configured: fixture-secret' >&2; exit 0 ;;
      isolation-lost-after-login) rm -f "$CASE/docker-marker" ;;
    esac
    echo 'Logged in using ChatGPT' >&2
    exit 0 ;;
  exec) ;;
  *) exit 2 ;;
esac

[ "$1" = --dangerously-bypass-approvals-and-sandbox ]
shift
[ "$1 $2 $3 $4 $5 $7" = '--strict-config --ephemeral --color never --output-last-message -' ]
response=$6
cat >"$CASE/prompt"
if grep -qxF -- '- [x] First task' BACKLOG.md; then
  grep -q 'Selected BACKLOG.md entry (line 7)' "$CASE/prompt"
  grep -qF -- '- [ ] Second task' "$CASE/prompt"
else
  grep -q 'Selected BACKLOG.md entry (line 6)' "$CASE/prompt"
  grep -qF -- '- [ ] First task' "$CASE/prompt"
  ! grep -qF -- '- [ ] Second task' "$CASE/prompt"
fi
case $(git branch --show-current) in feat/*) ;; *) exit 2 ;; esac
echo call >>"$CASE/calls"
case $MODE in
  interrupt | interrupt-policy)
    if [ "$MODE" = interrupt-policy ]; then echo changed >>"$CODEX_HOME/config.toml"; fi
    touch "$CASE/ready"
    exec sleep 20 ;;
  hold)
    while [ ! -f "$CASE/release-agent" ]; do sleep 0.05; done ;;
  agent-timeout)
    setsid sh -c 'trap "" TERM; echo "$$" >"$CASE/tool.pid"; exec sleep 20' &
    wait ;;
  exit | capped-fail) echo fixture-secret; exit 3 ;;
  quota*)
    echo partial >>app.txt
    if [ "$MODE" = quota-staged ]; then git add app.txt; fi
    echo 'You have reached your usage limit: fixture-secret' >&2; exit 1 ;;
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
  edit-control) echo '# changed' >>.autoloop/codex-cycle.sh ;;
  add-linked-policy) mkdir -p src; ln -s "$CODEX_HOME/auth.json" src/AGENTS.md ;;
  add-hardlinked-policy) mkdir -p src; ln "$CODEX_HOME/auth.json" src/AGENTS.md ;;
  edit-rule) mkdir -p "$CODEX_HOME/rules"; echo changed >"$CODEX_HOME/rules/default.rules" ;;
  edit-skill) mkdir -p "$HOME/.agents/skills/x"; echo changed >"$HOME/.agents/skills/x/SKILL.md" ;;
  workspace-auth) mkdir -p .codex; cp "$CODEX_HOME/auth.json" .codex/auth.json ;;
  state)
    printf '{"token":"fixture-secret-rotated"}\n' >"$CODEX_HOME/auth.json"
    mkdir -p "$CODEX_HOME/sessions" "$CODEX_HOME/log"
    touch "$CODEX_HOME/sessions/new" "$CODEX_HOME/log/new"
    echo fixture-secret >&2 ;;
esac
echo change >>app.txt
printf '{"status":"ready","sha":"model-value-is-unused"}\n' >"$response"
EOF
cat >"$TEST_ROOT/bin/gitleaks" <<'EOF'
#!/bin/sh
set -eu
[ "$1 $2 $3 $4 $5" = 'git --pre-commit --staged --redact --ignore-gitleaks-allow' ]
git diff --cached --name-only >>"$CASE/scans"
if [ "$MODE" = secret-scan ] || [ "$MODE" = quota-secret ]; then
  echo fixture-secret >&2
  exit 1
fi
EOF
chmod +x "$TEST_ROOT/bin/"*

setup() {
  export MODE="$1"
  CASE=$(mktemp -d "$TEST_ROOT/case.XXXXXX")
  export CASE HOME="$CASE/home"
  printf '%s\n' "$MODE" >"$CASE/mode"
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
  # Substitute just the OS inputs in the fixture, with $CASE resolved by the fixture script.
  # shellcheck disable=SC2016
  sed -e 's|"/\.dockerenv"|"$CASE/docker-marker"|' -e 's| /proc/self/status| "$CASE/process-status"|' \
    "$ROOT/container/codex-cycle.sh" >.autoloop/codex-cycle.sh
  cp "$ROOT/container/codex-supervise.py" "$ROOT/container/codex-usage.py" .autoloop/
  if [ "$MODE" = usage-hang ]; then
    sed -i 's/codex-supervise.py 30 /codex-supervise.py 1 /' .autoloop/codex-cycle.sh
  fi
  cat >"$CASE/process-status" <<'EOF'
Uid: 1000 1000 1000 1000
CapPrm: 0000000000000000
CapEff: 0000000000000000
CapBnd: 0000000000000000
NoNewPrivs: 1
Seccomp: 2
EOF
  if [ "$MODE" != no-docker-marker ]; then touch "$CASE/docker-marker"; fi
  case $MODE in
    isolation-unset) sed -i '/^export AUTOLOOP_CODEX_ISOLATION=/d' .autoloop/config ;;
    isolation-unknown) sed -i 's/AUTOLOOP_CODEX_ISOLATION=docker/AUTOLOOP_CODEX_ISOLATION=other/' .autoloop/config ;;
    docker-root) sed -i 's/^Uid:.*/Uid: 0 0 0 0/' "$CASE/process-status" ;;
    docker-capabilities) sed -i 's/^CapBnd:.*/CapBnd: 0000000000000001/' "$CASE/process-status" ;;
    docker-privilege-gain) sed -i 's/^NoNewPrivs:.*/NoNewPrivs: 0/' "$CASE/process-status" ;;
    docker-no-seccomp) sed -i 's/^Seccomp:.*/Seccomp: 0/' "$CASE/process-status" ;;
  esac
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
  if [ "$MODE" = active-rules ]; then
    mkdir "$state/rules"
    touch "$state/rules/default.rules"
  fi
  if [ "$MODE" = legacy-acceptance-file ]; then
    printf 'exit 1\n' >.autoloop/acceptance.sh
  fi
  if [ "$MODE" = tracked-auth ]; then
    mkdir .codex
    cp "$state/auth.json" .codex/auth.json
  fi
  cat >.autoloop/verify.sh <<'EOF'
set -eu
[ ! -e "/proc/$$/fd/9" ]
[ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}${CODEX_ACCESS_TOKEN:-}${OTHER_TOKEN:-}" ]
CASE=$(dirname "$HOME")
MODE=$(cat "$CASE/mode")
echo "$(git branch --show-current)" >>"$CASE/verifies"
echo fixture-secret >&2
if [ "$MODE" = baseline-broken ]; then exit 1; fi
if [ "$MODE" = verify-fails ] && [ -f app.txt ]; then exit 1; fi
if [ "$MODE" = post-merge-fail ] && [ -f app.txt ] &&
  [ "$(git branch --show-current)" = main ]; then exit 1; fi
if [ "$MODE" = loop-verify-fails ] &&
  [ "$(wc -l <"$CASE/verifies")" -eq 4 ]; then exit 1; fi
if [ "$MODE" = edit-during-verify ] && [ -f app.txt ]; then
  printf '# changed\n' >>.autoloop/verify.sh
fi
if [ "$MODE" = request-during-verify ] && [ "$(wc -l <"$CASE/verifies")" -eq 4 ]; then
  printf 'external-owner\n' >.deploy/request
fi
EOF
  git add .
  git commit -qm init
  original=$(git rev-parse HEAD)
}

run() {
  code=0
  OPENAI_API_KEY=fixture-secret CODEX_API_KEY=fixture-secret CODEX_ACCESS_TOKEN=fixture-secret OTHER_TOKEN=fixture-secret \
    MAX_CYCLES="${1:-1}" POLL="${TEST_POLL:-1}" RESULT_TIMEOUT="${TEST_RESULT_TIMEOUT:-2}" \
    AUTOLOOP_CODEX_TIMEOUT="${TEST_CODEX_TIMEOUT:-900}" sh "$ROOT/container/autoloop.sh" \
    >"${RUN_LOG:-$CASE/log}" 2>&1 || code=$?
  if grep -q fixture-secret "$CASE/log"; then
    echo "FAIL ($MODE): a credential reached the loop log"
    exit 1
  fi
}

# The cycle itself succeeded: the loop published a request and then found no host.
check_no_result() {
  if [ "$code" -eq 1 ] && [ -f .deploy/request ] && grep -qF 'no deploy result within' "$CASE/log"; then
    echo "ok - $MODE"
  else
    echo "FAIL ($MODE): expected a deploy request; got exit $code"
    cat "$CASE/log"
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

for mode in isolation-unset isolation-unknown no-docker-marker docker-root docker-capabilities docker-privilege-gain docker-no-seccomp; do
  setup "$mode"
  run
  case $mode in
    isolation-*) check_stop 'set AUTOLOOP_CODEX_ISOLATION=docker' ;;
    no-docker-marker) check_stop 'Docker container marker /.dockerenv is missing' ;;
    *) check_stop 'Docker isolation check requires non-root' ;;
  esac
  [ ! -e "$CASE/codex-operations" ] && [ ! -e "$CASE/verifies" ]
  [ "$(git rev-parse HEAD)" = "$original" ]
done

setup isolation-lost-after-login
run
check_stop 'the cycle reported an error'
[ "$(cat "$CASE/codex-operations")" = "$(printf 'mcp\nmcp\nlogin\napp-server\napp-server')" ]
[ "$(git rev-parse HEAD)" = "$original" ]

for mode in ready state legacy-acceptance-file; do
  setup "$mode"
  (
    until [ -f .deploy/request ]; do sleep 0.05; done
    sha=$(cat .deploy/request)
    printf '{"status":"ok","sha":"%s"}\n' "$sha" >.deploy/.test-result
    mv -- .deploy/.test-result ".deploy/result-$sha"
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
  [ "$(git log -2 --format=%s main)" = "$(printf 'docs: mark backlog item complete: First task\nfeat: First task')" ]
  echo "ok - $mode"
done

for mode in edit-config edit-repo-config edit-instructions edit-home-instructions edit-rule edit-skill workspace-auth edit-control add-linked-policy add-hardlinked-policy edit-during-verify; do
  setup "$mode"
  run
  if [ "$mode" = add-linked-policy ] || [ "$mode" = add-hardlinked-policy ]; then
    check_stop 'could not compare watched files'
  else
    check_stop 'a watched file'
  fi
  [ "$(git rev-parse HEAD)" = "$original" ]
  [ ! -e "$CASE/scans" ]
  [ -z "$(git diff --cached --name-only)" ]
  if [ "$mode" = workspace-auth ]; then
    [ -z "$(git ls-files -- ':(glob)**/.codex/auth.json')" ]
    [ "$(git rev-parse main)" = "$original" ]
  fi
done

for mode in auth api-auth; do
  setup "$mode"
  run
  check_stop 'a human decision is needed'
  [ ! -e "$CASE/calls" ]
  jq -e '.status == "needs-human" and .summary == "ChatGPT login required"' .deploy/cycle.json >/dev/null
done

for mode in active-rules active-mcp; do
  setup "$mode"
  run
  check_stop 'Codex preflight failed'
  [ ! -e "$CASE/calls" ] && [ "$(git rev-parse HEAD)" = "$original" ]
  if [ "$mode" = active-mcp ]; then
    [ "$(cat "$CASE/codex-operations")" = mcp ]
  else
    [ ! -e "$CASE/codex-operations" ]
  fi
done

setup baseline-broken
run
check_stop 'verification failed before the first cycle'
[ ! -e "$CASE/calls" ]

setup request-during-verify
run
[ "$code" -eq 1 ] && [ "$(cat .deploy/request)" = external-owner ]
grep -q 'could not publish a new deploy request' "$CASE/log"
[ -z "$(find .deploy -name '.request.*' -print -quit)" ]
echo 'ok - publish never replaces a request that appears after the cycle'

setup wrong-result
(
  until [ -f .deploy/request ]; do sleep 0.05; done
  sha=$(cat .deploy/request)
  printf '{"status":"ok","sha":"%s"}\n' "$original" >.deploy/.test-result
  mv -- .deploy/.test-result ".deploy/result-$sha"
) &
host=$!
run 2
kill "$host" 2>/dev/null || true
wait "$host" 2>/dev/null || true
[ "$code" -eq 1 ] && [ "$(cat .deploy/request)" = "$(git rev-parse main)" ]
[ "$(wc -l <"$CASE/calls")" -eq 1 ]
grep -q 'invalid deploy result' "$CASE/log"
echo 'ok - a result for the wrong SHA cannot advance the loop'

setup two-cycles
(
  last=
  for _ in 1 2; do
    until [ -f .deploy/request ] && { current=$(cat .deploy/request 2>/dev/null) && [ "$current" != "$last" ]; }; do
      sleep 0.05
    done
    printf '{"status":"ok","sha":"%s"}\n' "$current" >.deploy/.test-result
    mv -- .deploy/.test-result ".deploy/result-$current"
    printf '%s\n' "$current" >>"$CASE/handled"
    last=$current
  done
) &
host=$!
run 2
kill "$host" 2>/dev/null || true
wait "$host" 2>/dev/null || true
[ "$code" -eq 0 ] || { cat "$CASE/log"; exit 1; }
first=$(sed -n '1p' "$CASE/handled")
[ "$(cat ".deploy/request-$first")" = "$first" ]
[ "$(cat .deploy/request)" = "$(git rev-parse main)" ]
[ "$(wc -l <"$CASE/handled")" -eq 2 ] && [ "$(git rev-list --count "$original..main")" -eq 4 ]
echo 'ok - two cycles archive only the acknowledged request'


# Without included usage: no prompt, no branch, a clean workspace and exit 75.
for mode in limited-known limited-badtime; do
  setup "$mode"
  run
  if [ "$mode" = limited-known ]; then
    reset=$(date -u -d "@$(cat "$CASE/reset")" +%Y-%m-%dT%H:%M:%SZ)
    check_stop "stopping: the agent usage limit is reached (resets at $reset)" 75
    jq -e --arg reset "$reset" '.status == "usage-limited" and .resets_at == $reset' .deploy/cycle.json >/dev/null
  else
    check_stop 'the agent usage limit is reached (reset time unknown)' 75
  fi
  [ ! -e "$CASE/calls" ] && [ "$(git rev-parse HEAD)" = "$original" ]
  [ "$(git branch --format='%(refname:short)')" = main ] && [ -z "$(git status --porcelain)" ]
done

# A ceiling for unattended starts: at 20% used, 20 refuses and 21 starts. An unknown state refuses too.
for mode in capped-at usage-null; do
  setup "$mode"
  export AUTOLOOP_MAX_USAGE=20
  run
  if [ "$mode" = capped-at ]; then
    check_stop 'the agent usage limit is reached (resets at ' 75
    grep -qx 'codex cycle: usage 300:20' "$CASE/log"
    grep -qx 'codex cycle: agent not started' "$CASE/log"
  else
    check_stop 'the agent usage limit is reached (reset time unknown)' 75
  fi
  [ ! -e "$CASE/calls" ] && [ "$(git branch --format='%(refname:short)')" = main ]
done
setup capped-below
export AUTOLOOP_MAX_USAGE=21
run
check_no_result
setup capped-fail
export AUTOLOOP_MAX_USAGE=80
run
check_stop 'the cycle reported an error'
unset AUTOLOOP_MAX_USAGE

# The usage runs out in the middle of a cycle.
setup quota
run
check_stop 'the agent usage limit is reached (resets at ' 75
grep -qx 'codex cycle: agent started' "$CASE/log" && ! grep -q 'agent not started' "$CASE/log"
[ "$(wc -l <"$CASE/calls")" -eq 1 ] && [ "$(git rev-parse HEAD)" = "$original" ]
[ "$(git branch --show-current)" = main ] && [ -z "$(git status --porcelain)" ]
[ "$(git log -1 --format=%s "$(git branch --list 'feat/*' --format='%(refname:short)')")" = 'wip: usage-limited: First task' ]
grep -qxF -- '- [ ] First task' BACKLOG.md

# The work cannot be saved, or the way back fails: keep everything and ask a human instead of exit 75.
real_git=$(command -v git)
for mode in quota-staged quota-secret quota-no-switch; do
  setup "$mode"
  if [ "$mode" = quota-no-switch ]; then
    mkdir "$CASE/bin"
    cat >"$CASE/bin/git" <<EOF
#!/bin/sh
case " \$* " in *" switch main "*) exit 1 ;; esac
exec "$real_git" "\$@"
EOF
    chmod +x "$CASE/bin/git"
    # shellcheck disable=SC2030 # local on purpose
    (PATH="$CASE/bin:$PATH"; run; echo "$code" >"$CASE/code")
    code=$(cat "$CASE/code")
  else
    run
  fi
  check_stop 'a human decision is needed'
  jq -e '.status == "needs-human" and (has("resets_at") | not)' .deploy/cycle.json >/dev/null
  [ "$(git rev-parse main)" = "$original" ] && [ -z "$(find .deploy -name 'request*' -print -quit)" ]
  case $(git branch --show-current) in feat/autocycle-*) ;; *) exit 1 ;; esac
  grep -qxF partial app.txt
  grep -qxF -- '- [ ] First task' BACKLOG.md
done

# An unreadable state never counts as a limit, and never blocks a start by hand.
for mode in usage-null usage-error usage-bad usage-exit usage-hang; do
  setup "$mode"
  run
  check_no_result
  [ "$(wc -l <"$CASE/calls")" -eq 1 ]
  grep -qF 'could not read the Codex usage state' "$CASE/log"
  if [ "$mode" = usage-hang ]; then
    [ ! -e "/proc/$(cat "$CASE/tool.pid")" ]
  fi
done

# A signal in the middle: no result, unless a watched file changed. The next start would accept the new hashes.
for mode in interrupt interrupt-policy; do
  setup "$mode"
  code=0
  MAX_CYCLES=1 setsid sh "$ROOT/container/autoloop.sh" >"$CASE/log" 2>&1 &
  loop=$!
  for _ in $(seq 200); do [ ! -e "$CASE/ready" ] || break; sleep 0.05; done
  kill -TERM "-$loop"
  wait "$loop" || code=$?
  if [ "$mode" = interrupt ]; then
    [ "$code" -eq 130 ] && grep -qE '^\[autoloop [0-9: -]+\] interrupted$' "$CASE/log"
    if grep -qE 'stopping: |cycle: result ' "$CASE/log"; then exit 1; fi
    echo "ok - $mode"
  else
    check_stop 'interrupted, and a watched file' 130
  fi
done

# The host reads whole lines. The output of a verifier must not hide the reason, nor a late signal replace it.
setup partial-output
cat >>.autoloop/config <<'EOF'
AUTOLOOP_VERIFY_CMD='printf 50; exit 1'
EOF
# This rm stands for the cleanup on exit: the signal arrives after the loop has said why it stops.
mkdir -p "$CASE/bin"
cat >"$CASE/bin/rm" <<EOF
#!/bin/sh
case "\$*" in "-rf -- /tmp/autoloop-codex."*) kill -TERM "\$PPID"; sleep 0.2 ;; esac
exec $(command -v rm) "\$@"
EOF
chmod +x "$CASE/bin/rm"
git commit -qam 'partial output'
run_with_stub() (
  # shellcheck disable=SC2030,SC2031 # local on purpose
  export PATH="$CASE/bin:$PATH"
  run
  exit "$code"
)
code=0
run_with_stub || code=$?
check_stop 'verification failed before the first cycle'
grep -qE '^\[autoloop [0-9: -]+\] stopping: verification failed' "$CASE/log"
if grep -qE '\] interrupted$' "$CASE/log"; then exit 1; fi

setup usage-skills
run
check_stop 'a watched file'
[ ! -e "$CASE/calls" ]

for mode in exit secret-scan error; do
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
    [ "$(git branch --show-current)" = main ] && [ -z "$(git status --porcelain)" ]
  fi
  if [ "$mode" = verify-fails ]; then
    feature=$(git branch --list 'feat/*' --format='%(refname:short)')
    [ "$(git log -1 --format=%s "$feature")" = 'wip: test-failed: First task' ]
    grep -qx 'codex cycle: result test-failed' "$CASE/log"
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

setup agent-timeout
TEST_CODEX_TIMEOUT=2 run
check_stop 'the cycle reported an error'
jq -e '.summary == "Codex execution timed out or was killed"' .deploy/cycle.json >/dev/null
[ -s "$CASE/tool.pid" ]
if kill -0 "$(cat "$CASE/tool.pid")" 2>/dev/null; then
  echo 'FAIL: a tool in a separate session survived the timeout'
  exit 1
fi
[ "$(git rev-parse HEAD)" = "$original" ] && [ ! -e "$CASE/scans" ]
echo 'ok - timeout reaps a TERM-ignoring tool in a separate session'

setup invalid-cycles
run unlimited
check_stop 'MAX_CYCLES must be a nonnegative integer' 2
[ ! -e "$CASE/verifies" ] && [ ! -e "$CASE/calls" ]

setup invalid-poll
TEST_POLL=0 run
check_stop 'POLL and RESULT_TIMEOUT must be positive integer seconds' 2
[ ! -e "$CASE/verifies" ] && [ ! -e "$CASE/calls" ]

setup hold
(
  TEST_RESULT_TIMEOUT=10 run
  printf '%s\n' "$code" >"$CASE/first-exit"
) &
owner=$!
wait_for_file() {
  for _ in $(seq 1 100); do
    [ -s "$1" ] && return 0
    sleep 0.05
  done
  return 1
}
wait_for_file "$CASE/calls"
RUN_LOG="$CASE/competitor.log" run
[ "$code" -eq 1 ] && grep -q 'workspace is locked' "$CASE/competitor.log"
[ "$(wc -l <"$CASE/calls")" -eq 1 ]
touch "$CASE/release-agent"
wait_for_file .deploy/request
RUN_LOG="$CASE/competitor.log" run
[ "$code" -eq 1 ] && grep -q 'workspace is locked' "$CASE/competitor.log"
sha=$(cat .deploy/request)
printf '{"status":"ok","sha":"%s"}\n' "$sha" >.deploy/.test-result
mv -- .deploy/.test-result ".deploy/result-$sha"
wait "$owner"
[ "$(cat "$CASE/first-exit")" -eq 0 ] && [ "$(wc -l <"$CASE/calls")" -eq 1 ]
echo 'ok - workspace lock covers agent execution and deploy-result wait'

# Start a fresh cycle regardless of the old payload or response.
for mode in pending acknowledged failed malformed dangling; do
  setup "$mode"
  mkdir .deploy
  old_result=.deploy/result-$original
  printf '%s\n' "$original" >.deploy/request
  case $mode in
    acknowledged|failed)
      status=ok
      if [ "$mode" = failed ]; then status=fail; fi
      printf '{"status":"%s","sha":"%s"}\n' "$status" "$original" >"$old_result"
      cp "$old_result" "$CASE/saved" ;;
    malformed) echo invalid >.deploy/request ;;
    dangling) ln -sfT missing .deploy/request ;;
  esac
  (
    # Never acknowledge the previous request.
    until sha=$(cat .deploy/request 2>/dev/null) &&
      [ "$sha" != "$original" ] && [ "$sha" != invalid ]; do sleep 0.05; done
    printf '{"status":"ok","sha":"%s"}\n' "$sha" >.deploy/.test-result
    mv -- .deploy/.test-result ".deploy/result-$sha"
  ) &
  host=$!
  run
  kill "$host" 2>/dev/null || true
  wait "$host" 2>/dev/null || true
  [ "$code" -eq 0 ] || { cat "$CASE/log"; exit 1; }
  [ "$(git rev-list --count "$original..main")" -eq 2 ]
  [ "$(cat .deploy/request)" = "$(git rev-parse main)" ]
  set -- .deploy/request-stale-*
  [ "$#" -eq 1 ] && [ "$(grep -Fc "archived startup request as $1" "$CASE/log")" -eq 1 ] || exit 1
  case $mode in
    dangling) [ "$(readlink "$1")" = missing ] ;;
    malformed) [ "$(cat "$1")" = invalid ] ;;
    *) [ "$(cat "$1")" = "$original" ] ;;
  esac
  if [ -f "$CASE/saved" ]; then cmp "$CASE/saved" "$old_result"; fi
  echo "ok - archive $mode request and complete a new cycle"
done

setup stale-result
(
  until [ -f .deploy/request ]; do sleep 0.05; done
  sha=$(cat .deploy/request)
  printf '{"status":"ok","sha":"%s"}\n' "$sha" >.deploy/.test-result
  touch -t 200001010000 .deploy/.test-result
  mv -- .deploy/.test-result ".deploy/result-$sha"
) &
host=$!
run 2
kill "$host" 2>/dev/null || true
wait "$host" 2>/dev/null || true
[ "$code" -eq 1 ] && [ "$(wc -l <"$CASE/calls")" -eq 1 ]
grep -q 'invalid deploy result' "$CASE/log"
echo 'ok - matching SHA in a stale result cannot advance the loop'
