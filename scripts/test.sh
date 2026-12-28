#!/bin/sh
# Runs every test (no docker, no network, no real agent: throwaway git repositories and stubs).
# Needs: sh, git (2.39+), jq, flock (util-linux), awk, node (18+).
# Run from anywhere: scripts/test.sh   (or: make test)
set -eu

cd "$(dirname "$0")/.."
failed=""

run() { # run <name> <command...>
  name=$1
  shift
  echo "== $name"
  if "$@"; then
    echo
  else
    failed="$failed $name"
    echo
  fi
}

run launcher python3 -I tests/test-launch.py
run backlog-import python3 -I tests/test-import.py
run auto python3 -I tests/test-auto.py
run autodeploy sh tests/test-autodeploy.sh
run autoloop sh tests/test-autoloop.sh
run codex-stub sh tests/test-codex.sh
run claude-wrapper sh tests/test-claude.sh
run deploy-example sh tests/test-deploy-example.sh
run dockerignore sh tests/test-dockerignore.sh
run check-private sh tests/test-check-private.sh
run qa-screenshot node --test tests/qa-screenshot.test.js

if [ -n "$failed" ]; then
  echo "FAILED:$failed"
  exit 1
fi
echo "all tests passed"
