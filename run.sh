#!/bin/sh
# Run only from the trusted host checkout.
set -eu
exec python3 -I "$(dirname "$0")/host/bin/launch.py" "$@"
