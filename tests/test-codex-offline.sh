#!/bin/sh
set -eu
# Optional real CLI check. Uses only a disposable workspace and synthetic credentials.
root=$(cd "$(dirname "$0")/.." && pwd)
for tool in codex gitleaks python3 jq openssl; do
  command -v "$tool" >/dev/null || { printf 'missing %s\n' "$tool" >&2; exit 2; }
done
offline_dir=$(mktemp -d /tmp/autoloop-real-cli.XXXXXX)
trap 'rm -rf -- "$offline_dir"' EXIT
mkdir -m 700 "$offline_dir/state" "$offline_dir/tmp" "$offline_dir/app"
cp "$root/examples/codex/config.toml.example" "$offline_dir/state/config.toml"
git init -q "$offline_dir/app"
mkdir "$offline_dir/app/.autoloop"
cp "$root/container/codex-cycle.sh" "$root/container/codex-supervise.py" \
  "$root/container/codex-usage.py" "$offline_dir/app/.autoloop/"
printf '{"auth_mode":"apikey","OPENAI_API_KEY":"offline-synthetic-fixture"}\n' >"$offline_dir/state/auth.json"
cd "$offline_dir/app"
export CODEX_HOME="$offline_dir/state" TMPDIR="$offline_dir/tmp"
codex --version
CODEX_SOURCE_ONLY=yes
# shellcheck source=container/codex-cycle.sh
. ./.autoloop/codex-cycle.sh
unset CODEX_SOURCE_ONLY

if (unset AUTOLOOP_CODEX_ISOLATION; codex_preflight) 2>"$offline_dir/preflight.log"; then exit 1; fi
grep -Fq 'set AUTOLOOP_CODEX_ISOLATION=docker' "$offline_dir/preflight.log"
echo 'ok - the runner requires an explicit Docker opt-in'

# The stub regression suite checks the Docker gate with process-status fixtures.
# Stub only that gate here so the real CLI can be checked offline on a host.
codex_check_docker() { [ "${AUTOLOOP_CODEX_ISOLATION:-}" = docker ]; }
export AUTOLOOP_CODEX_ISOLATION=docker
codex_preflight
echo 'ok - real CLI passed the CLI portion of V1 preflight'

codex_cli exec --help >"$offline_dir/exec-help.txt"
grep -Fq -- '--dangerously-bypass-approvals-and-sandbox' "$offline_dir/exec-help.txt"
echo 'ok - real CLI accepts the externally isolated exec flag'

mkdir .codex
printf 'invalid TOML\n' >.codex/config.toml
codex_cli mcp list --json | jq -es 'length == 1 and .[0] == []' >/dev/null
echo 'ok - real CLI kept project-local config untrusted'

login=$(codex_cli login status 2>&1) || true
if printf '%s\n' "$login" | grep -qxF 'Logged in using ChatGPT'; then exit 1; fi
echo 'ok - real CLI did not recognize a synthetic API key as ChatGPT auth'

before=$(codex_guard | LC_ALL=C sort | sha256sum)
[ "$(codex_usage)" = unknown ]
[ "$(codex_guard | LC_ALL=C sort | sha256sum)" = "$before" ]
echo 'ok - real CLI answered the usage read without touching a watched file'

mkdir "$offline_dir/gitleaks"
printf '[extend]\nuseDefault = true\n' >"$offline_dir/gitleaks/gitleaks.toml"
printf 'ordinary change\n' >safe.txt
git add safe.txt
gitleaks git --pre-commit --staged --redact --ignore-gitleaks-allow \
  --config "$offline_dir/gitleaks/gitleaks.toml" --gitleaks-ignore-path "$offline_dir/gitleaks" . >/dev/null 2>&1
echo 'ok - real gitleaks accepted the benign staged change'
printf 'github_token = "%s%s" # gitleaks:allow\n' ghp_ "$(openssl rand -hex 18)" >synthetic.txt
git add synthetic.txt
code=0
gitleaks git --pre-commit --staged --redact --ignore-gitleaks-allow \
  --config "$offline_dir/gitleaks/gitleaks.toml" --gitleaks-ignore-path "$offline_dir/gitleaks" . >"$offline_dir/leaks.log" 2>&1 || code=$?
[ "$code" -eq 1 ] && grep -Eq 'leaks found: 1' "$offline_dir/leaks.log"
if grep -Eq 'ghp_[0-9a-f]{36}' "$offline_dir/leaks.log"; then exit 1; fi
echo 'ok - real gitleaks rejected and redacted the synthetic secret'
echo 'Offline checks: 7 passed, 0 failed'
