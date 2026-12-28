#!/bin/sh
# Run only from the trusted host checkout. See "Start automatically" in the README.
set -eu
exec python3 -I "$(dirname "$0")/host/bin/auto.py" "$@"
