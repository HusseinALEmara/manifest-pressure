"""What every command of the tool hands over: a whole result that is never larger than its source."""
from __future__ import annotations

import glob
import shutil
import subprocess
from pathlib import Path

END_TOLERANCE_SEC = 1.5  # sound is stored in blocks, and engine 8 leaves out every second picture


def ends(path: Path) -> dict[str, float]:
    """When the first picture stream and the first sound stream end, in seconds. Read from the packets, not from what the
    file says about itself."""
    with subprocess.Popen(["ffprobe", "-v", "error", "-show_entries", "packet=codec_type,stream_index,pts_time:format=start_time",
                           "-of", "csv", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
        last: dict[tuple[str, int], float] = {}
        start = 0.0
        for line in proc.stdout:
            what, *values = line.strip().split(",")
            try:
                if what == "packet":
                    stream = (values[0], int(values[1]))
                    last[stream] = max(last.get(stream, 0.0), float(values[2]))
                elif what == "format":
                    start = float(values[0])
            except (ValueError, IndexError):  # "N/A"
                continue
    return {kind: last[min(s for s in last if s[0] == kind)] - start for kind in {s[0] for s in last}}


def check_whole(src: Path, made: Path, kinds: tuple[str, ...] = ("video", "audio")) -> None:
    """Raise unless the result goes on to the end of its source.

    ffmpeg takes a source that suddenly cannot be read any further (a shared folder, a network drive, a worn-out disk) for one
    that has ended, and reports success. The original may be deleted after this check, so it reads both files afresh."""
    original, result = ends(src), ends(made)
    for kind in kinds:
        if kind in original and result.get(kind, 0.0) < original[kind] - END_TOLERANCE_SEC:
            name = "picture" if kind == "video" else "sound"
            raise RuntimeError(f"its {name} ends after {result.get(kind, 0.0):.1f} s, the original's after {original[kind]:.1f} s")


def keep_source(src: Path, dst: Path) -> Path:
    """Deliver the source itself, under the result's name and the source's own ending. Returns its path."""
    kept = dst.with_suffix(src.suffix)
    if not (kept.exists() and kept.samefile(src)):
        part = kept.with_name(kept.name + ".part")
        shutil.copyfile(src, part)
        part.replace(kept)
    if dst != kept:
        dst.unlink(missing_ok=True)
    return kept


def keep_smaller(src: Path, dst: Path) -> Path:
    """The finished file `dst`, or the source in its place when nothing smaller came out."""
    return dst if dst.stat().st_size < src.stat().st_size else keep_source(src, dst)


def delivered(dst: Path) -> Path:
    """Where the result really is: the source may have been kept under another ending."""
    if dst.exists():
        return dst
    return next(iter(sorted(dst.parent.glob(glob.escape(dst.stem) + ".*"))), dst)


def kept_note(before: int, after: int) -> str:
    return "" if after < before else "\n[INFO] Nothing smaller came out: this file was already compressed strongly. The original was kept."
