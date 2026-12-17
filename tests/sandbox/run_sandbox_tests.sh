#!/usr/bin/env bash
# Set up the sandbox, run the end-to-end suite, and (optionally) tear it down.
#
#   sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/run_sandbox_tests.sh [--binary] [--keep] [--install]
#
#   --install  install zfs-fuse, sanoid, openssh-server, pv, mbuffer and lzop first (apt)
#   --binary   test dist/Syncerate instead of the Python source
#   --keep     leave the sandbox running afterwards (default: tear it down)
#
# PYTHON selects the interpreter (needs pexpect, and paho-mqtt for MQTT tests).

set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$HERE/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
KEEP=0
INSTALL=0
unset SYNCERATE_SANDBOX_BIN

for arg in "$@"; do
    case "$arg" in
        --binary) export SYNCERATE_SANDBOX_BIN="$PROJECT_ROOT/dist/Syncerate" ;;
        --keep) KEEP=1 ;;
        --install) INSTALL=1 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

[ "$INSTALL" -eq 1 ] && "$HERE/sandbox_env.sh" install
"$HERE/sandbox_env.sh" setup

status=0
cd "$PROJECT_ROOT"
SYNCERATE_SANDBOX=1 "$PYTHON" -m unittest -v tests.sandbox.test_sandbox_e2e || status=$?

if [ "$KEEP" -eq 0 ]; then
    "$HERE/sandbox_env.sh" teardown
fi
exit "$status"
