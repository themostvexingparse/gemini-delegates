#!/bin/sh
# agyfleet launcher for macOS and Linux: runs agyfleet.py with the first Python >= 3.10 it finds.
#   ./agyfleet.sh <spawn|status|wait|log|send|board|diff|validate|commit|sync|land|kill|cleanup|path|console> [-h]
# Set AGYFLEET_PYTHON to force a specific interpreter.
set -eu
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

for py in ${AGYFLEET_PYTHON:-} python3 python python3.13 python3.12 python3.11 python3.10; do
    if command -v "$py" >/dev/null 2>&1 &&
       "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        exec "$py" "$HERE/agyfleet.py" "$@"
    fi
done
echo "agyfleet: no Python >= 3.10 found on PATH (tried python3, python). Install one or set AGYFLEET_PYTHON." >&2
exit 127
