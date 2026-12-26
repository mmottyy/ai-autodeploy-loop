#!/bin/sh
# The Codex-style wrapper with AUTOLOOP_AGENT=claude: real loop and Git, stub Claude Code, gitleaks and host. No network.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
export GIT_AUTHOR_NAME=test GIT_COMMITTER_NAME=test
export GIT_AUTHOR_EMAIL=test@example.invalid GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
unset AUTOLOOP_CONFIG AUTOLOOP_AGENT AUTOLOOP_CODEX_ISOLATION AUTOLOOP_CODEX_TIMEOUT CODEX_HOME

mkdir "$TEST_ROOT/bin"
export PATH="$TEST_ROOT/bin:$PATH"
cat >"$TEST_ROOT/bin/claude" <<'EOF'
#!/bin/sh
set -eu
CASE=$(dirname "$HOME")
MODE=$(cat "$CASE/mode")
echo call >>"$CASE/calls"
[ -z "${ANTHROPIC_API_KEY:-}${ANTHROPIC_AUTH_TOKEN:-}${OTHER_TOKEN:-}" ]
[ "${CLAUDE_CODE_DISABLE_AUTO_MEMORY:-}" = 1 ]
[ ! -e "/proc/$$/fd/9" ]
[ "$*" = '-p --output-format json --dangerously-skip-permissions --strict-mcp-config --setting-sources user --no-session-persistence' ]
cat >"$CASE/prompt"
grep -q 'Selected BACKLOG.md entry (line 4)' "$CASE/prompt"
case $(git branch --show-current) in feat/*) ;; *) exit 2 ;; esac
result() { jq -n --arg text "$1" '{type: "result", subtype: "success", is_error: false, result: $text}'; }
case $MODE in
  needs-human) result '{"status":"needs-human"}'; exit 0 ;;
  partial) echo partial >>app.txt; result '{"status":"needs-dependency"}'; exit 0 ;;
  is-error) jq -n '{type: "result", is_error: true, result: "{\"status\":\"ready\"}"}'; exit 0 ;;
  prose) result 'Done. fixture-secret {"status":"ready"}'; exit 0 ;;
  exit) echo fixture-secret; exit 3 ;;
  edit-settings) echo '{"permissions":{}}' >"$HOME/.claude/settings.json" ;;
  edit-project-settings) mkdir -p .claude; echo '{}' >.claude/settings.json ;;
  edit-claude-md) echo changed >CLAUDE.md ;;
  edit-user-rules) mkdir -p "$HOME/.claude/rules"; echo changed >"$HOME/.claude/rules/x.md" ;;
  workspace-credentials) mkdir -p .claude; cp "$HOME/.claude/.credentials.json" .claude/.credentials.json ;;
esac
echo change >>app.txt
printf '%s\n' "$(result "$(printf '```json\n{"status":"ready"}\n```')")"
EOF
cat >"$TEST_ROOT/bin/gitleaks" <<'EOF'
#!/bin/sh
set -eu
[ "$1 $2 $3 $4 $5" = 'git --pre-commit --staged --redact --ignore-gitleaks-allow' ]
git diff --cached --name-only >>"$CASE/scans"
EOF
chmod +x "$TEST_ROOT/bin/"*

setup() {
  export MODE="$1"
  CASE=$(mktemp -d "$TEST_ROOT/case.XXXXXX")
  export CASE HOME="$CASE/home"
  printf '%s\n' "$MODE" >"$CASE/mode"
  mkdir -p "$HOME/.claude"
  printf '{"claudeAiOauth":"fixture-secret"}\n' >"$HOME/.claude/.credentials.json"
  printf '{"model":"opus"}\n' >"$HOME/.claude/settings.json"
  case $MODE in
    hooks) printf '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"true"}]}]}}\n' >"$HOME/.claude/settings.json" ;;
    helper) printf '{"apiKeyHelper":"echo key"}\n' >"$HOME/.claude/settings.json" ;;
    plugin) printf '{"enabledPlugins":{"x@y":true}}\n' >"$HOME/.claude/settings.json" ;;
    otel-helper) printf '{"otelHeadersHelper":"/bin/true"}\n' >"$HOME/.claude/settings.json" ;;
    status-line) printf '{"statusLine":{"type":"command","command":"true"}}\n' >"$HOME/.claude/settings.json" ;;
    drop-in) mkdir -p "$CASE/etc/managed-settings.d"
      printf '{"gcpAuthRefresh":"true"}\n' >"$CASE/etc/managed-settings.d/10-x.json" ;;
    setting-*) printf '%s\n' "$SETTINGS" >"$HOME/.claude/settings.json" ;;
    settings-env) printf '{"env":{"ANTHROPIC_API_KEY":"x"}}\n' >"$HOME/.claude/settings.local.json" ;;
  esac
  git init -q -b main "$CASE/repo"
  cd "$CASE/repo"
  mkdir .autoloop
  cp "$ROOT/container/config.claude.example" .autoloop/config
  # shellcheck disable=SC2016
  sed -e 's|"/\.dockerenv"|"$CASE/docker-marker"|' -e 's| /proc/self/status| "$CASE/process-status"|' \
    -e 's|/etc/claude-code/|"$CASE"/etc/|g' \
    "$ROOT/container/codex-cycle.sh" >.autoloop/codex-cycle.sh
  cp "$ROOT/container/codex-supervise.py" .autoloop/
  cp "$ROOT/examples/codex/autocycle.md" .autoloop/autocycle.md
  cat >"$CASE/process-status" <<'EOF'
Uid: 1000 1000 1000 1000
CapPrm: 0000000000000000
CapEff: 0000000000000000
CapBnd: 0000000000000000
NoNewPrivs: 1
Seccomp: 2
EOF
  if [ "$MODE" != no-docker-marker ]; then touch "$CASE/docker-marker"; fi
  if [ "$MODE" = unknown-agent ]; then sed -i 's/AUTOLOOP_AGENT=claude/AUTOLOOP_AGENT=other/' .autoloop/config; fi
  printf '.deploy/\n' >.gitignore
  printf '# Backlog\n## Next\n- [x] Done\n- [ ] First task\n- [ ] Second task\n' >BACKLOG.md
  echo original >CLAUDE.md
  if [ "$MODE" = tracked-credentials ]; then
    mkdir .claude
    cp "$HOME/.claude/.credentials.json" .claude/.credentials.json
  fi
  cat >.autoloop/verify.sh <<'EOF'
set -eu
[ -z "${ANTHROPIC_API_KEY:-}${OTHER_TOKEN:-}" ]
echo "$(git branch --show-current)" >>"$(dirname "$HOME")/verifies"
EOF
  git add .
  git commit -qm init
  original=$(git rev-parse HEAD)
}

run() {
  code=0
  ANTHROPIC_API_KEY=fixture-secret ANTHROPIC_AUTH_TOKEN=fixture-secret OTHER_TOKEN=fixture-secret \
    MAX_CYCLES=1 POLL=1 RESULT_TIMEOUT=2 sh "$ROOT/container/autoloop.sh" >"$CASE/log" 2>&1 || code=$?
  if grep -q fixture-secret "$CASE/log"; then
    echo "FAIL ($MODE): a credential or model text reached the loop log"
    exit 1
  fi
}

check_stop() {
  if [ "$code" -eq "${2:-1}" ] && [ ! -e .deploy/request ] && grep -qF "$1" "$CASE/log" &&
    [ "$(git rev-parse main)" = "$original" ]; then
    echo "ok - $MODE"
  else
    echo "FAIL ($MODE): expected $1, exit ${2:-1}, no request and main unchanged; got exit $code"
    cat "$CASE/log"
    exit 1
  fi
}

# Settings that run nothing must not stop the loop.
SETTINGS='{"model":"opus","disableAllHooks":true,"syncClaudeAiPlugins":false,"enabledPlugins":{"x@y":false},"permissions":{"allow":["Bash(npm test)"]}}'
setup setting-harmless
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
[ "$code" -eq 0 ] || { cat "$CASE/log"; exit 1; }
[ "$(git rev-list --count "$original..main")" -eq 2 ]
jq -e --arg sha "$(git rev-parse main)" '.status == "ready" and .sha == $sha' .deploy/cycle.json >/dev/null
grep -qxF -- '- [x] First task' BACKLOG.md
grep -qxF -- '- [ ] Second task' BACKLOG.md
[ "$(cat "$CASE/scans")" = "$(printf 'app.txt\nBACKLOG.md')" ]
[ -z "$(git branch --list 'feat/*')" ]
[ "$(git log -2 --format=%s main)" = "$(printf 'docs: mark backlog item complete: First task\nfeat: First task')" ]
echo "ok - ready"

for mode in hooks helper plugin otel-helper status-line settings-env drop-in; do
  setup "$mode"
  run
  check_stop 'Claude Code preflight failed'
  [ ! -e "$CASE/calls" ]
done

# Everything the settings reference lists as running a command, and names that do not exist yet.
for key in awsAuthRefresh awsCredentialExport customHeadersHelper fileSuggestion gcpAuthRefresh policyHelper \
  processWrapper sshHostCommands subagentStatusLine prependPlugins appendPlugins futureTokenHelper futureLoginCommand; do
  SETTINGS="{\"$key\":\"/bin/true\"}"
  setup "setting-$key"
  run
  check_stop 'Claude Code preflight failed'
  [ ! -e "$CASE/calls" ]
done

for SETTINGS in '{"sandbox":{"ripgrep":{"command":"/bin/true"}}}' '{"sandbox":{"bwrapPath":"/bin/true"}}' \
  '{"extraKnownMarketplaces":{"x":{"source":{"source":"url","headersHelper":"/bin/true"}}}}' \
  '{"enabledPlugins":{"x@y":["1.0.0"]}}'; do
  setup setting-nested
  run
  check_stop 'Claude Code preflight failed'
  [ ! -e "$CASE/calls" ]
done

setup unknown-agent
run
check_stop 'AUTOLOOP_AGENT must be codex or claude' 2

setup no-docker-marker
run
check_stop 'Docker container marker /.dockerenv is missing'
[ ! -e "$CASE/calls" ]

setup tracked-credentials
run
check_stop 'Claude credentials are tracked by Git' 2

setup needs-human
run
check_stop 'a human decision is needed'
jq -e '.status == "needs-human" and (.summary | startswith("Claude Code stopped"))' .deploy/cycle.json >/dev/null
# Nothing to keep: back on main and the empty feature branch is gone.
[ "$(git branch --show-current)" = main ] && [ -z "$(git branch --list 'feat/*')" ] && [ -z "$(git status --porcelain)" ]

setup partial
run
check_stop 'a new dependency is needed'
# Partial work is kept as a scanned wip commit on the feature branch; main stays clean.
[ "$(git branch --show-current)" = main ] && [ -z "$(git status --porcelain)" ]
feature=$(git branch --list 'feat/*' --format='%(refname:short)')
[ "$(git log -1 --format=%s "$feature")" = 'wip: needs-dependency: First task' ]
[ "$(git rev-parse "$feature~1")" = "$original" ]
[ "$(cat "$CASE/scans")" = app.txt ]
echo "ok - partial work kept"

setup is-error
run
check_stop 'no cycle.json (Claude Code returned no report)'

setup prose
run
check_stop 'invalid Claude Code JSON report'


setup exit
run
check_stop 'the cycle reported an error'
jq -e '.summary | startswith("Claude Code exec failed")' .deploy/cycle.json >/dev/null

for mode in edit-settings edit-project-settings edit-claude-md edit-user-rules workspace-credentials; do
  setup "$mode"
  run
  check_stop 'a watched file'
  [ ! -e "$CASE/scans" ]
done

echo "all claude wrapper tests passed"
