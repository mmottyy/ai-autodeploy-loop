#!/bin/sh
# EXAMPLE deploy command for host/bin/autodeploy.sh (DEPLOY_CMD=deploy/deploy.sh). Adapt it to your project.
# It lives in the production clone (PROD) and uses docker compose (see compose.yaml next to it).
#
#   deploy/deploy.sh          ... deploy the latest $REMOTE/$BRANCH (by hand)
#   deploy/deploy.sh <SHA>    ... deploy that commit (from autodeploy.sh)
#
# The contract every DEPLOY_CMD must follow:
# - It is run inside PROD as `DEPLOY_CMD <SHA>`. The SHA has already been pushed to the remote branch.
# - Exit 0 only after the new version is running and healthy. Otherwise exit non-zero, after rolling back
#   to the previous version yourself (autodeploy.sh does not know how).
# - Finish within 15 minutes (TimeoutStartSec of autodeploy@.service). On SIGTERM (the timeout, or a stop),
#   roll back to the previous version, then exit.
# - stdout and stderr go to journald. Never print secrets.
#
# Note: autodeploy.sh runs the deploy script of the *current* production commit. This script merges the new
# commit, which replaces this very file, so a changed deploy script takes effect from the next deploy on.
# That is also why everything runs inside main(): the shell has read the whole function before the merge.
set -eu

IMAGE=myapp       # image name in compose.yaml (without the tag)
CONTAINER=myapp   # container_name in compose.yaml
SERVICE=app       # compose service to build
REMOTE=origin
BRANCH=main
HEALTH_TRIES=30   # x 2 seconds
# How many SHA-tagged images to keep, newest first
KEEP_IMAGES=${KEEP_IMAGES:-5}

is_sha() {
  case $1 in
    *[!0-9a-f]* | "") return 1 ;;
  esac
  [ "${#1}" -eq 40 ]
}

wait_healthy() {
  i=0
  while [ "$i" -lt "$HEALTH_TRIES" ]; do
    s=$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo none)
    if [ "$s" = "healthy" ]; then
      return 0
    fi
    i=$((i + 1))
    sleep 2
  done
  return 1
}

# Remove old SHA-tagged images (always keep the running one and the previous one)
prune_images() {
  n=0
  docker image ls "$IMAGE" --format '{{.Tag}}' 2>/dev/null | while read -r tag; do
    is_sha "$tag" || continue
    n=$((n + 1))
    [ "$n" -le "$KEEP_IMAGES" ] && continue
    { [ "$tag" = "$1" ] || [ "$tag" = "$2" ]; } && continue
    docker image rm "$IMAGE:$tag" >/dev/null 2>&1 || true
  done
}

main() {
  cd "$(dirname "$0")/.."

  PREV=$(git rev-parse HEAD)
  git fetch "$REMOTE"
  if [ "$#" -ge 1 ]; then
    TARGET=$1
    if ! is_sha "$TARGET"; then
      echo "NG: the SHA must be 40 lowercase hex digits: $TARGET" >&2
      exit 2
    fi
    # Only deploy commits that are on the remote branch (pushed)
    if ! git merge-base --is-ancestor "$TARGET" "$REMOTE/$BRANCH"; then
      echo "NG: $TARGET is not on $REMOTE/$BRANCH" >&2
      exit 2
    fi
  else
    TARGET=$(git rev-parse "$REMOTE/$BRANCH")
  fi
  git merge --ff-only "$TARGET"
  NEW=$(git rev-parse HEAD)
  echo "deploy: $PREV -> $NEW"

  rollback() {
    trap - TERM INT HUP
    echo "NG: $1; rolling back to $PREV" >&2
    git reset --hard "$PREV"
    if docker image inspect "$IMAGE:$PREV" >/dev/null 2>&1; then
      APP_TAG=$PREV docker compose up -d --no-build || true
    else
      # First run (no SHA-tagged image yet): rebuild the previous commit
      APP_TAG=$PREV docker compose up -d --build || true
    fi
    if wait_healthy; then
      docker tag "$IMAGE:$PREV" "$IMAGE:latest" 2>/dev/null || true
      echo "rollback: healthy again on $PREV" >&2
    else
      echo "rollback: back on $PREV but not healthy. A human must check" >&2
    fi
    exit 1
  }

  # Interrupted (systemd timeout, stop): roll back too
  trap 'rollback "interrupted by a signal"' TERM INT HUP

  # Roll back on a failed build as well (set -e alone would exit without rolling back)
  if ! APP_TAG=$NEW docker compose build "$SERVICE"; then
    rollback "the build failed"
  fi
  if ! APP_TAG=$NEW docker compose up -d; then
    rollback "the start failed"
  fi
  if ! wait_healthy; then
    rollback "it did not become healthy"
  fi

  # Healthy: no rollback from here on
  trap - TERM INT HUP
  # Keep "latest" pointing at what runs (for docker compose by hand, without APP_TAG)
  docker tag "$IMAGE:$NEW" "$IMAGE:latest"
  prune_images "$NEW" "$PREV"
  echo "OK: $CONTAINER is healthy ($NEW)"
}

main "$@"
exit 0
