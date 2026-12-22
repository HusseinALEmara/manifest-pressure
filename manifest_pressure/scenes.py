#!/usr/bin/env python3
"""Scene index: where every scene starts, so a tool can cut there without re-encoding (GPL-3.0).

The encoder is told to place a reference frame (keyframe) on the first frame of every scene.
Those frames are numbered 1, 2, 3... and their times are stored in the file's own metadata as
`MPSCENES:1:<times>`: the differences between scene starts, in milliseconds, in base 36. One
scene costs about 3-4 bytes, so a 15-minute video carries its whole index in well under 1 KB.

`mfpcut` reads the index, lists the scenes, and extracts any of them by stream copy.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from bisect import bisect_left
from collections.abc import Callable
from pathlib import Path

from manifest_pressure import bootstrap, focus
from manifest_pressure.gpu import STALL_SEC

INDEX_PREFIX = "MPSCENES:1:"
SCENE_THRESHOLD = 10.0  # ffmpeg `scdet` score (0-100); 10 is the filter's own default
MIN_SCENE_SEC = 0.5  # cuts closer than this are flashes, not scenes
TARGET_CHUNK_SEC = 30.0
MAX_CHUNK_SEC = 45.0
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


# --- The compact tag ---

def _to_base36(n: int) -> str:
    if n == 0:
        return "0"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = _DIGITS[r] + out
    return out


def encode_scene_index(starts: list[float]) -> str:
    """Scene start times in seconds -> the metadata tag."""
    ms = sorted({max(0, round(s * 1000)) for s in starts})
    return INDEX_PREFIX + ".".join(_to_base36(b - a) for a, b in zip([0, *ms], ms))


def decode_scene_index(tag: str) -> list[float]:
    """The metadata tag -> scene start times. Raises ValueError on a damaged tag."""
    if not tag.startswith(INDEX_PREFIX):
        raise ValueError("not a scene index")
    starts, total = [], 0
    for part in tag[len(INDEX_PREFIX):].split("."):
        step = int(part, 36)
        if step < 0:
            raise ValueError("a scene cannot start before the previous one")
        total += step
        starts.append(total / 1000.0)
    return starts


# --- Reading the source ---

def frame_times(src: Path) -> list[float]:
    """Display time of every video frame, read from the packets (nothing is decoded).

    Times count from the file's own start, as ffmpeg's -ss option does.
    """
    res = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags:format=start_time",
         "-of", "json", str(src)],
        capture_output=True, text=True, check=True,
    ).stdout)
    zero = float(res.get("format", {}).get("start_time") or 0.0)
    # A clip that was cut without re-encoding carries hidden frames before its first picture: the
    # decoder needs them, the viewer never sees them ("D" = discard).
    shown = (float(p["pts_time"]) - zero for p in res.get("packets", []) if "pts_time" in p and "D" not in p.get("flags", ""))
    return sorted({round(t, 6) for t in shown if t > -0.001})


def parse_scene_times(text: str) -> list[float]:
    """Times printed by `metadata=print:key=lavfi.scd.time`."""
    times = []
    for line in text.splitlines():
        if line.startswith("lavfi.scd.time="):
            try:
                times.append(float(line.split("=", 1)[1]))
            except ValueError:
                continue
    return times


def detect_scene_cuts(src: Path, reader: tuple[list[str], str] | None = None, on_progress: Callable[[float], None] | None = None,
                      small: Path | None = None) -> list[float]:
    """Times at which the picture changes to another scene, measured on a small copy of the frames.

    `reader`: options and first filter that let the graphics processor read the film (gpu.py); if that fails,
    the processor reads it. `on_progress` is told how many seconds of the film were read. `small`: where the small film goes
    on which focus.py finds what the eye rests on; made here, because reading the film twice would cost much more."""
    before, first = reader or ([], "")
    first = f"{first}," if first else ""
    also = ["-map", "0:v:0", "-an", "-sn", "-vf", first + focus.small_filter(), "-c:v", "mpeg4", "-q:v", "3", "-g", str(focus.MAP_RATE), str(small)] if small else []
    proc = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-nostats", "-progress", "pipe:2", *before, "-i", str(src), "-map", "0:v:0", "-an", "-sn",
         "-vf", f"{first}scale=320:-2:flags=fast_bilinear,scdet=t={SCENE_THRESHOLD}:s=0,metadata=print:key=lavfi.scd.time:file=-",
         "-f", "null", "-", *also],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    printed: list[str] = []
    collect = threading.Thread(target=lambda: printed.append(proc.stdout.read()), daemon=True)
    collect.start()
    try:
        at, moved = 0.0, time.monotonic()
        for line in proc.stderr:
            key, _, value = line.strip().partition("=")
            if key != "out_time_us" or not value.isdigit():
                continue
            if int(value) / 1e6 > at:
                at, moved = int(value) / 1e6, time.monotonic()
                if on_progress:
                    on_progress(at)
            elif before and time.monotonic() - moved > STALL_SEC:
                break  # the driver hangs
        else:
            proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        collect.join(timeout=5.0)
    if proc.returncode != 0:
        if reader:
            return detect_scene_cuts(src, None, on_progress, small)
        raise subprocess.CalledProcessError(proc.returncode, "ffmpeg")
    return parse_scene_times("".join(printed))


def snap_to_frames(cuts: list[float], times: list[float]) -> list[float]:
    """Move every cut onto the exact time of its nearest frame and drop the ones that are too close."""
    if not times:
        return []
    kept = [times[0]]
    for cut in sorted(cuts):
        i = bisect_left(times, cut)
        near = min(times[max(0, i - 1):i + 1], key=lambda t: abs(t - cut))
        if near - kept[-1] >= MIN_SCENE_SEC:
            kept.append(near)
    return kept


# --- Splitting the work ---

def plan_chunks(starts: list[float], times: list[float], end: float) -> list[dict]:
    """Split the video into chunks of about 30 s that begin on a scene whenever one is near.

    Every chunk begins with a keyframe in any case, so beginning it on a scene makes that keyframe
    useful. `keys` holds the other scene starts inside the chunk, relative to the chunk's start.
    """
    if not times:
        return []
    chunks, pos, last = [], times[0], times[-1]
    while True:
        if end - pos <= MAX_CHUNK_SEC:
            nxt = None
        else:
            near = [s for s in starts if pos + TARGET_CHUNK_SEC / 2 <= s <= pos + MAX_CHUNK_SEC]
            goal = pos + TARGET_CHUNK_SEC
            nxt = min(near, key=lambda s: abs(s - goal)) if near else times[min(bisect_left(times, goal), len(times) - 1)]
        stop = end if nxt is None or nxt >= last else nxt
        chunks.append({
            "start": pos,
            "duration": stop - pos,
            "keys": [round(s - pos, 6) for s in starts if pos < s < stop],
        })
        if stop == end:
            return chunks
        pos = stop


# --- Reading the index back, and cutting ---

def read_scene_index(video: Path) -> list[float]:
    """Scene starts stored in a compressed file; an empty list when it has none."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    ).stdout
    try:
        tags = json.loads(out).get("format", {}).get("tags", {})
    except (json.JSONDecodeError, AttributeError):
        return []
    for value in tags.values():
        if str(value).startswith(INDEX_PREFIX):
            try:
                return decode_scene_index(str(value))
            except ValueError:
                return []
    return []


