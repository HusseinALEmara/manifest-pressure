#!/usr/bin/env bash
# Runs Manifest Pressure from its container on macOS and Linux.
#   bash manifest-pressure.sh                         the menu
#   bash manifest-pressure.sh film.mp4 --v9           compress a file
#   bash manifest-pressure.sh mfpcut film.mp4         any other command of the tool
#   bash manifest-pressure.sh update                  build it again with the newest yt-dlp
set -euo pipefail
image="manifest-pressure:8.6.0"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v docker >/dev/null 2>&1; then
    echo "[ERROR] Docker is not installed: https://docs.docker.com/get-docker/" >&2; exit 1
fi
if ! memory="$(docker info --format '{{.MemTotal}}' 2>/dev/null)"; then
    echo "[ERROR] Docker is installed but not running (or this user may not use it)." >&2; exit 1
fi

if [ "${1:-}" = "update" ]; then
    exec docker build --pull --no-cache -t "$image" "$here"
fi
if ! docker image inspect "$image" >/dev/null 2>&1; then
    case "$(uname -m)" in arm64|aarch64) arch=arm64 ;; *) arch=amd64 ;; esac
    archive="$here/manifest-pressure-image-$arch.tar.gz"
    if [ -f "$archive" ]; then
        echo "Loading the ready-made image (first run only)..."; docker load -i "$archive"
    else
        echo "Building the image (first run only, needs the internet)..."; docker build -t "$image" "$here"
    fi
fi

if [ "${memory:-0}" -lt 3500000000 ]; then
    echo "[WARNING] Docker has less than 4 GB of memory: 1080p films are slow and may stop with 'Out of memory'. Finished parts are kept; run the same command again, or give Docker more memory."
fi

base="${MANIFEST_PRESSURE_DIR:-}"
if [ -z "$base" ]; then
    if [ -d "$HOME/Desktop" ]; then base="$HOME/Desktop"; else base="$HOME"; fi
fi
mkdir -p "$base/ManifestPressure_Inputs" "$base/ManifestPressure_Results"

tool=mfpc
case "${1:-}" in mfpc|mfpp|mfpv|mfpcut|manifestplayer|startmf) tool="$1"; shift ;; esac
# These two write next to the file they are given; the others must never be able to change it.
mode=":ro"
case "$tool" in mfpcut|manifestplayer) mode="" ;; esac

opts=(--rm --init --cap-drop ALL --security-opt no-new-privileges --user "$(id -u):$(id -g)"
    -v manifest-pressure-state:/data/.manifest_pressure
    -v "$base/ManifestPressure_Inputs:/data/Desktop/ManifestPressure_Inputs"
    -v "$base/ManifestPressure_Results:/data/Desktop/ManifestPressure_Results")
if [ -t 0 ] && [ -t 1 ]; then opts+=(-it); fi
# The graphics processor, where Docker can reach it: Intel and AMD on Linux, NVIDIA where its toolkit is installed.
for node in /dev/dri/renderD*; do
    if [ -e "$node" ]; then opts+=(--device "$node" --group-add "$(stat -c %g "$node")"); fi
done
if command -v nvidia-smi >/dev/null 2>&1 && docker run --rm --gpus all "$image" true >/dev/null 2>&1; then opts+=(--gpus all); fi

args=(); n=0
for a in "$@"; do
    if [ -e "$a" ]; then
        # The container sees only the folders it is handed, so a path becomes a mounted one.
        if [ -d "$a" ]; then dir="$(cd "$a" && pwd)"; name="$(basename "$dir")"; target="/input/$n/$name"; args+=("$target")
        else dir="$(cd "$(dirname "$a")" && pwd)"; target="/input/$n"; args+=("$target/$(basename "$a")"); fi
        opts+=(-v "$dir:$target$mode"); n=$((n + 1))
    else
        args+=("$a")
    fi
done

status=0
docker run "${opts[@]}" "$image" "$tool" ${args[@]+"${args[@]}"} || status=$?
echo "Results folder on this device: $base/ManifestPressure_Results"
exit "$status"
