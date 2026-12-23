"""Recognising a film that is already compressed: by title, size and the first 10 seconds.

The result files are the truth, not a `# DONE` line in a text file: such a line can be
deleted, or written again by mistake. Before a file is compressed, its title is looked
for among the results; a candidate must be smaller than the original, and the first
10 seconds of both files are decoded and compared. If they agree, the original is
marked as already compressed in the device registry and left alone.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from manifest_pressure import settings

SECONDS = 10          # how much of the beginning is compared
GRID = 32             # every frame is compared as 32x32 grey
SAME_PICTURE = 18.0   # mean difference of grey values (0..255) that still counts as the same
SAME_SOUND = 0.15     # difference of the sound, as a share of its own loudness

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".3gp"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".wma", ".aiff", ".aif", ".amr"}
IMAGE_EXTS = {".avif", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".heif", ".jxl"}
RESULT_EXTS = VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS | {".hevc"}

_index_cache: dict[str, tuple[float, dict[str, list[Path]]]] = {}
CACHE_SECONDS = 20.0


def clear_cache() -> None:
    _index_cache.clear()


# --- Titles ---

def clear_title(name: str) -> str:
    """A title that can be compared: no endings, no `_original`/`_compressed`, no punctuation."""
    stem = Path(str(name)).stem
    for _ in range(3):
        low = stem.casefold()
        if low.endswith("_original"):
            stem = stem[: -len("_original")]
        elif re.search(r"(?i)_compressed(_\d+)?(_v\d+)?$", stem):
            stem = re.sub(r"(?i)_compressed(_\d+)?(_v\d+)?$", "", stem)
        elif re.search(r"(?i)\.f\d+$", stem):
            stem = re.sub(r"(?i)\.f\d+$", "", stem)
        else:
            break
    stem = re.sub(r"[^0-9A-Za-z\u0600-\u06FF]+", " ", stem)
    return " ".join(stem.casefold().split())


def _same_title(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    # "The Great Tidings" and "The Great Tidings 2" are close enough to be compared;
    # the first 10 seconds decide in the end.
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 12 or not long.startswith(short):
        return False
    return long[len(short):].strip().isdigit()


# --- Where results may be ---

def result_roots(cfg: dict) -> list[Path]:
    roots: list[Path] = []
    try:
        roots.append(settings.folder_path("results_folder", cfg).expanduser())
    except (OSError, KeyError):
        pass
    return roots


def _result_index(root: Path) -> dict[str, list[Path]]:
    """Every result under `root`, grouped by its clear title (rebuilt at most every 20 seconds)."""
    now = time.monotonic()
    cached = _index_cache.get(str(root))
    if cached is not None and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    index: dict[str, list[Path]] = {}
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.startswith(".mp_work_"))
            base = Path(dirpath)
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                p = base / name
                if p.suffix.lower() not in RESULT_EXTS:
                    continue
                index.setdefault(clear_title(name), []).append(p)
    _index_cache[str(root)] = (now, index)
    return index


def candidate_results(src: Path, cfg: dict) -> list[Path]:
    """Results that may belong to `src`: beside it, and in the results folder, by title."""
    found: list[Path] = []
    seen: set[Path] = set()

    def add(p: Path) -> None:
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key not in seen and p.is_file():
            seen.add(key)
            found.append(p)

    stem = re.sub(r"(?i)_original$", "", src.stem)
    wanted = clear_title(src.name)
    try:
        for p in sorted(src.parent.glob(f"{stem}*")):
            if p.is_file() and p.suffix.lower() in RESULT_EXTS and p.name != src.name and _same_title(wanted, clear_title(p.name)):
                add(p)
    except OSError:
        pass
    for root in result_roots(cfg):
        for title, paths in _result_index(root).items():
            if _same_title(wanted, title):
                for p in paths:
                    if p.name != src.name:
                        add(p)
    return found


# --- The first seconds, decoded ---

def _ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    local = Path.home() / ".manifest_pressure" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return str(local) if local.exists() else None


def _run_ffmpeg(args: list[str], timeout: float = 120.0) -> bytes:
    exe = _ffmpeg()
    if not exe:
        return b""
    try:
        done = subprocess.run([exe, "-v", "error", "-nostdin", *args], capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return b""
    return done.stdout


def picture_frames(path: Path, seconds: int = SECONDS, grid: int = GRID) -> list[bytes]:
    """The first `seconds`, one small grey frame per second."""
    raw = _run_ffmpeg(["-t", str(seconds), "-i", str(path), "-an", "-sn",
                      "-vf", f"fps=1,scale={grid}:{grid}:flags=area", "-pix_fmt", "gray", "-f", "rawvideo", "-"])
    size = grid * grid
    return [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]


def sound_samples(path: Path, seconds: int = SECONDS, rate: int = 8000) -> bytes:
    """The first `seconds` of sound, as small mono samples."""
    return _run_ffmpeg(["-t", str(seconds), "-i", str(path), "-vn", "-sn", "-ac", "1", "-ar", str(rate),
                       "-f", "s16le", "-"])


def _frame_difference(a: bytes, b: bytes) -> float:
    if not a or not b:
        return 255.0
    total = sum(abs(x - y) for x, y in zip(a, b))
    return total / max(1, min(len(a), len(b)))


def same_pictures(a: list[bytes], b: list[bytes]) -> bool:
    pairs = list(zip(a, b))
    if len(pairs) < 2:
        return False
    diffs = sorted(_frame_difference(x, y) for x, y in pairs)
    middle = diffs[len(diffs) // 2]
    return middle <= SAME_PICTURE


def same_sound(a: bytes, b: bytes) -> bool:
    if len(a) < 400 or len(b) < 400:
        return False
    n = min(len(a), len(b)) // 2 * 2
    try:
        import array
        sa = array.array("h", a[:n])
        sb = array.array("h", b[:n])
    except Exception:
        return False
    energy = sum(abs(x) for x in sa) / max(1, len(sa)) or 1.0
    diff = sum(abs(x - y) for x, y in zip(sa, sb)) / max(1, len(sa))
    return diff / energy <= SAME_SOUND


def _kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in AUDIO_EXTS:
        return "sound"
    if ext in IMAGE_EXTS:
        return "picture"
    return "film"


def same_content(a: Path, b: Path) -> bool:
    """Do the first 10 seconds of both files show (or play) the same thing?"""
    kind = _kind(a)
    if kind == "sound":
        return same_sound(sound_samples(a), sound_samples(b))
    if kind == "picture":
        fa, fb = picture_frames(a, seconds=1), picture_frames(b, seconds=1)
        return bool(fa and fb and _frame_difference(fa[0], fb[0]) <= SAME_PICTURE)
    return same_pictures(picture_frames(a), picture_frames(b))


# --- The whole check ---

RESULT_NAME = re.compile(r"(?i)_compressed(_\d+)?(_v\d+)?$")


def is_existing_result(path: Path, cfg: dict | None = None) -> bool:
    """True when `path` is itself a result of the tool, not new work.

    It must be named `..._compressed...` AND either its original lies beside it
    (`Film.mp4` next to `Film_compressed.mp4`) or it lies in the results folder.
    A film that merely has "compressed" in its name is still compressed.
    """
    if not RESULT_NAME.search(path.stem):
        return False
    base = RESULT_NAME.sub("", path.stem)
    if path.with_name(base + path.suffix).exists():
        return True
    cfg = settings.load() if cfg is None else cfg
    for root in result_roots(cfg):
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            continue
    return False


def find_duplicate(src: Path, cfg: dict | None = None, check_content: bool = True) -> Path | None:
    """An existing result of `src`, or None. Title and size first, then the first 10 seconds."""
    cfg = settings.load() if cfg is None else cfg
    if not bool(cfg.get("device_check_results", True)):
        return None
    try:
        src_size = src.stat().st_size
    except OSError:
        return None
    for candidate in candidate_results(src, cfg):
        try:
            size = candidate.stat().st_size
        except OSError:
            continue
        if size <= 0 or size >= src_size:  # a result is smaller than what it came from
            continue
        if not check_content or same_content(src, candidate):
            return candidate
    return None


def mark_already_compressed(src: Path, result: Path, registry_path: Path | None = None) -> None:
    """Remember in the device registry that `src` is already compressed into `result`."""
    try:
        from manifest_pressure import device_scan as ds
    except Exception:
        return
    try:
        size, mtime = ds._file_sig(src)
    except OSError:
        return
    path = ds.REGISTRY_PATH if registry_path is None else registry_path
    reg = ds.load_registry(path)
    reg.setdefault("entries", {})[ds._file_key(src)] = {
        "size": size, "mtime": mtime, "status": "already_compressed",
        "output": str(result), "ts": ds._now_ts(),
    }
    try:
        ds.save_registry(reg, path)
    except OSError:
        return