def cut_scene(video: Path, out: Path, start: float, stop: float | None) -> None:
    """Copy one scene out of the file. No frame is decoded or encoded again."""
    # Seek a hair past the keyframe: a seek to its rounded time may land on the one before.
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start + 0.004:.3f}", "-i", str(video)]
    if stop is not None:
        cmd += ["-t", f"{max(0.001, stop - start - 0.004):.3f}"]
    subprocess.run([*cmd, "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-map_metadata", "-1",
                    "-avoid_negative_ts", "make_zero", str(out)], check=True)


def parse_scene_numbers(text: str, count: int) -> list[int]:
    """`3`, `2,5` or `4-7` -> scene numbers, all between 1 and `count`."""
    picked: list[int] = []
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        lo, hi = int(first), int(last or first)
        if not 1 <= lo <= hi <= count:
            raise ValueError(f"scene {part.strip()} is outside 1-{count}")
        picked += range(lo, hi + 1)
    return sorted(set(picked))


def main() -> None:
    from manifest_pressure.video import (
        ensure_local_bin_on_path,
        make_console_output_safe,
        probe_duration,
    )

    make_console_output_safe()
    ensure_local_bin_on_path()
    ap = argparse.ArgumentParser(prog="mfpcut", description="mfpcut — list and cut the scenes of a compressed video without re-encoding")
    ap.add_argument("video", help="A video compressed by mfpc")
    ap.add_argument("--scene", help="Scenes to extract: 3 or 2,5 or 4-7 (leave out to list them)")
    ap.add_argument("--out", help="Folder for the clips (default: <video name>_scenes next to the video)")
    args = ap.parse_args()

    if not shutil.which("ffmpeg") and not bootstrap.ready(video=False):
        sys.exit(1)
    video = Path(args.video).expanduser().resolve()
    if not video.is_file():
        sys.exit(f"[ERROR] Video not found: {video}")
    starts = read_scene_index(video)
    if not starts:
        sys.exit("[ERROR] This file has no scene index. Compress the original again with mfpc 8.1 or later.")
    ends = [*starts[1:], probe_duration(video)]

    if not args.scene:
        for n, (a, b) in enumerate(zip(starts, ends), start=1):
            print(f"{n:4d}  {a:10.3f} s  {b - a:8.3f} s")
        return
    try:
        numbers = parse_scene_numbers(args.scene, len(starts))
    except ValueError as exc:
        sys.exit(f"[ERROR] {exc}")
    out_dir = Path(args.out).expanduser().resolve() if args.out else video.parent / f"{video.stem}_scenes"
    os.makedirs(out_dir, exist_ok=True)
    for n in numbers:
        out = out_dir / f"scene_{n:04d}{video.suffix}"
        cut_scene(video, out, starts[n - 1], ends[n - 1] if n < len(starts) else None)
        print(f"[OK] {out}")


if __name__ == "__main__":
    main()
