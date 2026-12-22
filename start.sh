#!/usr/bin/env bash
# Starts Manifest Pressure. The first time it sets everything up by itself; that needs the internet once.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mfpc="$HOME/.manifest_pressure/venv/bin/mfpc"
if [ ! -x "$mfpc" ]; then
    echo
    echo "  FIRST USE: Manifest Pressure is being set up. This happens once and takes a few minutes."
    echo "  Everything goes into $HOME/.manifest_pressure"
    echo
    if ! command -v python3 >/dev/null; then
        echo "  [ERROR] Python 3 is missing. Install it (macOS: xcode-select --install; Debian, Ubuntu: sudo apt install python3 python3-venv)" >&2
        echo "          and start this file again, or use the container: bash manifest-pressure.sh" >&2
        exit 1
    fi
    python3 "$here/install.py"
fi
exec "$mfpc" "$@"
