#!/bin/sh
set -eu
# Optional real CLI check. Uses only a disposable workspace and synthetic credentials.
root=$(cd "$(dirname "$0")/.." && pwd)
for tool in codex gitleaks python3 jq openssl; do
  command -v "$tool" >/dev/null || { printf 'missing %s\n' "$tool" >&2; exit 2; }
done
offline_dir=$(mktemp -d /tmp/autoloop-p0-real-cli.XXXXXX)
trap 'rm -rf -- "$offline_dir"' EXIT
mkdir -m 700 "$offline_dir/state" "$offline_dir/tmp" "$offline_dir/app"
config="$root/examples/codex/config.toml.example"
if [ -n "${CODEX_TEST_RUNTIME_DIR:-}" ]; then
  vendor=$(realpath -e -- "$CODEX_TEST_RUNTIME_DIR")
  [ -d "$vendor" ]
  # Test-only access for npm installs whose executable lives outside /usr/local.
  quoted=$(jq -rRn --arg path "$vendor" '$path | @json')
  awk -v path="$quoted" '{ print } $0 == "\"/usr/local\" = \"read\"" {print path " = \"read\""}' \
    "$config" >"$offline_dir/state/config.toml"
else
  cp "$config" "$offline_dir/state/config.toml"
fi
git init -q "$offline_dir/app"
mkdir "$offline_dir/app/.deploy" "$offline_dir/app/.autoloop"
cp "$root/container/codex-cycle.sh" "$root/container/codex-supervise.py" "$root/container/autoloop.sh" "$offline_dir/app/.autoloop/"
touch "$offline_dir/app/BACKLOG.md" "$offline_dir/app/AGENTS.md" "$offline_dir/app/.autoloop/verify.sh"
printf '{"auth_mode":"apikey","OPENAI_API_KEY":"offline-synthetic-fixture"}\n' >"$offline_dir/state/auth.json"
cd "$offline_dir/app"
export CODEX_HOME="$offline_dir/state" TMPDIR="$offline_dir/tmp"
codex --version
sh .autoloop/codex-cycle.sh --preflight
test -z "$(find . -name '.autoloop-probe.*' -print -quit)"
echo 'ok - real CLI enforced isolation and removed all canaries'

touch .autoloop/acceptance.sh
AUTOLOOP_CODEX_ACCEPTANCE=yes sh .autoloop/codex-cycle.sh --preflight
test -z "$(find . -name '.autoloop-probe.*' -print -quit)"
echo 'ok - real CLI enforced the read-only acceptance profile'

cp "$CODEX_HOME/config.toml" "$offline_dir/positive.toml"
sed 's/^"\." = "write"$/"." = "read"/' "$offline_dir/positive.toml" >"$CODEX_HOME/config.toml"
if sh .autoloop/codex-cycle.sh --preflight; then exit 1; fi
test -z "$(find . -name '.autoloop-probe.*' -print -quit)"
echo 'ok - real CLI rejected a read-only effective policy and removed all canaries'

cp "$offline_dir/positive.toml" "$CODEX_HOME/config.toml"
mkdir .codex
printf '[permissions.autoloop.filesystem.":workspace_roots"]\n"." = "read"\n' >.codex/config.toml
sh .autoloop/codex-cycle.sh --preflight
echo 'ok - real CLI kept project-local config untrusted'

CODEX_SOURCE_ONLY=yes
# shellcheck source=container/codex-cycle.sh
. ./.autoloop/codex-cycle.sh
unset CODEX_SOURCE_ONLY
login=$(codex_cli login status 2>&1) || true
if printf '%s\n' "$login" | grep -qxF 'Logged in using ChatGPT'; then exit 1; fi
echo 'ok - real CLI did not recognize a synthetic API key as ChatGPT auth'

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
