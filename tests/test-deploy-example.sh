#!/bin/sh
# shellcheck disable=SC2016 # stubs and checks pass literal shell code (with $) to child shells on purpose
# Tests for examples/docker/deploy.sh. docker and sleep are stubs; throwaway git repositories only.
# Run: sh tests/test-deploy-example.sh
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
TOP=$(mktemp -d "${TMPDIR:-/tmp}/deploy-test.XXXXXX")
PASS=0
FAIL=0

export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_CONFIG_NOSYSTEM=1

check() {
  d=$1
  shift
  if "$@"; then
    PASS=$((PASS + 1))
    echo "ok   - $d"
  else
    FAIL=$((FAIL + 1))
    echo "FAIL - $d"
  fi
}

# $T/origin.git ... the remote / $T/prod ... production clone (deploy.sh copied in)
# $T/bin ... stubs for docker and sleep. docker calls are logged to $T/docker.log
#   $T/health ... what inspect returns (healthy / unhealthy) / $T/images ... existing image tags (one per line)
setup() {
  T=$(mktemp -d "$TOP/case.XXXXXX")
  : "${T:?}" # never run a case with an empty T (paths would point at /)
  export HOME="$T/home"
  mkdir -p "$HOME" "$T/bin"
  git config --global init.defaultBranch main
  git init -q --bare "$T/origin.git"
  git clone -q "$T/origin.git" "$T/src" 2>/dev/null
  mkdir -p "$T/src/deploy"
  cp "$HERE/../examples/docker/deploy.sh" "$T/src/deploy/deploy.sh"
  echo v1 >"$T/src/app.txt"
  git -C "$T/src" add -A
  git -C "$T/src" commit -q -m v1
  git -C "$T/src" push -q origin main
  git clone -q "$T/origin.git" "$T/prod"
  PREV=$(git -C "$T/prod" rev-parse HEAD)
  echo v2 >"$T/src/app.txt"
  git -C "$T/src" commit -q -am v2
  git -C "$T/src" push -q origin main
  NEW=$(git -C "$T/src" rev-parse HEAD)
  echo healthy >"$T/health"
  : >"$T/images"
  : >"$T/docker.log"

  cat >"$T/bin/sleep" <<'EOF'
#!/bin/sh
exit 0
EOF
  cat >"$T/bin/docker" <<EOF
#!/bin/sh
T='$T'
echo "APP_TAG=\${APP_TAG:-} \$*" >>"\$T/docker.log"
case "\$1" in
  inspect) cat "\$T/health" ;;
  image)
    case "\$2" in
      inspect) grep -qx "\${3#*:}" "\$T/images"; exit \$? ;;
      ls) tac "\$T/images" ;;  # newest first, like the real one
      rm) exit 0 ;;
    esac ;;
  compose)
    if [ "\$2" = build ] && [ -n "\${BUILD_FAIL:-}" ]; then exit 1; fi
    if [ "\$2" = build ] || { [ "\$2" = up ] && [ "\${4:-}" = --build ]; }; then echo "\$APP_TAG" >>"\$T/images"; fi
        # Starting the SIGNAL_ON_UP image sends SIGTERM to deploy.sh (the parent), like a systemd timeout
    if [ "\$2" = up ] && [ "\$APP_TAG" = "\${SIGNAL_ON_UP:-none}" ]; then kill -TERM "\$PPID"; fi
        # Only the FAIL_TAG image becomes unhealthy
    if [ "\$2" = up ] && [ "\$APP_TAG" != "\${FAIL_TAG:-none}" ]; then echo healthy >"\$T/health"; fi
    if [ "\$2" = up ] && [ "\$APP_TAG" = "\${FAIL_TAG:-none}" ]; then echo unhealthy >"\$T/health"; fi
    ;;
  tag) exit 0 ;;
esac
exit 0
EOF
  chmod +x "$T/bin/sleep" "$T/bin/docker"
  unset BUILD_FAIL FAIL_TAG SIGNAL_ON_UP || true
}

run() {
  code=0
  PATH="$T/bin:$PATH" sh "$T/prod/deploy/deploy.sh" "$@" >"$T/out.log" 2>&1 || code=$?
}

logged() { grep -q -- "$1" "$T/docker.log"; }
prod_head() { git -C "$T/prod" rev-parse HEAD; }

# ---- cases ----

setup
run "$NEW"
check "success: exit 0" test "$code" -eq 0
check "success: the production clone is at the SHA" test "$(prod_head)" = "$NEW"
check "success: builds with APP_TAG=SHA" logged "APP_TAG=$NEW compose build app"
check "success: starts with APP_TAG=SHA" logged "APP_TAG=$NEW compose up -d"
check "success: latest points at the new SHA" logged "tag myapp:$NEW myapp:latest"

setup
run
check "no argument: deploys origin/main" test "$(prod_head)" = "$NEW"

setup
run "not-a-sha"
check "invalid SHA: exit 2" test "$code" -eq 2
check "invalid SHA: docker is not called" test ! -s "$T/docker.log"

setup
run "$(printf '%040d' 0 | tr 0 a)"
check "a SHA not on origin/main: exit 2" test "$code" -eq 2
check "a SHA not on origin/main: production does not move" test "$(prod_head)" = "$PREV"

setup
echo "$PREV" >>"$T/images"
export FAIL_TAG="$NEW"
run "$NEW"
check "not healthy: exit 1" test "$code" -eq 1
check "not healthy: the production clone goes back to the previous SHA" test "$(prod_head)" = "$PREV"
check "not healthy: starts the previous image without building" logged "APP_TAG=$PREV compose up -d --no-build"
check "not healthy: says it is healthy again after the rollback" grep -q "healthy again" "$T/out.log"

setup
export FAIL_TAG="$NEW"
run "$NEW"
check "no previous image (first run): rebuilds the previous SHA" logged "APP_TAG=$PREV compose up -d --build"
check "no previous image (first run): the production clone goes back" test "$(prod_head)" = "$PREV"

setup
echo "$PREV" >>"$T/images"
export BUILD_FAIL=1
run "$NEW"
check "build fails: exit 1" test "$code" -eq 1
check "build fails: starts the previous SHA again" logged "APP_TAG=$PREV compose up -d --no-build"

setup
echo "$PREV" >>"$T/images"
export SIGNAL_ON_UP="$NEW"
run "$NEW"
check "SIGTERM in the middle: exit 1" test "$code" -eq 1
check "SIGTERM in the middle: the production clone goes back" test "$(prod_head)" = "$PREV"
check "SIGTERM in the middle: starts the previous image again" logged "APP_TAG=$PREV compose up -d --no-build"

setup
for i in 1 2 3 4 5 6 7 8; do printf '%040d\n' "$i" >>"$T/images"; done
run "$NEW"
check "old images: removes those beyond the newest 5" logged "image rm myapp:$(printf '%040d' 1)"
check "old images: keeps the newest 5" sh -c "! grep -q 'image rm myapp:$(printf '%040d' 5)' '$T/docker.log'"

if [ "$FAIL" -eq 0 ]; then chmod -R u+w "$TOP" && rm -r "$TOP"; else echo "kept: $TOP"; fi
echo
echo "pass $PASS / fail $FAIL"
[ "$FAIL" -eq 0 ]
