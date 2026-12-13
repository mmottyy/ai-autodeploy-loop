#!/bin/sh
# Runs in the dev container, via AUTOLOOP_CYCLE_CMD. Only the wrapper writes cycle.json.
set -eu
umask 077

fail() {
  printf '%s\n' "codex cycle: $1" >&2
  exit 1
}

git_quiet() {
  git -c core.hooksPath=/dev/null -c commit.gpgsign=false "$@" >/dev/null 2>&1
}

scan_staged() {
  gitleaks git --pre-commit --staged --redact --ignore-gitleaks-allow \
    --config "$scratch/gitleaks.toml" --gitleaks-ignore-path "$scratch" . >/dev/null 2>&1
}

report() {
  jq -n --arg status "$1" --arg sha "${2:-}" --arg item "$item" --arg summary "${3:-}" '
    {status: $status, item: $item, summary: $summary}
    + (if $status == "ready" then {sha: $sha} else {} end)
  ' >"$scratch/cycle.json"
  [ -d .deploy ] && [ ! -L .deploy ] || fail "invalid report directory"
  mv -fT -- "$scratch/cycle.json" .deploy/cycle.json
  exit 0
}

branch=$(git branch --show-current)
[ -n "$branch" ] && [ -z "$(git status --porcelain)" ] || fail "expected a clean branch"
[ -d .git ] && [ ! -L .git ] || fail "expected a standalone clone"
if [ -n "$(git ls-files -- .deploy)" ] || ! git check-ignore -q .deploy/cycle.json; then
  fail "the deploy directory must be ignored and untracked"
fi
[ -n "${CODEX_HOME:-}" ] && [ -n "${AUTOLOOP_VERIFY_CMD:-}" ] || fail "start through the Codex loop config"
base=$(git rev-parse HEAD)
scratch=$(mktemp -d "$CODEX_HOME/.autoloop.XXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 130' HUP INT TERM
printf '[extend]\nuseDefault = true\n' >"$scratch/gitleaks.toml"

item=
[ -f BACKLOG.md ] || report needs-human "" "BACKLOG.md is missing"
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

if ! codex login status >/dev/null 2>&1; then
  report needs-human "" "ChatGPT login required"
fi
feature="feat/autocycle-$(date -u +%Y%m%d-%H%M%S)-$$"
git_quiet switch --no-track -c "$feature" || report error "" "Could not create the feature branch"

{
  cat .autoloop/autocycle.md
  printf '\nSelected BACKLOG.md entry (line %s)\n%s\n' "$selection" "$item"
} >"$scratch/prompt"
if ! codex exec --strict-config --ephemeral --color never \
  --output-last-message "$scratch/response.json" - <"$scratch/prompt" >/dev/null 2>&1; then
  report error "" "Codex exec failed (check login, usage limits, connectivity and sandbox)"
fi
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
sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null >/dev/null 2>&1 ||
  report test-failed "" "Verification failed on the feature branch"

[ -z "$(find . -name .git -prune -o -path '*/.codex/auth.json' -print -quit)" ] ||
  report error "" "Codex credentials must stay outside Git"
git_quiet add -A -- . || report error "" "Could not stage the implementation"
git diff --cached --quiet && report needs-human "" "The implementation made no changes"
scan_staged || report error "" "Staged secret scan failed"
git_quiet commit -m "feat: implement one backlog item" || report error "" "Implementation commit failed"

cmp -s BACKLOG.md "$scratch/backlog" || report error "" "Backlog changed unexpectedly"
sed "${selection}s/\[ \]/[x]/" "$scratch/backlog" >BACKLOG.md
if ! git_quiet add -- BACKLOG.md || ! scan_staged ||
  ! git_quiet commit -m "docs: mark backlog item complete"; then
  report error "" "Backlog commit or secret scan failed"
fi

if ! git_quiet switch "$branch" || ! git_quiet merge --ff-only "$feature"; then
  report error "" "Could not fast-forward the target branch"
fi
sha=$(git rev-parse HEAD)
sh -c "$AUTOLOOP_VERIFY_CMD" </dev/null >/dev/null 2>&1 ||
  report test-failed "" "Verification failed after fast-forward"
git_quiet branch -d "$feature" || report error "" "Could not remove the merged feature branch"
report ready "$sha" "Implemented and verified one backlog item"
