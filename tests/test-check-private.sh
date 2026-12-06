#!/bin/sh
# Tests for scripts/check-private.sh, with made-up values in throwaway repositories.
# Run: sh tests/test-check-private.sh
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
CHECK=$HERE/../scripts/check-private.sh
TOP=$(mktemp -d "${TMPDIR:-/tmp}/check-private-test.XXXXXX")
PASS=0
FAIL=0

export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1
export HOME="$TOP/home"
mkdir -p "$HOME"
git config --global init.defaultBranch main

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

# A clean repository named "demo-repo", owned by "Some-Owner", with the owner only in the allowed places
setup() {
  T=$(mktemp -d "$TOP/case.XXXXXX")
  : "${T:?}" # never run a case with an empty T (paths would point at /)
  R=$T/demo-repo
  git init -q "$R"
  git -C "$R" config user.name Some-Owner
  printf 'MIT License\n\nCopyright (c) 2026 Some-Owner\n' >"$R/LICENSE"
  printf '# demo\nhttps://github.com/Some-Owner/demo-repo\n' >"$R/README.md"
  printf 'Report via https://github.com/some-owner/demo-repo/security/advisories\n' >"$R/SECURITY.md"
  echo 'host=example.com' >"$R/app.conf"
  git -C "$R" add -A
  git -C "$R" commit -q -m init
  printf '# private values\nSecret-Host\n/home/someone\n' >"$T/deny.local"
}

commit() { # commit <file> <content> [message]
  printf '%s\n' "$2" >"$R/$1"
  git -C "$R" add -A
  git -C "$R" commit -q -m "${3:-change}"
}

run() {
  code=0
  (cd "$R" && sh "$CHECK" "$T/deny.local") >"$T/out.log" 2>&1 || code=$?
}
found() { [ "$code" -eq 1 ] && grep -q -- "$1" "$T/out.log"; }

setup
run
check "clean repository: exit 0" test "$code" -eq 0

setup
commit app.conf 'host=secret-host.example'
run
check "a denylist value in the working tree is found (case-insensitive)" found "tree app.conf: \[secret-host\]"

setup
commit app.conf 'path=/home/someone/app'
commit app.conf 'path=/srv/app'
run
check "a value that only remains in the history is found" found "history app.conf: \[/home/someone\]"

setup
commit app.conf 'x=1' 'deploy to SECRET-HOST'
run
check "a value in a commit message is found" found "message -: \[secret-host\]"

setup
printf 'x\n' >"$R/app.conf"
git -C "$R" add -A
GIT_AUTHOR_NAME=secret-host-bot git -C "$R" commit -q -m change
run
check "a value in an author name is found" found "author -: \[secret-host\]"

setup
printf 'x\n' >"$R/app.conf"
git -C "$R" add -A
GIT_AUTHOR_NAME=Some-Owner GIT_COMMITTER_NAME=Some-Owner git -C "$R" commit -q -m change
run
check "the owner name as author or committer is not a finding" test "$code" -eq 0

setup
printf '# a value that is part of the owner name\nme-own\n' >"$T/deny.local"
printf 'x\n' >"$R/app.conf"
git -C "$R" add -A
GIT_AUTHOR_NAME=Some-Owner GIT_COMMITTER_NAME=Some-Owner git -C "$R" commit -q -m change
run
check "a denylist value inside the owner name does not hit the allowed owner name" test "$code" -eq 0
echo 'me-own is here' >"$R/notes.txt"
run
check "the same value elsewhere is still found" found "tree notes.txt: \[me-own\]"

setup
mkdir -p "$R/secret-host"
commit secret-host/a.txt 'x'
run
check "a value in a file name is found" found "secret-host/a.txt: \[secret-host\]"

setup
echo 'untracked: secret-host' >"$R/notes.txt"
run
check "an untracked file is scanned" found "tree notes.txt"

setup
echo 'notes.local' >>"$R/.git/info/exclude"
echo 'secret-host' >"$R/notes.local"
run
check "an excluded (ignored) file is not scanned" test "$code" -eq 0

setup
commit docs.md 'maintained by some-owner'
run
check "the owner name outside the allowed places is found" found "docs.md: \[owner name outside the allowed places\]"

setup
commit README.md 'contact https://github.com/some-owner/other-repo'
run
check "the owner name in another URL in README is found" found "README.md: \[owner name"

setup
commit LICENSE 'Copyright (c) 2026 Some-Owner and some-owner friends'
run
check "LICENSE: only the exact copyright line is allowed" found "LICENSE: \[owner name"

setup
code=0
(cd "$R" && sh "$CHECK" "$T/missing") >"$T/out.log" 2>&1 || code=$?
check "a missing denylist file: exit 2" test "$code" -eq 2

setup
printf '# nothing\n\n' >"$T/deny.local"
run
check "an empty denylist: exit 2" test "$code" -eq 2

chmod -R u+w "$TOP" && rm -r "$TOP"
echo
echo "pass $PASS / fail $FAIL"
[ "$FAIL" -eq 0 ]
