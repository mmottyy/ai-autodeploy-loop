#!/bin/sh
# Tests for examples/docker/test-dockerignore.sh, using throwaway build contexts.
# Run: sh tests/test-dockerignore.sh
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
EX=$HERE/../examples/docker
CHECK=$EX/test-dockerignore.sh
TOP=$(mktemp -d "${TMPDIR:-/tmp}/dockerignore-test.XXXXXX")
PASS=0
FAIL=0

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

# A build context like a small project: the example Dockerfile and .dockerignore, sources, and files that must stay out
setup() {
  T=$(mktemp -d "$TOP/case.XXXXXX")
  : "${T:?}" # never run a case with an empty T (paths would point at /)
  C=$T/ctx
  mkdir -p "$C/web/css" "$C/deploy" "$C/.claude" "$C/.git"
  cp "$EX/Dockerfile" "$EX/.dockerignore" "$C/"
  echo 'module example.com/myapp' >"$C/go.mod"
  echo 'package main' >"$C/main.go"
  echo 'package main' >"$C/main_test.go"
  echo '<!doctype html>' >"$C/web/index.html"
  echo 'body{}' >"$C/web/css/a.css"
  echo 'TOKEN=x' >"$C/.env"
  echo '#!/bin/sh' >"$C/deploy/deploy.sh"
  echo '{}' >"$C/.claude/settings.json"
  echo '# readme' >"$C/README.md"
  echo 'x' >"$C/.git/config"
}

run() {
  code=0
  sh "$CHECK" "$C" >"$T/out.log" 2>&1 || code=$?
}
ng_with() { [ "$code" -ne 0 ] && grep -q -- "$1" "$T/out.log"; }

setup
run
check "the example Dockerfile and .dockerignore agree" test "$code" -eq 0

setup
sed -i '/^!web$/d' "$C/.dockerignore"
run
check "a COPY source excluded by .dockerignore is NG" ng_with "COPY web uses web/index.html"

setup
echo '!README.md' >>"$C/.dockerignore"
run
check "a file that passes .dockerignore but no COPY uses is NG" ng_with "README.md passes .dockerignore but no COPY uses it"

setup
printf '.env\n.git\n' >"$C/.dockerignore"
run
check "a denylist-style .dockerignore (no leading *) is NG" ng_with "would pass .dockerignore"

setup
sed -i 's|^RUN --network=none go test|RUN go test|' "$C/Dockerfile"
run
check "a RUN without --network=none is NG" ng_with "RUN must use --network=none"

setup
rm -r "$C/web"
run
check "a COPY source that matches no file is NG" ng_with "no file matches COPY web"

setup
echo '!web/**' >>"$C/.dockerignore"
run
check "** in .dockerignore is refused" ng_with "is not supported"

setup
printf 'COPY ["go.mod", "./"]\n' >>"$C/Dockerfile"
run
check "JSON-form COPY is refused" ng_with "JSON-form COPY"

setup
printf 'COPY --chown=1000 \\\n  web ./web2\n' >>"$C/Dockerfile"
run
check "continuation lines and flags in COPY are read" test "$code" -eq 0

setup
printf '!deploy\n' >>"$C/.dockerignore"
printf 'COPY deploy ./deploy\n' >>"$C/Dockerfile"
run
check "a new COPY with a matching ! line is OK" test "$code" -eq 0

chmod -R u+w "$TOP" && rm -r "$TOP"
echo
echo "pass $PASS / fail $FAIL"
[ "$FAIL" -eq 0 ]
