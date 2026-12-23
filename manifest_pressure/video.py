#!/usr/bin/env python3
"""mfpc — Manifest Pressure Video+Audio Compressor (GPL-3.0).

Upgrades in this release:
- Engine 9: smallest file; engine 10: high quality. Both keep every frame (ALGORITHMS.md has the measurements).
- Reference frames sit on scene starts and are indexed inside the file, for cutting with mfpcut.
- The sound is encoded once from the original, so it no longer drifts at the 30 s joins.
- Multi-job persistent resume registry (~/.manifest_pressure/jobs_registry.json):
    Remembers EVERY interrupted video even after you compress other videos in between.
    Auto-purges abandoned temp chunks older than 7 days.
- The graphics processor is tried out, then given the work it can really do (gpu.py). Both processors can share the parts of a film.
- The environment is checked, and set up if needed, before every piece of work (bootstrap.ready).
- Improved HTTP 403 fallback format (`bv*+ba/b`) so YouTube retries find an available stream.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from bisect import bisect_left
from collections import deque
from fractions import Fraction
from math import ceil
from pathlib import Path
from typing import Callable, NamedTuple

from manifest_pressure import (
    __version__,
    bootstrap,
    delivery,
    focus,
    gaps,
    gpu,
    scenes,
    settings,
    ui,
)
from manifest_pressure.settings import (
    ENGINES,
    NEWEST_ENGINE,
    PROCESSORS,
    SPEEDS,
    inputs_root,
    results_root,
)
from manifest_pressure.ui import LiveDashboard, fmt_size, fmt_time

HOME_DIR = Path.home() / ".manifest_pressure"
BIN_DIR = HOME_DIR / "bin"
REGISTRY_FILE = HOME_DIR / "jobs_registry.json"
LEGACY_LAST_JOB = HOME_DIR / "last_job.json"
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v", ".wmv", ".ts"}
SEGMENT_SEC = 30
MAX_KEYFRAME_GAP_SEC = 10  # a player can always jump to a place within 10 s
V9_KEYFRAME_GAP_SEC = 20  # engine 9 pays for a still background once per shot; at 30 a jump took 6 s (ALGORITHMS.md, section 6)
NOISY_SOURCE_BPP = 0.10  # bits per pixel: above it a source still carries camera noise
V10_CRF_STEP = 8  # at CRF 56 engine 10 still scores above what engine 9 gave at 48 (ALGORITHMS.md, section 6)
MAX_CRF = 63  # SVT-AV1 refuses anything above
AUTO_CRF = 42  # asked for, it means: chosen for every film
STRENGTH_STEPS = {"balanced": 0, "smaller": 3, "better": -5}  # added to the strength chosen for a film (measured: ALGORITHMS.md, section 6)
# Engine 10 makes every film at least this small (a part of the source), and smaller still while it looks better than this (VMAF).
GOALS = {"balanced": (0.17, 84.0), "smaller": (0.11, 78.0), "better": (0.40, 92.0)}  # (ALGORITHMS.md, section 6)
SMALL_SIDE, SMALL_PRESET = 720, 6  # pictures up to this size are written with this effort, in fast mode too
V9_CRF_STEP = 14  # chosen by eye and measure on real film (ALGORITHMS.md, section 6)
DROP_CRF_STEP = 2  # engine 9 with --drop: about half the frames are left, so each may cost more
SHRINK_FROM = 1080  # engine 9 stores pictures with a short side of 1080 or more smaller: 1920x1080 as 1600x900
KEY_EARLY_SEC = 0.002  # a frame whose time was rounded down still counts as the scene's first
CHUNK_TRIES = 3  # for a chunk in which pictures are missing
DAMAGE_ACCEPTED = 0.02  # of a chunk's pictures, when the film itself is damaged
PAUSED = 130  # what the program answers after Ctrl+C
RETRY_SEC = 3600.0  # the watcher tries a film that failed again after this long
IO_WAITS = (1.0, 3.0, 8.0)  # seconds before a folder that failed is asked again
SETTLED_SEC = 15.0  # the watcher takes a file once nothing was written to it for this long
PRESETS = {"normal": {"v9": 4, "v10": 6}, "fast": {"v9": 6, "v10": 8}}  # of SVT-AV1; 8 for every other engine
FAST_CRF_STEP = 1  # of engine 10: its quicker search makes files 5% larger, this makes them 4% smaller (ALGORITHMS.md, section 6)
PROCESSOR, GRAPHICS = "Processor", "Graphics processor"  # the names of the two workers on the screen


def ensure_local_bin_on_path() -> None:
    if BIN_DIR.exists():
        os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")


_ORIG_WIN_STDIN_MODE: int | None = None


def enable_windows_ansi() -> bool:
    if os.name != "nt":
        return sys.stdout.isatty()
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return sys.stdout.isatty()
    except Exception:
        pass
    return False


def disable_windows_quick_edit() -> None:
    """Prevent accidental mouse clicks inside Windows CMD from freezing encoding."""
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h_in = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h_in, ctypes.byref(mode)):
            _ORIG_WIN_STDIN_MODE = mode.value
            # Clear ENABLE_QUICK_EDIT_MODE (0x0040), set ENABLE_EXTENDED_FLAGS (0x0080)
            new_mode = (mode.value & ~0x0040) | 0x0080
            kernel32.SetConsoleMode(h_in, new_mode)
    except Exception:
        pass


def restore_windows_quick_edit() -> None:
    """Restore original Windows CMD input mode on exit."""
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt" or _ORIG_WIN_STDIN_MODE is None:
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h_in = kernel32.GetStdHandle(-10)
        kernel32.SetConsoleMode(h_in, _ORIG_WIN_STDIN_MODE)
    except Exception:
        pass
    _ORIG_WIN_STDIN_MODE = None


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def sanitize_disk_name(name: str, fallback: str = "video") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:70].strip(" ._") if cleaned else fallback


def ascii_display(name: str, fallback: str = "video") -> str:
    if all(ord(c) < 128 for c in name):
        return name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return cleaned[:45] if len(cleaned) >= 3 else fallback


def job_key_for(src: Path, dst: Path) -> str:
    raw = f"{src.resolve()}|{dst.resolve()}".encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:12]


# --- Multi-job persistent registry with 7-day auto-cleanup ---

def load_registry() -> dict[str, dict]:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    reg: dict[str, dict] = {}
    if REGISTRY_FILE.exists():
        try:
            loaded = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                reg = loaded
        except Exception:
            reg = {}
    # Migrate single legacy last_job.json if present
    if LEGACY_LAST_JOB.exists():
        try:
            old = json.loads(LEGACY_LAST_JOB.read_text(encoding="utf-8"))
            if isinstance(old, dict) and old.get("src") and old.get("dst"):
                k = job_key_for(Path(old["src"]), Path(old["dst"]))
                old.setdefault("updated_at", time.time())
                reg.setdefault(k, old)
        except Exception:
            pass
    return cleanup_stale_jobs(reg)


def save_registry(reg: dict[str, dict]) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REGISTRY_FILE)


def cleanup_stale_jobs(reg: dict[str, dict]) -> dict[str, dict]:
    cutoff = time.time() - settings.load()["keep_days"] * 86400
    alive: dict[str, dict] = {}
    changed = False
    for k, entry in reg.items():
        ts = float(entry.get("updated_at") or time.time())
        work_dir = Path(entry.get("work_dir") or "")
        if ts < cutoff:
            if work_dir.name.startswith(".mp_work_") and work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)
            changed = True
        else:
            alive[k] = entry
    if changed:
        save_registry(alive)
    return alive


def upsert_job(entry: dict) -> str:
    reg = load_registry()
    k = job_key_for(Path(entry["src"]), Path(entry["dst"]))
    entry["updated_at"] = time.time()
    reg[k] = entry
    save_registry(reg)
    return k


def remove_job(src: Path, dst: Path) -> None:
    reg = load_registry()
    k = job_key_for(src, dst)
    if k in reg:
        reg.pop(k, None)
        save_registry(reg)
    LEGACY_LAST_JOB.unlink(missing_ok=True)


# yt-dlp keeps each stream of a "video+audio" download as NAME.f<format_id>.<ext>
# until it merges them, so such a file holds one stream only (often no sound).
# Our own template is NAME_original.%(ext)s, so a stream of it is NAME_original.f<id>.<ext>
# (ids such as 401, 251-1, hls-1080p); elsewhere only numeric ids are matched, so a
# title like "talk.final.webm" stays a finished file.
_UNMERGED_STREAM_RE = re.compile(r"(?:_original\.f[^.]+|\.f\d+(?:-\d+)?)\.[a-z0-9]+$", re.IGNORECASE)
_TEMP_MARKERS = (".part", ".ytdl", ".temp", "_vtmp.", "_atmp.")


def is_finished_download_name(name: str) -> bool:
    """Whether a file name in an input folder can be a finished, merged download."""
    lower = name.lower()
    if Path(lower).suffix not in VIDEO_EXTS:
        return False
    if any(marker in lower for marker in _TEMP_MARKERS):
        return False
    return _UNMERGED_STREAM_RE.search(lower) is None


def find_existing_download(disk_label: str) -> tuple[Path, Path] | None:
    """Return a finished, playable earlier download of this video, never a leftover part."""
    folder = inputs_root() / sanitize_disk_name(disk_label)
    if not folder.exists():
        return None
    files = [f for f in folder.iterdir() if f.is_file()]
    for f in sorted(files, key=lambda p: p.stat().st_size, reverse=True):
        if f.stat().st_size > 1024 and is_finished_download_name(f.name) and probe_duration(f) > 0.0:
            return folder, f
    return None


def extract_video_id(url: str) -> str:
    """Extract canonical video ID from YouTube/common URLs, or empty string."""
    u = url.strip()
    patterns = [
        r"(?:youtube\.com/watch\?.*?v=|youtu\.be/|youtube\.com/shorts/|youtube\.com/embed/)([A-Za-z0-9_-]{6,15})",
    ]
    for pat in patterns:
        m = re.search(pat, u)
        if m:
            return m.group(1)
    return ""


def search_local_device_for_video(url: str) -> tuple[Path | None, dict | None]:
    """Search jobs registry and local user folders BEFORE downloading from a URL."""
    vid_id = extract_video_id(url).lower()
    url_norm = url.strip().rstrip("/")
    reg = load_registry()

    # 1) Check persistent jobs registry first (exact URL or video ID match)
    for entry in reg.values():
        src_p = Path(entry.get("src") or "")
        if not src_p.exists():
            continue
        e_url = str(entry.get("source_url") or "").strip().rstrip("/")
        e_id = str(entry.get("video_id") or "").lower()
        if (url_norm and e_url == url_norm) or (vid_id and (e_id == vid_id or vid_id in src_p.name.lower())):
            return src_p, entry

    if not vid_id:
        return None, None

    # 2) Search Desktop/ManifestPressure_Inputs + common user folders (bounded, fast)
    search_roots = [
        inputs_root(),
        Path.home() / "Desktop",
        Path.home() / "Downloads",
        Path.home() / "Videos",
        Path.home() / "Documents",
    ]
    skip_dirs = {
        "appdata", "node_modules", ".git", "__pycache__", "venv", ".venv",
        "manifestpressure_results", "windows", "program files", "program files (x86)",
    }
    visited = 0
    seen_roots: set[Path] = set()
    for root in search_roots:
        if not root.exists():
            continue
        rr = root.resolve()
        if rr in seen_roots:
            continue
        seen_roots.add(rr)
        base_depth = len(rr.parts)
        for cur, dirs, files in os.walk(rr):
            cur_p = Path(cur)
            if len(cur_p.parts) - base_depth >= 4:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in skip_dirs]
            for fn in files:
                visited += 1
                if visited > 5000:
                    return None, None
                p = cur_p / fn
                if p.suffix.lower() not in VIDEO_EXTS:
                    continue
                if fn.endswith("_compressed_v7.mkv") or fn.endswith("_compressed_v8.mkv"):
                    continue
                if vid_id in fn.lower() or vid_id in cur_p.name.lower():
                    # Check if this matched file already has a registry entry
                    for entry in reg.values():
                        if Path(entry.get("src") or "").resolve() == p.resolve():
                            return p, entry
                    return p, None
    return None, None


def is_url(value: str) -> bool:
    v = value.strip().lower()
    return v.startswith(("http://", "https://", "www."))


def normalize_url(value: str) -> str:
    """Give a scheme-less `www.` link its https:// so every downloader accepts it."""
    v = value.strip()
    return f"https://{v}" if v.lower().startswith("www.") else v


def detect_hardware_info() -> dict:
    """Cores, clock speed and memory, as far as the system tells."""
    logical = os.cpu_count() or 1
    info: dict = {"logical_cores": logical, "physical_cores": logical, "freq_ghz": None, "ram_total_gb": None, "ram_avail_gb": None}
    try:
        import psutil
        info["logical_cores"] = psutil.cpu_count(logical=True) or logical
        info["physical_cores"] = psutil.cpu_count(logical=False) or logical
        freq = psutil.cpu_freq()
        info["freq_ghz"] = freq.max / 1000.0 if freq and freq.max else None
        vm = psutil.virtual_memory()
        info["ram_total_gb"], info["ram_avail_gb"] = vm.total / 1024 ** 3, vm.available / 1024 ** 3
    except Exception:
        pass
    return info


def is_weak_device(hw: dict) -> bool:
    """True on low-power devices (<=2 physical cores, <=4 logical threads, or <=8.5 GB RAM).

    In `auto` and `both` mode such devices run CPU-only to avoid GPU/CPU stalls and
    long trial delays. Stronger devices keep the automatic GPU trial unchanged, and
    `gpu` chosen by hand still runs as asked.
    """
    phys = int(hw.get("physical_cores") or 1)
    logi = int(hw.get("logical_cores") or 1)
    ram = hw.get("ram_total_gb")
    return phys <= 2 or logi <= 4 or (ram is not None and float(ram) <= 8.5)


def effective_processor(mode: str, drop: bool, hw: dict) -> tuple[str, bool]:
    """Who works in this run: `(mode, weak_auto)`.

    `drop` and a weak device under `auto`/`both` leave the graphics processor out and
    let the CPU run alone. `gpu` chosen by hand is kept as asked.
    """
    weak_auto = mode in ("auto", "both") and is_weak_device(hw)
    return ("cpu" if (drop or weak_auto) else mode), weak_auto


def recommended_workers(hw: dict, requested: int = 0) -> int:
    """How many chunks the processor encodes at once, from its cores and the free memory."""
    if requested > 0:
        return min(8, requested)
    cores = int(hw.get("logical_cores", 1))
    total_gb = hw.get("ram_total_gb")
    avail_gb = hw.get("ram_avail_gb")
    # Each SVT-AV1 instance on HD/4K video can use ~3.0-3.5 GB RAM.
    # Require >=6 threads, >=12 GB total RAM, and >=7.0 GB free RAM before launching 2+ workers.
    if cores >= 6 and (total_gb is None or total_gb >= 12.0) and (avail_gb is not None and avail_gb >= 7.0):
        return max(1, min(4, cores // 3, int(avail_gb // 3.5)))
    return 1


class ResourceMonitor:
    """How busy the computer is: processor, memory and graphics processor."""

    def __init__(self) -> None:
        self.gpu = gpu.GpuMeter()
        try:
            import psutil
            self._psutil = psutil
            psutil.cpu_percent(interval=None, percpu=True)  # the first reading only starts the count
        except ImportError:
            self._psutil = None

    def snapshot(self, pids: tuple[int, ...] = ()) -> dict:
        """Values for the live screen. `pids`: the programs whose memory is shown as used by this work."""
        values: dict = {"gpu_pct": self.gpu.read(), "cpu_pct": None}
        if self._psutil is None:
            return values
        try:
            cores = [float(c) for c in self._psutil.cpu_percent(interval=None, percpu=True)]
            memory = self._psutil.virtual_memory()
            values.update(cpu_pct=sum(cores) / max(1, len(cores)), core_pcts=cores,
                          ram_free=f"{memory.available / 1e9:.1f} GB of {memory.total / 1e9:.0f} GB",
                          disk_free=fmt_size(shutil.disk_usage(Path.home()).free))
            used = 0
            for pid in (os.getpid(), *pids):
                try:
                    used += self._psutil.Process(pid).memory_info().rss
                except self._psutil.Error:  # it ended in between
                    continue
            values["ram_used"] = fmt_size(used)
        except Exception:
            pass
        return values


def probe_duration(video_path: Path) -> float:
    ensure_local_bin_on_path()
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return max(0.0, float(res.stdout.strip()))
    except Exception:
        return 0.0


def verify_segment_ok(seg_path: Path) -> bool:
    return seg_path.exists() and seg_path.stat().st_size > 256 and probe_duration(seg_path) > 0.1


def probe_source_codec_and_bitrate(src: Path, duration: float) -> tuple[str, float, int, int, float]:
    """Return (codec, bitrate_bps, width, height, fps) reliably even for MKV/WebM."""
    codec = ""
    bps = 0.0
    width, height, fps = 1280, 720, 30.0
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,bit_rate,width,height,r_frame_rate",
                "-of", "json", str(src),
            ],
            text=True,
        )
        data = json.loads(out)
        st = (data.get("streams") or [{}])[0]
        codec = str(st.get("codec_name") or "").lower()
        if st.get("bit_rate") and str(st["bit_rate"]).isdigit():
            bps = float(st["bit_rate"])
        width = int(st.get("width") or width)
        height = int(st.get("height") or height)
        fr = str(st.get("r_frame_rate") or "30/1")
        num, den = (fr.split("/") + ["1"])[:2]
        fps = max(1.0, float(num) / max(1.0, float(den)))
    except Exception:
        pass
    if bps <= 0.0 and duration > 0.5 and src.exists():
        bps = (src.stat().st_size * 8.0) / duration
    return codec, bps, width, height, fps


def compute_anti_bloat_params(
    codec: str,
    src_bps: float,
    requested_crf: int,
    width: int = 1280,
    height: int = 720,
    fps: float = 30.0,
    v10: bool = False,
    v9: bool = False,
    drop: bool = False,
) -> tuple[int, list[str], str]:
    """Dynamic BPP-aware CRF & bitrate cap (smoothly adapts from 25% cap on raw files up to 88% on tight 4K)."""
    is_modern = codec in ("av1", "vp9", "hevc", "h265")
    pps = max(1.0, float(width) * float(height) * max(1.0, float(fps)))
    bpp = src_bps / pps if src_bps > 0 else 0.08

    if bpp >= 0.20:
        cap_factor = 0.35 if is_modern else 0.25
        auto_crf = 42
    elif bpp >= 0.10:
        cap_factor = 0.55 if is_modern else 0.45
        auto_crf = 45
    elif bpp >= 0.05:
        cap_factor = 0.72 if is_modern else 0.62
        auto_crf = 48 if is_modern else 44
    else:
        cap_factor = 0.88 if is_modern else 0.82
        auto_crf = 50 if is_modern else 46

    eff_crf = max(requested_crf, auto_crf) if is_modern else auto_crf if requested_crf == 42 else requested_crf
    if v9 or v10:
        eff_crf = requested_crf if requested_crf != 42 else auto_crf + (V10_CRF_STEP if v10 else DROP_CRF_STEP if drop else V9_CRF_STEP)
        eff_crf = min(eff_crf, MAX_CRF)
    extra: list[str] = []
    note = ""
    if src_bps > 150_000:
        cap_kbps = max(80, int((src_bps * cap_factor) / 1000.0))
        extra = ["-maxrate", f"{cap_kbps}k", "-bufsize", f"{cap_kbps * 2}k"]
        note = f"BPP {bpp:.3f} ({codec or 'src'} {src_bps/1e6:.2f}Mbps) -> CRF {eff_crf} / cap {int(cap_factor*100)}% ({cap_kbps/1000:.2f}Mbps)"
    return eff_crf, extra, note


def build_video_encoder_args(
    preset: int, crf: int, lp_threads: int = 0, v10: bool = False, fps: float = 30.0, v9: bool = False
) -> list[str]:
    """Options for writing AV1 with the processor."""
    # Intra-frame AV1 tiling (verified +11% faster, ~+0.7% size, better multi-core decode!)
    cores = os.cpu_count() or 1
    tile_opts = ":tile-columns=1" if cores >= 2 else ""
    if lp_threads and lp_threads > 0:
        tile_opts += f":lp={lp_threads}"

    if v9 or v10:
        # Quantisation matrices spend fewer bits on fine detail the eye is weak at; variance boost gives
        # them to flat and dark areas, where the eye sees every fault. Each option was
        # measured alone at equal quality (ALGORITHMS.md, "What was measured").
        options = ["-g", str(keyframe_every(fps, v9)), "-pix_fmt", "yuv420p10le",
                   "-svtav1-params", f"tune=0:enable-qm=1:qm-min=0:enable-variance-boost=1:variance-boost-strength=1{tile_opts}"]
    elif preset >= 10:
        options = ["-pix_fmt", "yuv420p", "-svtav1-params", f"tune=0:fast-decode=1{tile_opts}"]
    elif preset >= 7:
        options = ["-pix_fmt", "yuv420p10le",
                   "-svtav1-params", f"tune=0:enable-overlays=1:enable-restoration=0:fast-decode=1{tile_opts}"]
    else:
        options = ["-pix_fmt", "yuv420p10le",
                   "-svtav1-params", f"tune=0:enable-overlays=1:enable-restoration=1:enable-tf=1:film-grain=6{tile_opts}"]
    return ["-c:v", "libsvtav1", "-preset", str(preset), "-crf", str(crf), *options]


def keyframe_every(fps: float, v9: bool) -> int:
    """Longest distance between reference frames, in frames."""
    return max(1, round(fps * (scenes.MAX_CHUNK_SEC if v9 else MAX_KEYFRAME_GAP_SEC)))


FILM_QUESTION = "Path or link of the video"
DISK_FULL = 50_000_000  # with less than this free, a failure is taken for a full disk


class EncodeFailed(RuntimeError):
    """ffmpeg did not finish a chunk."""


class PicturesMissing(EncodeFailed):
    """ffmpeg reported success, but the chunk does not hold the pictures it should."""


class GpuFailed(EncodeFailed):
    """The film cannot be finished in the format it was begun in: the engine itself writes all of it again."""


class Stopped(Exception):
    """The user pressed Ctrl+C."""


def encode_chunk(cmd: list[str], state: dict, stop: threading.Event, lock: threading.Lock, folder: Path | None = None) -> None:
    """Run ffmpeg for one chunk, in `folder`, and write its progress into `state`."""
    with lock:
        if stop.is_set():
            raise Stopped
        proc = subprocess.Popen([cmd[0], "-loglevel", "error", "-nostats", "-progress", "pipe:1", *cmd[1:]], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=folder)
        state.update(proc=proc, sec=0.0, bytes=0, began=time.monotonic(), moved=time.monotonic())
    errors: deque[str] = deque(maxlen=30)
    reader = threading.Thread(target=errors.extend, args=(proc.stderr,), daemon=True)  # a full pipe would block ffmpeg
    reader.start()
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us" and value.isdigit() and int(value) / 1e6 > state["sec"]:
            state.update(sec=int(value) / 1e6, moved=time.monotonic())
        elif key == "total_size" and value.isdigit():
            state["bytes"] = int(value)
    code = proc.wait()
    reader.join(timeout=2.0)
    state["proc"] = None
    if stop.is_set():
        raise Stopped
    if code != 0:
        raise EncodeFailed("".join(errors).strip()[-400:] or f"ffmpeg ended with code {code}")


def pictures_wanted(item: dict, v8: bool) -> int | None:
    """How many pictures a finished chunk must hold. None when the plan does not know."""
    if "pictures" in item:  # --drop
        return item["pictures"]
    if "frames" not in item:
        return None
    return (item["frames"] + 1) // 2 if v8 else item["frames"]


def check_pictures(counts: list[int], wanted: int | None) -> None:
    """Raise unless the newest of `counts` (one for each try) is right.

    A source that cannot be read any further looks to ffmpeg like one that has ended. A film that is itself a little damaged
    gives the same count every time, and a few pictures less are then accepted."""
    if wanted is None or counts[-1] == wanted:
        return
    if len(counts) > 1 and counts[-1] == counts[-2] and abs(counts[-1] - wanted) <= max(2, wanted * DAMAGE_ACCEPTED):
        return
    raise PicturesMissing(f"only {counts[-1]} of its {wanted} pictures could be read" if counts[-1] < wanted
                          else f"it holds {counts[-1]} pictures instead of {wanted}")


def plan_work(src: Path, duration: float, **scan: object) -> tuple[list[dict], list[float]]:
    """Chunks that begin on scenes, and the scene starts. Falls back to plain slices if the scan fails."""
    try:
        times = scenes.frame_times(src)
        starts = scenes.snap_to_frames(scenes.detect_scene_cuts(src, **scan), times)
        chunks = scenes.plan_chunks(starts, times, max(duration, times[-1] + 0.001))
        # Seek a quarter of a frame early: a cut then falls between two frames, never on one. (At half a
        # frame the encoder's clock rounds either way, and scene starts landed one frame late.)
        quarter = min((b - a for a, b in zip(times, times[1:])), default=0.04) / 4
        for c in chunks:
            c["lead"] = quarter if c["start"] > times[0] else 0.0
            first = bisect_left(times, c["start"] - quarter)
            c["cuts"] = [bisect_left(times, c["start"] + k - quarter) - first for k in c["keys"]]
            c["frames"] = bisect_left(times, c["start"] + c["duration"] - quarter) - first
        return chunks, starts
    except (subprocess.CalledProcessError, OSError, IndexError):
        n = max(1, int((duration + SEGMENT_SEC - 0.001) // SEGMENT_SEC))
        return [
            {"start": i * SEGMENT_SEC, "duration": min(SEGMENT_SEC, max(0.1, duration - i * SEGMENT_SEC)) if duration > 0 else SEGMENT_SEC, "keys": [], "lead": 0.0}
            for i in range(n)
        ], []


def chunk_input_args(item: dict, src: Path) -> list[str]:
    """ffmpeg input options that read exactly the frames of one chunk."""
    lead = float(item.get("lead", 0.0))
    return ["-ss", f"{max(0.0, float(item['start']) - lead):.6f}", "-t", f"{float(item['duration']):.6f}", "-i", str(src)]


def keyframe_args(item: dict, once_per_shot: bool = False) -> list[str]:
    """Force a reference frame on the first frame of every scene inside the chunk.

    `once_per_shot` (engine 9) adds more only inside shots well over 20 s, spread evenly. Left to count by
    itself, the encoder put one on the last frame before a cut, and paid for a picture seen for one frame.
    """
    keys = list(item.get("keys") or [])
    dropped = "missing" in item
    if dropped or once_per_shot:
        # With frames dropped the encoder's own count, which is in frames, would make 10 s a minute.
        stops = [0.0, *keys, float(item["duration"])]
        for a, b in zip(stops, stops[1:]):
            parts = int((b - a) // MAX_KEYFRAME_GAP_SEC) + 1 if dropped else max(1, ceil((b - a) / V9_KEYFRAME_GAP_SEC - 0.2))
            keys += [a + (b - a) * i / parts for i in range(1, parts)]
        keys.sort()
    return ["-force_key_frames", ",".join(f"{k - KEY_EARLY_SEC:.6f}" for k in keys)] if keys else []


def plan_gaps(item: dict, src: Path, work_dir: Path) -> list[str]:
    """Engine 9: choose the frames of one chunk to drop. Returns the ffmpeg option that drops them."""
    kept, total = gaps.choose_frames(gaps.small_frames(chunk_input_args(item, src)), item.get("cuts") or [])
    if not kept:
        raise RuntimeError(f"no frame could be read at {float(item['start']):.1f} s")
    item["missing"] = gaps.gaps_of(kept, total)
    item["pictures"] = len(kept) + max(0, item.get("frames", total) - total)  # frames that could not be read are missed here
    # In a file, because a long list does not fit on a Windows command line.
    script = work_dir / f"filter_{int(item['idx']):05d}.txt"
    script.write_text(",".join([gaps.select_filter(kept), *item["filters"]]), encoding="utf-8")
    return ["-/filter:v", str(script), "-fps_mode", "vfr"]


def shrink_filter(width: int, height: int, drop: bool = False) -> list[str]:
    """Engine 9: large pictures are stored smaller; every player enlarges them to its window anyway."""
    if min(width, height) >= SHRINK_FROM:
        # Five sixths gave the best picture at the size aimed for; two thirds with --drop and from 4K up.
        half = "/3)*2" if drop or min(width, height) >= 2 * SHRINK_FROM else "*5/12)*2"
        return [f"scale=trunc(iw{half}:trunc(ih{half}:flags=lanczos"]
    return ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]


def source_pix_fmt(src: Path) -> str:
    return subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=pix_fmt", "-of", "default=noprint_wrappers=1:nokey=1", str(src)],
        capture_output=True, text=True, check=False).stdout.strip()


def shown_size(src: Path, width: int, height: int) -> tuple[int, int]:
    """Width and height as ffmpeg hands the pictures on: a phone held upright stores them lying, with a note to turn them."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream_side_data=rotation", "-of", "default=noprint_wrappers=1:nokey=1", str(src)],
        capture_output=True, text=True, check=False).stdout.split()
    try:
        return (height, width) if out and round(float(out[0])) % 180 else (width, height)
    except ValueError:
        return width, height


def source_rate(src: Path) -> Fraction:
    """Frames per second of the source, exactly (30000/1001, not 29.97)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(src)],
        capture_output=True, text=True, check=False).stdout.strip().strip(",")
    try:
        return Fraction(out)
    except (ValueError, ZeroDivisionError):
        return Fraction(30)


def all_gaps(items: list[dict], work_dir: Path) -> list[int] | None:
    """The gaps of the whole film, or None if any chunk does not hold exactly the frames that were planned.

    A wrong list would put every later frame in the wrong place; without a list the player still works
    from the time stamps.
    """
    missing: list[int] = []
    for item in sorted(items, key=lambda i: int(i["idx"])):
        planned = item.get("missing")
        if planned is None or len(scenes.frame_times(work_dir / item["seg_file"])) != len(planned):
            return None
        missing += planned
    return missing


def source_mark(src: Path) -> list[int]:
    """Size and time of the source: another film saved under the same name is another job."""
    st = src.stat()
    return [st.st_size, int(st.st_mtime)]


def build_or_load_queues(
    src: Path,
    dst: Path,
    work_dir: Path,
    duration: float,
    resume: bool,
    settings: dict | None = None,
    **scan: object,
) -> tuple[dict, dict, Path, Path]:
    """Prepare pre-indexed work_queue.json and strictly ordered completed_queue.json.

    `scan` goes on to `scenes.detect_scene_cuts`."""
    wq_path = work_dir / "work_queue.json"
    cq_path = work_dir / "completed_queue.json"

    work_q: dict | None = None
    comp_q: dict | None = None

    if resume and wq_path.exists():
        try:
            work_q = json.loads(wq_path.read_text(encoding="utf-8"))
        except Exception:
            work_q = None
    if resume and cq_path.exists():
        try:
            comp_q = json.loads(cq_path.read_text(encoding="utf-8"))
        except Exception:
            comp_q = None

    # Chunks made with other settings must never end up in the same film. (Jobs from before 8.1.0 did
    # not record theirs; the engines 9 and 10 of today did not exist then, so they start afresh.)
    if isinstance(work_q, dict) and settings is not None:
        made_with = work_q.get("settings")
        if made_with != settings and (made_with is not None or settings.get("v10") or settings.get("v9")):
            work_q = None

    if not isinstance(work_q, dict) or not isinstance(work_q.get("items"), list) or not work_q["items"]:
        chunks, starts = plan_work(src, duration, **scan)
        items = [{**c, "idx": idx, "seg_file": f"seg_{idx:05d}.mkv", "status": "pending"} for idx, c in enumerate(chunks)]
        work_q = {
            "src": str(src),
            "dst": str(dst),
            "duration": duration,
            "scenes": starts,
            "settings": settings,
            "total_segs": len(items),
            "items": items,
        }
        # Finished chunks of another plan do not fit this one, not even by name.
        comp_q = None
        for stale in work_dir.glob("seg_*.mkv"):
            stale.unlink(missing_ok=True)
    total_segs = len(work_q["items"])

    if not isinstance(comp_q, dict) or comp_q.get("total_segs") != total_segs or not isinstance(comp_q.get("completed"), list):
        comp_q = {
            "src": str(src),
            "dst": str(dst),
            "total_segs": total_segs,
            "completed": [],
        }

    # Verify completed chunks on disk when resuming (strictly trust verified files)
    valid_completed: dict[int, dict] = {}
    if resume:
        by_idx = {int(c["idx"]): c for c in comp_q["completed"] if isinstance(c, dict) and "idx" in c}
        # Also detect legacy sequential segments if completed_queue.json didn't exist yet
        if not by_idx:
            for item in work_q["items"]:
                sp = work_dir / item["seg_file"]
                if sp.exists():
                    by_idx[int(item["idx"])] = {
                        "idx": int(item["idx"]),
                        "start": item["start"],
                        "duration": item["duration"],
                        "seg_file": item["seg_file"],
                        "size": sp.stat().st_size,
                        "verified": True,
                    }
        max_idx = max(by_idx.keys()) if by_idx else -1
        for idx in sorted(by_idx.keys()):
            entry = by_idx[idx]
            sp = work_dir / entry["seg_file"]
            if not sp.exists():
                continue
            # Always re-verify the last chunk on disk in case it was interrupted mid-write
            if idx == max_idx and not verify_segment_ok(sp):
                sp.unlink(missing_ok=True)
                continue
            # A chunk that changed after it was finished (a full disk, a crash) is made again.
            if sp.stat().st_size != int(entry.get("size") or sp.stat().st_size):
                sp.unlink(missing_ok=True)
                continue
            entry["size"] = sp.stat().st_size
            entry["verified"] = True
            valid_completed[idx] = entry

    comp_q["completed"] = [valid_completed[k] for k in sorted(valid_completed.keys())]
    for item in work_q["items"]:
        idx = int(item["idx"])
        item["status"] = "done" if idx in valid_completed else "pending"

    write_json_atomic(wq_path, work_q)
    write_json_atomic(cq_path, comp_q)
    return work_q, comp_q, wq_path, cq_path


def begun_settings(work_dir: Path) -> dict:
    """The settings a paused film was begun with. Empty when nothing is known.

    A film is continued by whoever began it, without a second trial: chunks of two formats cannot be joined."""
    try:
        settings = json.loads((work_dir / "work_queue.json").read_text(encoding="utf-8")).get("settings")
        return settings if isinstance(settings, dict) and "device" in settings else {}
    except (OSError, ValueError, AttributeError):
        return {}


def write_concat_list(path: Path, entries: list[dict], work_dir: Path) -> None:
    """Chunk list for ffmpeg. The exact duration of every chunk keeps the joins from drifting."""
    with open(path, "w", encoding="utf-8") as f:
        for entry in entries:
            name = str((work_dir / entry["seg_file"]).resolve()).replace("'", "'\\''")
            f.write(f"file '{name}'\nduration {float(entry['duration']):.6f}\n")


def join_chunks(list_file: Path, src: Path, out: Path, audio_args: list[str], extra: list[str],
                lead: float = 0.0, tags: dict[str, str] | None = None) -> None:
    """Join the video chunks without re-encoding, and encode the sound once, straight from the source.

    `lead` is how long the source's sound plays before its first picture.
    """
    tag_args: list[str] = []
    if tags:
        # Through a file: the list of gaps of a long film does not fit on a Windows command line.
        tag_file = list_file.with_name("tags.txt")
        tag_file.write_text(";FFMETADATA1\n" + "".join(f"{k}={v}\n" for k, v in tags.items()), encoding="utf-8")
        tag_args = ["-f", "ffmetadata", "-i", str(tag_file), "-map_metadata", "2"]
    inputs, options = tag_args[:4], tag_args[4:]
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-itsoffset", f"{lead:.6f}", "-f", "concat", "-safe", "0", "-i", str(list_file),
         "-i", str(src), *inputs, "-map", "0:v:0", "-map", "1:a:0?", *options, "-c:v", "copy", *audio_args, *extra, str(out)],
        check=True, capture_output=True,
    )


def count_pictures(video_path: Path) -> int:
    """Stored pictures of a video, counted without decoding. 0 when it cannot be read."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
        capture_output=True, text=True, check=False).stdout.strip()
    return int(out) if out.isdigit() else 0


def copy_patiently(src: Path, dst: Path) -> None:
    """Copy a film. A shared folder of Docker Desktop answers "out of memory" for a while when Docker's own memory is
    small and in pieces; that passes."""
    for wait in (*IO_WAITS, None):
        try:
            shutil.copy2(src, dst)
            return
        except OSError as exc:
            if exc.errno != errno.ENOMEM or wait is None:
                raise
            time.sleep(wait)


def first_pictures(video_path: Path, seconds: float) -> list[str]:
    """Checksums of the decoded pictures at the beginning of a video. Empty when it cannot be decoded."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-t", f"{seconds}", "-i", str(video_path), "-map", "0:v:0", "-fps_mode", "passthrough",
                          "-f", "framemd5", "-"], capture_output=True, text=True, check=False).stdout
    return [line.rsplit(",", 1)[-1].strip() for line in out.splitlines() if line and not line.startswith("#")]


def fit_together(one: Path, other: Path, work_dir: Path) -> bool:
    """Whether parts of two writers can stand in one film: joined in turns, every picture must still be decoded as before.

    Without their own descriptions in the stream, ffmpeg joined such parts without a word and half of the pictures were spoiled."""
    order = [one, other, one]
    listed, joined = work_dir / "fit.txt", work_dir / "fit.mp4"
    try:
        listed.write_text("".join("file '{}'\noutpoint 1.0\n".format(str(path.resolve()).replace("'", "'\\''")) for path in order), encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listed), "-map", "0:v:0", "-c", "copy", str(joined)],
                       check=True, capture_output=True, stdin=subprocess.DEVNULL)
        found, at = first_pictures(joined, 10.0), 0
        for path in order:
            wanted = first_pictures(path, 0.3)
            while wanted and found[at:at + len(wanted)] != wanted and at < len(found):
                at += 1
            if not wanted or at >= len(found):
                return False
            at += len(wanted)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        listed.unlink(missing_ok=True)
        joined.unlink(missing_ok=True)


def damaged_chunks(entries: list[dict], work_dir: Path) -> list[Path]:
    """Finished chunks that are missing, unreadable, or not the size they had when they were finished.

    One failed look is not enough to throw work away: the folder itself may be out of order for a moment."""

    def sound(path: Path, size: int) -> bool:
        for wait in (*IO_WAITS, None):
            try:
                if path.stat().st_size != size:
                    return False
                if verify_segment_ok(path):
                    return True
            except FileNotFoundError:
                return False
            except OSError:
                pass
            if wait is not None:
                time.sleep(wait)
        return False

    return [path for e in entries if not sound(path := work_dir / e["seg_file"], int(e["size"]))]


def check_joined(joined: Path, expected: int) -> None:
    """Raise unless the joined film holds every picture its chunks held before they were joined.

    ffmpeg's joiner reports success even when a chunk is missing or cut short, and the watcher may
    delete the original right after: an incomplete film must never be delivered."""
    found = count_pictures(joined)
    if found == 0 or found != expected:
        raise RuntimeError(f"the joined film holds {found} of {expected} pictures")


def deliver_smaller(src: Path, made: Path, dst: Path) -> Path:
    """Put the result in place and return where it is.

    If it did not become smaller than the source, the source's own picture is delivered: in the container
    asked for when that is no larger, and otherwise exactly as it was, in its own container."""
    if made.stat().st_size >= src.stat().st_size:
        original = made.with_name(f"original{dst.suffix}")
        if src.suffix.lower() == dst.suffix.lower():
            return delivery.keep_source(src, dst)
        copied = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(original)],
                                capture_output=True, check=False).returncode == 0
        if not copied or original.stat().st_size > src.stat().st_size or count_pictures(original) != count_pictures(src):
            return delivery.keep_source(src, dst)
        made = original
    os.replace(made, dst)
    return dst


def sound_path(work_dir: Path, audio_br: str) -> Path:
    """The bitrate is in the name: after a change of it a paused film gets new sound, and keeps its finished parts."""
    return work_dir / f"preview_sound_{audio_br}.m4a"


def preview_sound(src: Path, work_dir: Path, audio_br: str) -> Path | None:
    """The sound for the preview, encoded once. None when the film is silent.

    Up to 8.3.1 all of it was encoded again after every chunk: 28 s each time half way through a 24-minute film."""
    made = sound_path(work_dir, audio_br)
    if not made.exists():
        part = work_dir / "preview_sound.part.m4a"
        done = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-map", "0:a:0", "-vn", "-af", "aresample=async=1:first_pts=0",
                               "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", audio_br, str(part)], stdin=subprocess.DEVNULL, capture_output=True, check=False)
        if done.returncode != 0:
            part.unlink(missing_ok=True)
            return None
        part.replace(made)
    return made


def update_live_preview(completed: list[dict], work_dir: Path, dst: Path, src: Path, audio_br: str = "48k", tag: tuple[str, ...] = ()) -> Path | None:
    """Losslessly join the finished chunks into <dst_stem>_preview.mp4 so the user can watch progress live."""
    ready: list[dict] = []
    for entry in sorted(completed, key=lambda c: int(c["idx"])):
        sp = work_dir / entry["seg_file"]
        if int(entry["idx"]) != len(ready) or not sp.exists() or sp.stat().st_size <= 256:
            break  # the preview is the unbroken beginning: a gap would shift the sound
        ready.append(entry)
    if not ready:
        return None
    preview_path = dst.parent / f"{dst.stem}_preview.mp4"
    tmp_path = work_dir / "live_preview_tmp.mp4"
    list_file = work_dir / "preview_concat.txt"
    try:
        write_concat_list(list_file, ready, work_dir)
        length = sum(float(e["duration"]) for e in ready)
        sound = preview_sound(src, work_dir, audio_br or "48k")
        join_chunks(list_file, sound or src, tmp_path, ["-c:a", "copy"] if sound else ["-an"],
                    ["-t", f"{length:.3f}", *tag, "-movflags", "+faststart"])
        os.replace(str(tmp_path), str(preview_path))
        return preview_path
    except (OSError, subprocess.CalledProcessError):
        # Never abort encoding if a player (e.g. VLC on Windows) holds a lock on the preview file
        return preview_path if preview_path.exists() else None


def compress_chunked_resumable(src: Path, dst: Path, *args: object, mode: str = "auto", dash: LiveDashboard, **options: object) -> tuple[int, int]:
    """Compress one film. Returns its size before and after.

    `mode` is who may work: "auto", "both", "gpu" or "cpu". If nobody is left who can go on in the format the film was begun in,
    the engine itself begins it again: chunks of two formats cannot be joined."""
    began = time.monotonic()
    try:
        return _compress(src, dst, *args, mode=mode, dash=dash, began=began, **options)
    except GpuFailed as exc:
        dash.update(status=f"Starting again with the engine alone: {str(exc)[:80]}")
        return _compress(src, dst, *args, mode="cpu", dash=dash, began=began, **options)


def codec_name(codec: str) -> str:
    return gpu.LABELS.get(codec, codec.upper() or "unknown")


def film_facts(label: str, src: Path, codec: str, width: int, height: int, fps: float, duration: float) -> tuple[str, ...]:
    """The name of a film and its columns on the live screen."""
    return label, ui.fmt_picture((width, height)), f"{fps:.4g}", codec_name(codec), fmt_time(duration), fmt_size(src.stat().st_size)


def _compress(
    src: Path,
    dst: Path,
    v8: bool,
    preset: int | None,
    crf: int,
    audio_br: str,
    no_denoise: bool,
    *,
    mode: str,
    dash: LiveDashboard,
    res_mon: ResourceMonitor,
    display_label: str,
    began: float,
    resume: bool = False,
    source_url: str = "",
    video_id: str = "",
    workers: int = 0,
    v9: bool = False,
    v10: bool = False,
    drop: bool = False,
    fast: bool = False,
    shift: int | None = 0,
    preview: bool = True,
) -> tuple[int, int]:
    """`shift`: how much stronger than usual to compress. None: `crf` is the exact strength."""
    drop = drop and v9
    fast = fast and (v9 or v10)
    own_effort = preset is None  # the user did not ask for another
    if preset is None:
        preset = preset_of({"v9": v9, "v10": v10, "fast": fast})
    duration = probe_duration(src)
    work_dir = dst.parent / f".mp_work_{sanitize_disk_name(src.stem)}"
    work_dir.mkdir(parents=True, exist_ok=True)
    src_codec, src_bps, src_w, src_h, src_fps = probe_source_codec_and_bitrate(src, duration)
    engine = 9 if v9 else 10 if v10 else 8 if v8 else 7
    dash.update(engine=f"Engine {engine}, {ENGINES[f'v{engine}'][0].lower()}, {'fast, ' if fast else ''}{dst.suffix}", shared_by=f"Who does the work: {PROCESSORS[mode][0].lower()}",
                film=film_facts(display_label, src, src_codec, src_w, src_h, src_fps, duration),
                **dict.fromkeys(("time_info", "used", "eta", "ready_at", "pace", "chunk_speed", "out_mb", "end_size", "why", "preview_file"), ""),
                jobs=[], environment=bootstrap.verdict(), keys="Ctrl+C pauses the work; the command `mfpc work` continues it")
    dash.clear_screen()

    def at_work(task: str, pct: float | None = None, gpu_task: str = "") -> None:
        """The table of workers before the film itself is compressed."""
        values = res_mon.snapshot()
        jobs = [ui.Job(PROCESSOR, task, pct=pct, load=values["cpu_pct"])]
        if gpu_task:
            jobs.append(ui.Job(GRAPHICS, gpu_task, load=values["gpu_pct"]))
        dash.update(jobs=jobs, used=ui.fmt_wait(time.monotonic() - began), **values)

    # 1. Who does what
    effective_mode, weak_auto = effective_processor(mode, drop, detect_hardware_info())
    if weak_auto:
        dash.update(step="[3/4] Preparing the encoder", pct=0.0, status=f"Weak device detected ({mode}): GPU disabled so CPU runs alone without waiting")
    else:
        dash.update(step="[3/4] Testing the graphics processor", pct=0.0, status="Two seconds of the film are read by both processors, and every picture is compared")
    pix_fmt = source_pix_fmt(src)
    # (--drop chooses frames on the processor: handing them over and back would gain nothing.)
    share = gpu.share_work(effective_mode, src, duration, src_codec, pix_fmt)

    vf = []
    # A streamed file has lost its camera noise already: cleaning it again only removes real detail.
    noisy = src_bps / max(1.0, src_w * src_h * src_fps) >= NOISY_SOURCE_BPP
    if not no_denoise and (noisy or not (v9 or v10)):
        vf.append("hqdn3d=1.2:1.2:2.5:2.5")
    if v9:
        vf += shrink_filter(src_w, src_h, drop)
    if v8:  # (--drop decides chunk by chunk which frames to drop: plan_gaps)
        vf.append(r"select='not(mod(n\,2))'")
    eff_crf, cap_args, _note = compute_anti_bloat_params(src_codec, src_bps, crf, src_w, src_h, src_fps, v10=v10, v9=v9, drop=drop)
    if fast and v10:
        eff_crf = min(MAX_CRF, eff_crf + FAST_CRF_STEP)
    eff_crf = crf if shift is None else min(MAX_CRF, eff_crf + shift)
    spacing = keyframe_every(src_fps, v9)
    begun = begun_settings(work_dir) if resume else {}
    writers = gpu.Writers(False) if weak_auto else (gpu.Writers.from_settings(begun, share.encoder) if begun else None)
    goal = next((GOALS[name] for name, step in STRENGTH_STEPS.items() if step == shift), None) if v10 and crf == AUTO_CRF else None
    look = focus.Look(*begun["look"]) if begun.get("look") else None  # a film is finished the way it was begun
    size, deep = shown_size(src, src_w, src_h), any(depth in pix_fmt for depth in ("10", "12", "16"))
    prepares = bool(goal or look) and effective_mode != "cpu" and focus.graphics_prepares(work_dir.resolve(), deep)

    def effort(way: focus.Look | None) -> int:
        """A picture made much smaller is written with the engine's full effort: it still takes less time than a large one."""
        if begun.get("effort"):
            return int(begun["effort"])
        return min(preset, SMALL_PRESET) if own_effort and way and min(way.size(*size)) <= SMALL_SIDE else preset

    def engine_args(way: focus.Look) -> list[str]:
        return [*build_video_encoder_args(effort(way), way.crf, v10=v10, fps=src_fps, v9=v9), *cap_args]

    if writers is None and (share.encoder or goal):
        def tell(text: str) -> None:
            dash.update(status=f"Trial on this film: {text}")
            at_work("takes part in the trial", gpu_task="takes part in the trial" if share.encoder or prepares else "")

        with gpu.SizeTrial(src, duration, vf, engine_args(focus.Look(0, eff_crf, 0.0)), spacing, work_dir, tell) as trial:
            if goal and look is None:
                look = trial.smallest(focus.ladder(*size, eff_crf, MAX_CRF), size, src_bps / 8 * goal[0], goal[1], engine_args, prepares, deep)
            if share.encoder:
                writers = gpu.choose_writers(mode, share.encoder, trial.try_out)
    writers = writers or gpu.Writers(False)
    if look:
        eff_crf = look.crf
    prepares = prepares and bool(look and look.soft)
    kernel = focus.write_kernel(work_dir, size, look.size(*size), look.soft) if prepares else ""
    encoder = share.encoder if writers.gpu else None
    together = writers.gpu and writers.processor
    mate = gpu.MATES[encoder.codec] if encoder and writers.mate else None
    made_codec = encoder.codec if encoder else "av1"
    # Apple wants "hvc1", which promises one description for the whole film; parts of two writers each carry their own.
    video_tag = ("-tag:v", "hev1" if together else "hvc1") if made_codec == "hevc" and dst.suffix.lower() == ".mp4" else ()
    if weak_auto:
        why = f"Weak device detected ({mode}): GPU disabled so CPU runs alone without waiting"
    else:
        why = "" if encoder or mode == "cpu" or drop or not (share.encoder or share.reader) else gpu.why_not(share.encoder, duration, writers.fit)
    if encoder and writers.fit and not writers.fit.good:
        why = f"Parts by the graphics processor look clearly worse here ({writers.fit.loss_db:.1f} decibels). Speed: Fast, in Settings, loses much less"

    # 2. Pre-index both persistent queues on disk and load into RAM
    def scanned(sec: float) -> None:
        at_work("finds the scenes", min(100.0, sec / max(0.001, duration) * 100.0), "reads the source" if share.reader else "")

    dash.update(step="[3/4] Finding the scenes", status="Every scene will begin with a full picture, so that a player can jump to it", why=why)
    work_q, comp_q, wq_path, cq_path = build_or_load_queues(
        src, dst, work_dir, duration, resume,
        settings={"v8": v8, "v9": ("gaps" if drop else "small") if v9 else False, "v10": v10, "preset": preset, "crf": crf, "no_denoise": no_denoise,
                  "source": source_mark(src), **({"fast": True} if fast else {}), **({"shift": shift} if shift != 0 else {}), **({"look": list(look), "effort": effort(look)} if look else {}), **writers.as_settings(encoder)},
        reader=(gpu.reader_args(share.reader), gpu.reader_filter(pix_fmt)) if share.reader else None, on_progress=scanned,
        small=work_dir / focus.SMALL_FILM if look and look.soft else None)
    total_segs = len(work_q["items"])
    done_map: dict[int, dict] = {int(c["idx"]): c for c in comp_q["completed"]}
    pending_items = [it for it in work_q["items"] if it["status"] != "done"]
    start_sec_offset = sum(float(c["duration"]) for c in done_map.values())

    # 3. The workers, and the ffmpeg command of a chunk
    hw_info = detect_hardware_info()
    n_cpu = max(1, min(recommended_workers(hw_info, requested=workers), len(pending_items))) if writers.processor else 0
    lp_per_worker = max(1, int(hw_info["logical_cores"]) // n_cpu) if n_cpu > 1 else 0
    described = gpu.SELF_DESCRIBED if together and made_codec != "av1" else ()
    write_args = {"cpu": [*gpu.encoder_args(mate, writers.mate_quality, spacing), *described] if mate
                  else [*build_video_encoder_args(effort(look), eff_crf, lp_threads=lp_per_worker, v10=v10, fps=src_fps, v9=v9), *cap_args]}
    if encoder:
        write_args["gpu"] = [*gpu.encoder_args(encoder, writers.quality, spacing), *described]
    if drop:
        for item in work_q["items"]:
            item["filters"] = vf

    reader = share.reader

    def prepared(item: dict, upload: str, by_graphics: bool) -> tuple[list[str], list[str], list[str]]:
        """What a chunk of a film with a `look` needs: options before the input, a second input, and the filters."""
        maps = work_dir / f"maps_{int(item['idx']):05d}.mkv"
        if look.soft and not maps.exists():
            small = work_dir / focus.SMALL_FILM
            focus.write_maps(chunk_input_args(item, small if small.exists() else src.resolve()), maps, float(item["duration"]))
        softened = look.soft and maps.exists()
        by_graphics = by_graphics and softened
        graph = focus.filters("[0:v:0]", "[1:v:0]" if softened else "", size, look.size(*size), look.soft, kernel if by_graphics else "", deep,
                              ",".join([*([gpu.reader_filter(pix_fmt)] if reader else []), *vf]))
        return ([*focus.DEVICE] if by_graphics else [], ["-i", str(maps.resolve())] if softened else [],
                ["-filter_complex", f"{graph};[film]{upload}[made]" if upload else graph, "-map", "[made]" if upload else "[film]"])

    def chunk_command(item: dict, kind: str) -> list[str]:
        writer = encoder if kind == "gpu" else None
        before = [*(writer.device if writer else ()), *(gpu.reader_args(reader) if reader else ())]
        if look:
            device, maps, chosen = prepared(item, writer.upload if writer else "", prepares and not (writer and writer.device))
            return ["ffmpeg", "-y", *before, *device, *chunk_input_args(item, src.resolve()), *maps, *chosen, "-an", "-sn",
                    *write_args[kind], *keyframe_args(item, v9), str(work_dir.resolve() / item["seg_file"])]
        if drop:
            chosen = plan_gaps(item, src, work_dir)
        else:
            chain = [*([gpu.reader_filter(pix_fmt)] if reader else []), *vf, *([writer.upload] if writer and writer.upload else [])]
            chosen = [*(["-vf", ",".join(chain)] if chain else []), *(["-fps_mode", "vfr"] if v8 else [])]
        return ["ffmpeg", "-y", *before, *chunk_input_args(item, src), "-map", "0:v:0", "-an", "-sn",
                *chosen, *write_args[kind], *keyframe_args(item, v9), str(work_dir / item["seg_file"])]

    # 4. Encode: every worker takes the next chunk that nobody has taken
    task_q: queue.Queue = queue.Queue()
    for item in pending_items:
        task_q.put(item)
    state_lock, preview_lock = threading.Lock(), threading.Lock()
    stop = threading.Event()
    errors: list[BaseException] = []
    states: list[dict] = [{"kind": kind, "on": True, "item": None, "proc": None, "sec": 0.0, "bytes": 0, "began": 0.0, "moved": 0.0}
                          for kind in [*(["gpu"] if encoder else []), *["cpu"] * n_cpu]]
    proved = not together  # that parts of both writers fit together
    usage = comp_q.setdefault("usage", {"cpu": [0.0, 0.0], "gpu": [0.0, 0.0]})  # load x seconds, seconds
    spent_before = float(comp_q.get("spent", 0.0))  # seconds of earlier sittings
    preview_name, sound = f"{dst.stem}_preview.mp4", sound_path(work_dir, audio_br)

    def record_job() -> None:
        upsert_job({
            "src": str(src), "dst": str(dst), "work_dir": str(work_dir),
            "work_queue": str(wq_path), "completed_queue": str(cq_path),
            "v8": v8, "v9": v9, "v10": v10, "drop": drop, "fast": fast, "preset": preset, "crf": crf, "shift": shift, "audio": audio_br,
            "no_denoise": no_denoise, "device": mode,
            "display_label": display_label, "source_url": source_url, "video_id": video_id,
            "last_seg": len(done_map), "total_segs": total_segs,
        })

    def make_chunk(item: dict, state: dict) -> None:
        """Encode one chunk; whatever the graphics processor fails at is done again without it."""
        nonlocal reader, prepares
        path = work_dir / item["seg_file"]
        item["by"] = state["kind"]
        counts: list[int] = []
        while True:
            read_by, prepared_by = reader, prepares
            try:
                encode_chunk(chunk_command(item, state["kind"]), state, stop, state_lock, work_dir if look else None)
                if not path.exists() or path.stat().st_size == 0:
                    raise EncodeFailed("ffmpeg wrote nothing")
                counts.append(count_pictures(path))
                check_pictures(counts, pictures_wanted(item, v8))
                (work_dir / f"maps_{int(item['idx']):05d}.mkv").unlink(missing_ok=True)
                return
            except EncodeFailed as exc:
                # Ctrl+C reaches ffmpeg a moment before it reaches this program.
                if stop.wait(1.0):
                    raise Stopped from exc
                if read_by:
                    reader = None
                    dash.update(why="The graphics processor stopped reading: the processor took over")
                elif prepared_by:
                    prepares = False
                    dash.update(why="The graphics processor stopped preparing the pictures: the processor took over")
                elif isinstance(exc, PicturesMissing) and len(counts) < CHUNK_TRIES:
                    dash.update(status=f"Part {int(item['idx']) + 1} is made again: {exc}")
                elif state["kind"] == "gpu" and together:  # every finished part is kept
                    state["kind"] = item["by"] = "cpu"
                    counts.clear()
                    dash.update(why="The graphics processor stopped writing: the processor writes the rest")
                elif (state["kind"] == "gpu" or mate) and shutil.disk_usage(work_dir).free > DISK_FULL:
                    raise GpuFailed(str(exc)) from exc
                else:  # also when the disk is full: beginning again would throw the finished parts away for nothing
                    if isinstance(exc, PicturesMissing):
                        wq_path.unlink(missing_ok=True)  # perhaps the plan itself was made from half a reading
                    raise

    def pace(kind: str) -> float:
        """Seconds of film that one worker of this kind writes in a second, from the finished parts."""
        made = [c for c in done_map.values() if c.get("by") == kind and c.get("took")]
        return sum(c["duration"] for c in made) / sum(c["took"] for c in made) if made else 0.0

    def take(state: dict) -> dict | None:
        """The next part for this worker. None: there is none, or the other one will be done with all of them sooner."""
        with state_lock:
            other = "gpu" if state["kind"] == "cpu" else "cpu"
            waiting = list(task_q.queue)
            if waiting and any(s["on"] and s["kind"] == other for s in states) and gpu.better_left(
                    sum(float(i["duration"]) for i in waiting), float(waiting[0]["duration"]), pace(state["kind"]), pace(other)):
                state["on"] = False
                return None
            try:
                return task_q.get_nowait()
            except queue.Empty:
                state["on"] = False
                return None

    def prove_fit() -> None:
        """As soon as both writers have finished a part: can they stand in one film? Better known now than at the end."""
        nonlocal proved
        with state_lock:
            by = {c.get("by"): work_dir / c["seg_file"] for c in done_map.values()}
            if proved or not {"cpu", "gpu"} <= by.keys():
                return
            proved = True
        if not fit_together(by["cpu"], by["gpu"], work_dir):
            raise GpuFailed("the parts of the two writers do not fit together")

    def run_worker(state: dict) -> None:
        while not stop.is_set() and (item := take(state)) is not None:
            idx = int(item["idx"])
            try:
                with state_lock:
                    item["status"] = "in_progress"
                    write_json_atomic(wq_path, work_q)
                    record_job()
                    started = time.monotonic()
                    state.update(item=item, sec=0.0, bytes=0, began=started, moved=started)
                make_chunk(item, state)
                with state_lock:
                    state["item"] = None
                    done_map[idx] = {"idx": idx, "start": float(item["start"]), "duration": float(item["duration"]), "seg_file": item["seg_file"],
                                     "size": (work_dir / item["seg_file"]).stat().st_size, "verified": True, "by": item["by"],
                                     "took": round(time.monotonic() - started, 2)}
                    item["status"] = "done"
                    comp_q["completed"] = [done_map[k] for k in sorted(done_map)]
                    comp_q["spent"] = round(spent_before + time.monotonic() - began, 1)
                    write_json_atomic(cq_path, comp_q)
                    write_json_atomic(wq_path, work_q)
                    record_job()
                    finished = list(comp_q["completed"])
                prove_fit()
                if preview and preview_lock.acquire(blocking=False):  # another worker is at it: the next one will include this chunk
                    try:
                        update_live_preview(finished, work_dir, dst, src, audio_br=audio_br, tag=video_tag)
                    finally:
                        preview_lock.release()
            except Stopped:
                return
            except BaseException as exc:
                errors.append(exc)
                stop.set()
                return
            finally:
                state["item"] = None

    t_start = last_look = time.monotonic()
    made_name = codec_name(made_codec)

    def show() -> None:
        nonlocal last_look
        values = res_mon.snapshot(tuple(s["proc"].pid for s in states if s["proc"] is not None))
        now = time.monotonic()
        for kind in ("cpu", "gpu"):
            if values[f"{kind}_pct"] is not None:
                usage[kind][0] += values[f"{kind}_pct"] * (now - last_look)
                usage[kind][1] += now - last_look
        last_look = now
        with state_lock:
            busy = [(s, s["item"]) for s in states]
            done_sec = sum(float(c["duration"]) for c in done_map.values())
            done_bytes = sum(int(c.get("size", 0)) for c in done_map.values())
            made_by = {kind: sum(c.get("by", "cpu") == kind for c in done_map.values()) for kind in ("cpu", "gpu")}
        jobs, current, size = [], 0.0, done_bytes
        several = sum(s["kind"] == "cpu" for s in states) > 1
        for number, (state, item) in enumerate(busy, start=1):
            kind = state["kind"]
            who = GRAPHICS if kind == "gpu" else f"{PROCESSOR}, worker {number}" if several else PROCESSOR
            task = f"{'reads and writes' if reader else 'writes'} {made_name}" if kind == "gpu" else f"{'writes' if reader else 'reads and writes'} {made_name}"
            # (The load is that of the whole processor: it stands once.)
            load = values[f"{kind}_pct"] if not any(j.load is not None and j.who.startswith(GRAPHICS if kind == "gpu" else PROCESSOR) for j in jobs) else None
            if item is None:
                jobs.append(ui.Job(who, "is done" if not state["on"] else "takes the next part", load=load, done=str(made_by[kind])))
                continue
            length = max(0.001, float(item["duration"]))
            sec = min(length, state["sec"])
            current += sec
            size += state["bytes"]
            left = (length - sec) / sec * (now - state["began"]) if sec > 0.25 else -1.0
            jobs.append(ui.Job(who, task, f"{int(item['idx']) + 1} of {total_segs}", sec / length * 100.0, ui.fmt_wait(left) if left >= 0 else "measuring...",
                               load, str(made_by[kind])))
        if not encoder and (share.role != "none found" or prepares):
            rests = share.role if reader or not share.reader else "rests"
            jobs.append(ui.Job(GRAPHICS, f"{'reads, and ' if reader else ''}makes every picture ready" if prepares else rests, load=values["gpu_pct"]))
        elif encoder and not any(s["kind"] == "cpu" for s in states):
            jobs.insert(0, ui.Job(PROCESSOR, "prepares the pictures", load=values["cpu_pct"]))
        at = min(duration, done_sec + current)
        made = at - start_sec_offset
        speed = made / max(0.001, now - t_start) if made > 0.25 else 0.0
        wait = (duration - at) / speed if speed > 0 else -1.0
        # The first parts say little about the rest of the film: no forecast before a tenth is done.
        whole = done_bytes / done_sec * duration if done_sec > duration / 10 else 0
        if whole and sound.exists():
            whole += sound.stat().st_size
        before = src.stat().st_size
        dash.update(
            step="[3/4] Compressing the parts of the film", pct=min(99.5, at / max(0.001, duration) * 100.0), jobs=jobs,
            time_info=f"{fmt_time(at)} of {fmt_time(duration)}", used=ui.fmt_wait(spent_before + now - began), eta=ui.fmt_wait(wait),
            ready_at=time.strftime("%H:%M", time.localtime(time.time() + wait)) if wait >= 0 else "",
            pace=ui.fmt_speed(speed), out_mb="" if size < 1e5 else fmt_size(size),
            end_size=f"{fmt_size(whole)}, {(before - whole) / before * 100:.1f}% smaller" if whole else "",
            preview_file="switched off in Settings" if not preview else f"{preview_name} shows the finished beginning" if done_map else "can be watched after the first part",
            status="Both processors take the next part that nobody has taken yet" if together else f"{len(done_map)} of {total_segs} parts are finished", **values)

    threads = [threading.Thread(target=run_worker, args=(s,), daemon=True) for s in states]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            show()
            if encoder or reader or prepares:
                for s in states:
                    if s["proc"] is not None and (reader or prepares or s["kind"] == "gpu") and time.monotonic() - s["moved"] > gpu.STALL_SEC:
                        s["proc"].kill()  # the worker sees a failed chunk and goes on without the graphics processor
            time.sleep(0.5)
    except KeyboardInterrupt:
        stop.set()
        with state_lock:
            running = [s["proc"] for s in states if s["proc"] is not None]
        for proc in running:
            proc.terminate()
        for t in threads:
            t.join(timeout=5.0)
        raise
    if not errors and len(done_map) != total_segs:
        errors.append(RuntimeError(f"only {len(done_map)} of {total_segs} parts were made"))
    if errors:
        if isinstance(errors[0], GpuFailed):
            raise errors[0]
        dash.close()
        print(f"\n[ERROR] {errors[0]}", file=sys.stderr)
        print("        The original is untouched, and the finished parts are kept: the same command continues.", file=sys.stderr)
        sys.exit(1)

    # 3. Assemble final video strictly from completed_queue.json sorted by idx
    ordered_completed = sorted(comp_q["completed"], key=lambda c: int(c["idx"]))
    list_file = work_dir / "concat.txt"
    write_concat_list(list_file, ordered_completed, work_dir)

    dash.update(step="[4/4] Joining the parts and writing the sound", pct=99.5, jobs=[], eta="", ready_at="", status="Every picture is counted before the film is handed over")
    starts = work_q.get("scenes") or []
    first = float(work_q["items"][0]["start"])
    if dst.suffix.lower() == ".mp4":
        audio_args = ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", audio_br or "32k"]
        container_args = ["-movflags", "+faststart"]
    else:
        audio_args, container_args = ["-c:a", "libopus", "-b:a", audio_br or "32k"], []
    # Built next to the chunks and moved at the end: the results folder never holds half a file.
    joined = work_dir / f"joined{dst.suffix}"
    tags = {"description": scenes.encode_scene_index(starts)} if starts else {}
    missing = all_gaps(work_q["items"], work_dir) if drop else None
    if missing is not None:
        tags["comment"] = gaps.encode_gaps(gaps.Gaps(src_w, src_h, source_rate(src), missing))
    try:
        broken = damaged_chunks(ordered_completed, work_dir)
        if broken:
            for path in broken:
                path.unlink(missing_ok=True)  # only these are made again
            raise RuntimeError(f"{len(broken)} finished chunk(s) were damaged on the disk")
        expected = sum(count_pictures(work_dir / e["seg_file"]) for e in ordered_completed)
        join_chunks(list_file, src, joined, audio_args, [*video_tag, *container_args], lead=first, tags=tags)
        check_joined(joined, expected)
        delivery.check_whole(src, joined)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        joined.unlink(missing_ok=True)
        reason = exc
        if isinstance(exc, subprocess.CalledProcessError):
            lines = (exc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            reason = lines[-1] if lines else "ffmpeg failed"
        dash.close()
        print(f"\n[ERROR] The film was not delivered: {reason}.", file=sys.stderr)
        print("        The original is untouched. Run the same command again: the finished chunks are kept.", file=sys.stderr)
        sys.exit(1)
    final = deliver_smaller(src, joined, dst)
    preview_file = dst.parent / f"{dst.stem}_preview.mp4"
    if preview_file.exists():
        try:
            preview_file.unlink()
        except Exception:
            pass
    shutil.rmtree(work_dir, ignore_errors=True)
    remove_job(src, dst)

    new_codec, _bps, new_w, new_h, _fps = probe_source_codec_and_bitrate(final, duration)
    average = {kind: total / seconds if seconds else None for kind, (total, seconds) in usage.items()}

    def work_of(kind: str, who: str, idle_task: str) -> ui.Work:
        parts = [c for c in ordered_completed if c.get("by", "cpu") == kind]
        busy = sum(c.get("took", 0.0) for c in (parts or (ordered_completed if idle_task != "rested" else [])))
        task = f"{'read and ' if kind == 'gpu' and share.reader else ''}wrote {made_name}" if parts else idle_task
        return ui.Work(who, task, busy, sum(c["duration"] for c in parts), len(parts), average[kind])

    work = [work_of("cpu", PROCESSOR, "prepared the pictures")]
    if share.role != "none found" or prepares:
        did = [*(["read the source"] if share.reader else []), *(["made every picture ready"] if prepares else [])]
        work.append(work_of("gpu", GRAPHICS, " and ".join(did) or "rested"))
    dash.report = ui.Report((src_w, src_h), codec_name(src_codec), (new_w, new_h), codec_name(new_codec),
                            spent_before + time.monotonic() - began, duration, tuple(work))
    return src.stat().st_size, final.stat().st_size


# --- URL download planning: quality that fits the disk, JS runtime, error kinds ---

# yt-dlp writes the video and audio streams, then the merged file, before it deletes
# the streams: about twice the estimated size is on disk at the peak.
MERGE_PEAK_FACTOR = 2.1
DISK_HEADROOM_BYTES = 512 * 1024 * 1024
# Tried from the best down; None means no height limit.
HEIGHT_STEPS: tuple[int | None, ...] = (None, 2160, 1440, 1080, 720, 480, 360)
_DISK_FULL_MARKERS = (
    "no space left on device",
    "errno 28",
    "winerror 112",
    "not enough space on the disk",
)


def youtube_format_spec(max_height: int | None) -> str:
    """yt-dlp format string for the best video+audio at or below max_height."""
    if max_height is None:
        return "bestvideo+bestaudio/best"
    return f"bestvideo[height<={max_height}]+bestaudio/best[height<={max_height}]"


def required_disk_bytes(estimated_bytes: int) -> int:
    """Free bytes a download of estimated_bytes needs, merge peak and headroom included."""
    return int(estimated_bytes * MERGE_PEAK_FACTOR) + DISK_HEADROOM_BYTES


def is_disk_full_error(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in _DISK_FULL_MARKERS)


def estimated_download_bytes(info: dict) -> int:
    """Sum of the selected formats' sizes as yt-dlp reports them (0 when unknown)."""
    parts = info.get("requested_formats") or [info]
    total = 0
    for part in parts:
        size = part.get("filesize") or part.get("filesize_approx") or 0
        try:
            total += int(size)
        except (TypeError, ValueError):
            continue
    return total


def pick_height_for_disk(sizes: list[tuple[int | None, int]], free_bytes: int) -> tuple[int | None, int, bool]:
    """Choose the best (max_height, size) whose download fits free_bytes.

    `sizes` is ordered best first; a size of 0 means unknown and is accepted, since
    nothing better can be known before the download starts. Returns the choice and
    whether it fits; when nothing fits, the smallest known option is returned with
    fits=False so the caller can refuse before filling the disk.
    """
    for height, size in sizes:
        if size <= 0 or required_disk_bytes(size) <= free_bytes:
            return height, size, True
    if not sizes:
        return None, 0, True
    height, size = min(sizes, key=lambda item: item[1])
    return height, size, False


def available_js_runtimes() -> dict[str, dict]:
    """JS runtimes yt-dlp may use for YouTube's challenges (deno first, then node)."""
    runtimes: dict[str, dict] = {}
    for name in ("deno", "node"):
        if shutil.which(name):
            runtimes[name] = {}
    return runtimes


def downloaded_file_from_info(info: dict | None) -> Path | None:
    """The final file yt-dlp reports for a finished download, if it exists."""
    if not isinstance(info, dict):
        return None
    candidates = [d.get("filepath") for d in (info.get("requested_downloads") or [])]
    candidates.append(info.get("filepath"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and Path(candidate).stat().st_size > 0:
            return Path(candidate)
    return None


def _keep_partial_or_discard(in_dir: Path) -> bool:
    """After a failed download keep partial files so the next run resumes them;
    remove the folder only when it holds nothing. Returns whether anything was kept."""
    try:
        if any(p.is_file() and p.stat().st_size > 0 for p in in_dir.iterdir()):
            return True
    except OSError:
        return False
    shutil.rmtree(in_dir, ignore_errors=True)
    return False


def plan_youtube_quality(yt_dlp_mod, raw_info: dict, base_opts: dict, free_bytes: int, highest: int = 0) -> tuple[int | None, int, bool]:
    """Estimate each height step's size from the already fetched info; pick what fits. `highest`: nothing above it (0 = no limit)."""
    import copy

    sizes: list[tuple[int | None, int]] = []
    seen: set[str] = set()
    for height in (h for h in HEIGHT_STEPS if not highest or (h and h <= highest)):
        try:
            with yt_dlp_mod.YoutubeDL({**base_opts, "format": youtube_format_spec(height)}) as ydl:
                chosen = ydl.process_ie_result(copy.deepcopy(raw_info), download=False)
        except Exception:
            continue
        key = str(chosen.get("format_id") or "")
        if key in seen:
            continue  # same streams as a higher step: nothing new to compare
        seen.add(key)
        sizes.append((height, estimated_download_bytes(chosen)))
    return pick_height_for_disk(sizes, free_bytes)


def _download_url_resumable(
    url: str,
    dest_path: Path,
    dash: LiveDashboard,
    res_mon: ResourceMonitor | None = None,
    step_label: str = "[2/4] Downloading",
    status_label: str = "Downloading (resumable HTTP Range)...",
    expected_size: int = 0,
    max_retries: int = 8,
    extra_headers: dict[str, str] | None = None,
) -> bool:
    """Download URL to dest_path using a .part file + HTTP Range resume on any disconnect."""
    import urllib.error
    import urllib.request

    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    if dest_path.exists() and expected_size > 0 and dest_path.stat().st_size >= expected_size:
        return True

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "*/*",
    }
    if extra_headers:
        base_headers.update(extra_headers)

    for attempt in range(1, max_retries + 1):
        existing = part_path.stat().st_size if part_path.exists() else 0
        if expected_size > 0 and existing >= expected_size:
            os.replace(str(part_path), str(dest_path))
            return True
        headers = dict(base_headers)
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        start_ts = time.time()
        session_bytes = 0
        last_ui_ts = 0.0
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                status_code = getattr(resp, "status", 200)
                if status_code == 206:
                    mode = "ab"
                    cr = resp.headers.get("Content-Range") or ""
                    total = float(expected_size)
                    if "/" in cr and cr.rsplit("/", 1)[1].strip().isdigit():
                        total = float(cr.rsplit("/", 1)[1].strip())
                    elif total <= 0:
                        cl = float(resp.headers.get("Content-Length") or 0.0)
                        total = float(existing) + cl
                    done = float(existing)
                else:
                    # Server ignored Range and sent full stream from byte 0
                    mode = "wb"
                    done = 0.0
                    total = float(resp.headers.get("Content-Length") or expected_size or 0.0)

                with open(part_path, mode) as fh:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        fh.write(chunk)
                        n = len(chunk)
                        done += n
                        session_bytes += n
                        now = time.time()
                        if (now - last_ui_ts) >= 0.4 or (total > 0 and done >= total):
                            last_ui_ts = now
                            elapsed = max(0.1, now - start_ts)
                            speed = session_bytes / elapsed
                            eta = ((total - done) / speed) if (total > done and speed > 1.0) else -1.0
                            pct = (done / total * 100.0) if total > 0 else 0.0
                            load = res_mon.snapshot() if res_mon is not None else {}
                            spd_txt = f"{speed / 1e6:.2f} MB per second"
                            dash.update(
                                step=step_label,
                                pct=pct,
                                time_info=f"{done / 1e6:.1f} of {total / 1e6:.1f} MB" if total > 0 else f"{done / 1e6:.1f} MB",
                                eta=ui.fmt_wait(eta),
                                chunk_speed=spd_txt,
                                out_mb=f"{done/1e6:.2f} MB",
                                **load,
                                status=status_label,
                            )
            final_sz = part_path.stat().st_size if part_path.exists() else 0
            if total > 0 and final_sz < int(total):
                raise IOError(f"Incomplete chunk: {final_sz} / {int(total)}")
            if final_sz > 0:
                os.replace(str(part_path), str(dest_path))
                return True
        except KeyboardInterrupt:
            # Keep .part intact so next run resumes from exact byte!
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part_path.exists() and part_path.stat().st_size > 0:
                os.replace(str(part_path), str(dest_path))
                return True
            if attempt < max_retries:
                wait_s = min(10, 2 * attempt)
                kept = (part_path.stat().st_size / 1e6) if part_path.exists() else 0.0
                dash.update(status=f"HTTP {exc.code} — keeping {kept:.1f} MB & resuming ({attempt+1}/{max_retries}) in {wait_s}s...")
                time.sleep(wait_s)
        except Exception:
            if attempt < max_retries:
                wait_s = min(10, 2 * attempt)
                kept = (part_path.stat().st_size / 1e6) if part_path.exists() else 0.0
                dash.update(status=f"Disconnected — keeping {kept:.1f} MB & resuming ({attempt+1}/{max_retries}) in {wait_s}s...")
                time.sleep(wait_s)
    return False


def _try_pytubefix_download(
    url: str,
    in_dir: Path,
    disk_label: str,
    dash: LiveDashboard,
    res_mon: ResourceMonitor | None = None,
) -> tuple[Path | None, str]:
    """Independent fallback downloader using pytubefix with live progress, MB, speed, and ETA.

    Returns the file, or None and the reason."""
    try:
        from pytubefix import YouTube
    except Exception:
        return None, "pytubefix is not installed"
    reason = "no usable video was offered"
    start_ts = time.time()
    last_ui_ts = [0.0]

    def on_progress(stream, _chunk, bytes_remaining: int) -> None:
        now = time.time()
        if (now - last_ui_ts[0]) < 0.4 and bytes_remaining > 0:
            return
        last_ui_ts[0] = now
        total = float(getattr(stream, "filesize", 0) or 0.0)
        done = max(0.0, total - float(bytes_remaining))
        elapsed = max(0.1, now - start_ts)
        speed = done / elapsed
        eta = (bytes_remaining / speed) if speed > 1.0 else -1.0
        pct = (done / total * 100.0) if total > 0 else 0.0
        load = res_mon.snapshot() if res_mon is not None else {}
        safe_lbl = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in disk_label)[:28]
        spd_txt = f"{speed / 1e6:.2f} MB per second"
        dash.update(
            step=f"[2/4] Downloading via pytubefix ({safe_lbl})",
            pct=pct,
            time_info=f"{done / 1e6:.1f} of {total / 1e6:.1f} MB" if total > 0 else f"{done / 1e6:.1f} MB",
            eta=ui.fmt_wait(eta),
            chunk_speed=spd_txt,
            out_mb=f"{done/1e6:.2f} MB",
            **load,
            status="Downloading (backup engine pytubefix)...",
        )

    try:
        dash.update(status="Trying backup engine (pytubefix)...")
        yt = YouTube(url, on_progress_callback=on_progress)
        # Prefer best adaptive video + best audio merged via ffmpeg (so 1080p/4K ALWAYS keep sound!).
        highest = settings.load()["download_quality"]

        def best_video(**kind: str):
            offered = yt.streams.filter(adaptive=True, only_video=True, **kind).order_by("resolution").desc()
            return next((s for s in offered if not highest or int(str(s.resolution or "0p").rstrip("p")) <= highest), None)

        v_stream = best_video(file_extension="mp4") or best_video()
        a_stream = (
            yt.streams.filter(adaptive=True, only_audio=True, file_extension="mp4").order_by("abr").desc().first()
            or yt.streams.filter(adaptive=True, only_audio=True).order_by("abr").desc().first()
        )
        safe_lbl = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in disk_label)[:28]
        if v_stream is not None and a_stream is not None:
            v_tmp = in_dir / f"{disk_label}_vtmp.{v_stream.subtype or 'mp4'}"
            a_tmp = in_dir / f"{disk_label}_atmp.{a_stream.subtype or 'm4a'}"
            out_path = in_dir / f"{disk_label}_original.mp4"
            ok_v = _download_url_resumable(
                v_stream.url, v_tmp, dash, res_mon,
                step_label=f"[2/4] Downloading video ({safe_lbl})",
                status_label="Downloading 4K/HD video (resumable .part)...",
                expected_size=int(getattr(v_stream, "filesize", 0) or 0),
                max_retries=8,
            )
            ok_a = ok_v and _download_url_resumable(
                a_stream.url, a_tmp, dash, res_mon,
                step_label=f"[2/4] Downloading audio ({safe_lbl})",
                status_label="Downloading audio track (resumable .part)...",
                expected_size=int(getattr(a_stream, "filesize", 0) or 0),
                max_retries=8,
            )
            if not (ok_v and ok_a):
                return None, "the download stopped before the end"
            if v_tmp.exists() and a_tmp.exists() and v_tmp.stat().st_size > 0 and a_tmp.stat().st_size > 0:
                ensure_local_bin_on_path()
                dash.update(status="Merging 4K/HD video + audio tracks via ffmpeg...")
                m_res = subprocess.run(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-i", str(v_tmp), "-i", str(a_tmp),
                        "-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart", str(out_path),
                    ],
                    capture_output=True, check=False,
                )
                if m_res.returncode != 0 or not out_path.exists() or out_path.stat().st_size < 1024:
                    m_res = subprocess.run(
                        [
                            "ffmpeg", "-y", "-loglevel", "error",
                            "-i", str(v_tmp), "-i", str(a_tmp),
                            "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "128k",
                            "-movflags", "+faststart", str(out_path),
                        ],
                        capture_output=True, check=False,
                    )
                for tp in (v_tmp, a_tmp):
                    try:
                        tp.unlink()
                    except Exception:
                        pass
                if m_res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 1024:
                    return out_path, ""
                out_path.unlink(missing_ok=True)
                lines = m_res.stderr.decode("utf-8", "replace").strip().splitlines()
                reason = f"ffmpeg could not merge picture and sound: {lines[-1] if lines else 'unknown error'}"
        # Safe fallback: progressive stream ONLY (guaranteed muxed video + audio)
        stream = (
            yt.streams.filter(progressive=True, file_extension="mp4").order_by("resolution").desc().first()
            or yt.streams.filter(progressive=True).order_by("resolution").desc().first()
        )
        if stream is None:
            return None, reason
        out_name = f"{disk_label}_original.{stream.subtype or 'mp4'}"
        out_path = in_dir / out_name
        ok_p = _download_url_resumable(
            stream.url, out_path, dash, res_mon,
            step_label=f"[2/4] Downloading ({safe_lbl})",
            status_label="Downloading progressive video+audio (resumable .part)...",
            expected_size=int(getattr(stream, "filesize", 0) or 0),
            max_retries=8,
        )
        if ok_p and out_path.exists() and out_path.stat().st_size > 0:
            return out_path, ""
        return None, "the download stopped before the end"
    except Exception as exc:
        return None, (str(exc).splitlines() or [type(exc).__name__])[0]


def _has_firefox_profiles() -> bool:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(appdata) / "Mozilla" / "Firefox" / "Profiles",
            Path(localappdata) / "Packages",
        ]
        if candidates[0].exists():
            return True
        if candidates[1].exists() and any(candidates[1].glob("Mozilla.Firefox_*")):
            return True
        return False
    return (Path.home() / ".mozilla" / "firefox").exists()


def _is_direct_media_url(url: str) -> bool:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if "youtube.com" in host or "youtu.be" in host:
        return False
    ext = Path(parsed.path or "").suffix.lower()
    return ext in VIDEO_EXTS


def _download_direct_url(
    url: str,
    in_dir: Path,
    disk_label: str,
    display_label: str,
    dash: LiveDashboard,
    res_mon: ResourceMonitor,
    max_retries: int = 8,
) -> Path | None:
    """Stream a direct video URL (.mp4/.mkv/.webm/...) with HTTP Range resume, retries & live progress."""
    from urllib.parse import urlparse
    ext = Path(urlparse(url).path or "").suffix.lower() or ".mp4"
    out_path = in_dir / f"{disk_label}_original{ext}"
    ok = _download_url_resumable(
        url, out_path, dash, res_mon,
        step_label=f"[2/4] Downloading ({display_label})",
        status_label="Direct HTTP download (resumable .part)...",
        max_retries=max_retries,
        # The default browser User-Agent: claiming to be Google's crawler gets an IP
        # blocked on sites that verify crawlers by reverse DNS.
        extra_headers={"Connection": "close"},
    )
    return out_path if (ok and out_path.exists() and out_path.stat().st_size > 0) else None


def download_from_url(
    url: str,
    dash: LiveDashboard,
    res_mon: ResourceMonitor,
    cookies_file: str | None = None,
) -> tuple[Path, Path, str, bool]:
    try:
        import yt_dlp
    except ImportError:
        yt_dlp = None

    # Auto-detect saved cookies.txt inside isolated container if user didn't pass --cookies
    if not cookies_file:
        saved_cookies = Path.home() / ".manifest_pressure" / "cookies.txt"
        if saved_cookies.exists() and saved_cookies.stat().st_size > 0:
            cookies_file = str(saved_cookies)

    url = normalize_url(url)
    dash.update(step="[1/4] Fetching video info...", status="Connecting to URL...", pct=0.0)
    video_id = extract_video_id(url) or "video"
    title = ""
    js_runtimes = available_js_runtimes()
    js_opts: dict = {"js_runtimes": js_runtimes} if js_runtimes else {}
    # A watch link copied from a playlist carries &list=...; download that one video only.
    js_opts["noplaylist"] = True
    raw_info: dict | None = None
    info_opts_used: dict = {}
    if yt_dlp is not None and not _is_direct_media_url(url):
        info_clients = [
            {"quiet": True, "no_warnings": True, "force_ipv4": True, **js_opts},
            {"quiet": True, "no_warnings": True, "force_ipv4": True, **js_opts, "extractor_args": {"youtube": {"player_client": ["tv_simply", "ios", "mweb", "web_embedded"]}}},
        ]
        if cookies_file:
            info_clients.insert(0, {"quiet": True, "no_warnings": True, **js_opts, "cookiefile": cookies_file})
        for opts_i in info_clients:
            try:
                with yt_dlp.YoutubeDL(opts_i) as ydl:
                    # process=False: the formats list without choosing one yet, so the
                    # quality can be planned against free disk space below.
                    info = ydl.extract_info(url, download=False, process=False)
                    # A playlist-style link resolves to a reference to the one video first.
                    if isinstance(info, dict) and info.get("_type") in ("url", "url_transparent") and info.get("url"):
                        info = ydl.extract_info(info["url"], download=False, process=False)
                    if isinstance(info, dict):
                        video_id = str(info.get("id") or video_id)
                        title = str(info.get("title") or "")
                        if info.get("formats"):
                            raw_info, info_opts_used = info, opts_i
                        break
            except Exception:
                continue

    if not title and _is_direct_media_url(url):
        from urllib.parse import urlparse
        title = Path(urlparse(url).path or "").stem or video_id
    disk_label = sanitize_disk_name(title, fallback=video_id)
    display_label = ascii_display(title, fallback=video_id)
    if display_label:
        # The title is known before anything is downloaded; the desktop window shows it
        # while the work goes on, not only "[1/4] Fetching video info...".
        dash.update(title=display_label)

    cached = find_existing_download(disk_label)
    if cached is not None:
        in_dir, existing_file = cached
        load = res_mon.snapshot()
        dash.update(
            step=f"[2/4] Cached input found ({display_label})",
            pct=100.0,
            out_mb=f"{existing_file.stat().st_size/1e6:.2f} MB",
            **load,
            status="Skipping download (reusing local input)",
        )
        return in_dir, existing_file, display_label, True

    in_dir = inputs_root() / disk_label
    in_dir.mkdir(parents=True, exist_ok=True)
    if _is_direct_media_url(url):
        direct_file = _download_direct_url(url, in_dir, disk_label, display_label, dash, res_mon)
        if direct_file is not None:
            return in_dir, direct_file, display_label, False
        kept = _keep_partial_or_discard(in_dir)
        dash.close()
        print(f"\n[ERROR] Direct video download failed (connection interrupted or incomplete): {url}", file=sys.stderr)
        if kept:
            print(f"        The downloaded part is kept in {in_dir}; run the same link again to resume.", file=sys.stderr)
        sys.exit(1)
    out_template = str(in_dir / f"{disk_label}_original.%(ext)s")

    def progress_hook(d: dict) -> None:
        load = res_mon.snapshot()
        if d.get("status") == "downloading":
            downloaded = float(d.get("downloaded_bytes") or 0.0)
            total = float(d.get("total_bytes") or d.get("total_bytes_estimate") or 0.0)
            speed = float(d.get("speed") or 0.0)
            eta = float(d.get("eta") or -1.0)
            pct = (downloaded / total * 100.0) if total > 0 else 0.0
            dash.update(
                step=f"[2/4] Downloading ({display_label})",
                pct=pct,
                time_info=f"{downloaded / 1e6:.1f} of {total / 1e6:.1f} MB" if total > 0 else f"{downloaded / 1e6:.1f} MB",
                eta=ui.fmt_wait(eta),
                chunk_speed=f"{speed / 1e6:.2f} MB per second",
                out_mb=f"{downloaded/1e6:.2f} MB",
                **load,
                status=f"Downloading into {in_dir}",
            )
        elif d.get("status") == "finished":
            dash.update(step=f"[2/4] Downloading ({display_label})", pct=100.0, eta="", **load, status="The download is complete")

    ensure_local_bin_on_path()
    ff_bin = shutil.which("ffmpeg")
    base_opts = {
        "outtmpl": out_template,
        "progress_hooks": [progress_hook],
        "quiet": True, "no_warnings": True, "noprogress": True,
        "retries": 10, "fragment_retries": 10, "file_access_retries": 5,
        "http_chunk_size": 10 * 1024 * 1024, "continuedl": True,
        "force_ipv4": True,
        **js_opts,
    }
    if ff_bin:
        base_opts["ffmpeg_location"] = str(Path(ff_bin).parent)

    # Plan the quality against free disk space BEFORE downloading: the best stream of a
    # long 4K/HDR video is several GB, and running out of space mid-download fails it.
    free_bytes = shutil.disk_usage(in_dir).free
    highest = settings.load()["download_quality"]
    max_height: int | None = highest or None
    if yt_dlp is not None and raw_info is not None:
        dash.update(step="[1/4] Choosing quality for free disk space...", status=f"Free disk: {free_bytes/1e9:.1f} GB")
        max_height, est_bytes, fits = plan_youtube_quality(yt_dlp, raw_info, info_opts_used, free_bytes, highest)
        if not fits:
            _keep_partial_or_discard(in_dir)
            dash.close()
            print("\n[ERROR] Not enough free disk space to download this video.", file=sys.stderr)
            print(f"        Smallest quality needs about {required_disk_bytes(est_bytes)/1e9:.1f} GB free "
                  f"(download {est_bytes/1e9:.1f} GB + merge), but only {free_bytes/1e9:.1f} GB is free on "
                  f"{in_dir.anchor or in_dir}.", file=sys.stderr)
            print("        Free some space and run the same link again.", file=sys.stderr)
            sys.exit(1)
        if max_height is not None:
            dash.update(status=f"Best quality that fits the free disk and Settings: up to {max_height}p (~{est_bytes/1e9:.1f} GB)")
    fmt = youtube_format_spec(max_height)

    attempts = []
    if cookies_file:
        attempts.append(("Saved cookies", {**base_opts, "format": fmt, "merge_output_format": "mp4", "cookiefile": cookies_file}))
    attempts.extend([
        ("Standard IPv4", {**base_opts, "format": fmt, "merge_output_format": "mp4"}),
        ("Alternative client tv/ios/mweb", {**base_opts, "format": fmt, "merge_output_format": "mp4", "extractor_args": {"youtube": {"player_client": ["tv_simply", "ios", "mweb", "web_embedded", "android_sdkless"]}}}),
    ])
    # Chrome and Edge encrypt cookies on Windows with app-bound keys that no other program
    # can read (yt-dlp issue #10927), so those attempts always fail there; Firefox works.
    if os.name != "nt":
        attempts.extend([
            ("Edge cookies", {**base_opts, "format": fmt, "merge_output_format": "mp4", "cookiesfrombrowser": ("edge",)}),
            ("Chrome cookies", {**base_opts, "format": fmt, "merge_output_format": "mp4", "cookiesfrombrowser": ("chrome",)}),
        ])
    if _has_firefox_profiles():
        attempts.append(("Firefox cookies", {**base_opts, "format": fmt, "merge_output_format": "mp4", "cookiesfrombrowser": ("firefox",)}))

    last_err = None
    attempt_errors: list[str] = []
    need_ytdlp_upgrade = False
    disk_full = False
    downloaded: Path | None = None

    def cancel_download() -> None:
        kept = _keep_partial_or_discard(in_dir)
        dash.update(status="Cancelled by user." + (" Partial download kept to resume." if kept else ""))
        dash.close()
        sys.exit(130)

    if yt_dlp is not None:
        for idx, (label, opts) in enumerate(attempts):
            try:
                if idx > 0:
                    dash.update(status=f"Retry {idx}/{len(attempts)-1}: {label}...")
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info_done = ydl.extract_info(url, download=True)
                downloaded = downloaded_file_from_info(info_done)
                last_err = None
                break
            except KeyboardInterrupt:
                cancel_download()
            except Exception as exc:
                last_err = exc
                short_msg = str(exc).splitlines()[0][:140]
                attempt_errors.append(f"  - {label}: {short_msg}")
                if is_disk_full_error(str(exc)):
                    disk_full = True
                    break  # every other engine would fail the same way
                if "unpack" in short_msg.lower() or "403" in short_msg:
                    need_ytdlp_upgrade = True

    # Auto-heal: if yt-dlp hit internal bug ('too many values to unpack') or 403, upgrade yt-dlp and retry once!
    if last_err is not None and not disk_full and need_ytdlp_upgrade and yt_dlp is not None:
        dash.update(status="Updating yt-dlp & retrying automatically...")
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--quiet", "--pre", "yt-dlp"], check=False, timeout=90)
            import importlib
            yt_dlp = importlib.reload(yt_dlp)
            with yt_dlp.YoutubeDL({**base_opts, "format": fmt, "merge_output_format": "mp4", "extractor_args": {"youtube": {"player_client": ["tv_simply", "ios", "mweb", "android_sdkless"]}}}) as ydl:
                downloaded = downloaded_file_from_info(ydl.extract_info(url, download=True))
            last_err = None
        except KeyboardInterrupt:
            cancel_download()
        except Exception as exc:
            attempt_errors.append(f"  - Auto-upgraded yt-dlp retry: {str(exc).splitlines()[0][:140]}")
            disk_full = disk_full or is_disk_full_error(str(exc))

    # Independent second engine: pytubefix (separate extractor from yt-dlp!)
    if (last_err is not None and not disk_full) or yt_dlp is None:
        pt_file, pt_reason = _try_pytubefix_download(url, in_dir, disk_label, dash, res_mon=res_mon)
        if pt_file is not None:
            return in_dir, pt_file, display_label, False
        attempt_errors.append(f"  - Backup engine (pytubefix): {pt_reason[:140]}")
        disk_full = disk_full or is_disk_full_error(pt_reason)

    if downloaded is None and last_err is None:
        # The engine finished without reporting its file: take the finished one on disk.
        finished = [p for p in in_dir.iterdir() if p.is_file() and p.stat().st_size > 1024 and is_finished_download_name(p.name)]
        if finished:
            downloaded = max(finished, key=lambda p: p.stat().st_size)

    if last_err is not None or downloaded is None:
        kept = _keep_partial_or_discard(in_dir)
        dash.close()
        bot_blocked = any("not a bot" in e.lower() or "sign in" in e.lower() or "403" in e.lower() for e in attempt_errors)
        if disk_full:
            free_now = shutil.disk_usage(inputs_root()).free
            print("\n[ERROR] The disk filled up during the download (not a YouTube block).", file=sys.stderr)
            print(f"        Free now: {free_now/1e9:.2f} GB on {in_dir.anchor or in_dir}. Free some space and run the same link again.", file=sys.stderr)
        elif bot_blocked:
            print("\n[ERROR] YouTube blocked all automated download engines for this video:", file=sys.stderr)
        else:
            print("\n[ERROR] The video could not be downloaded:", file=sys.stderr)
        for line in attempt_errors:
            print(line, file=sys.stderr)
        if kept:
            print(f"        The downloaded part is kept in {in_dir}; the next run resumes it.", file=sys.stderr)
        if disk_full or not bot_blocked:
            sys.exit(1)
        if sys.stdin.isatty():
            import webbrowser
            open_ts = time.time() - 5.0
            print()
            print("YouTube is asking for human verification (not a bot).")
            ans = input("Open this video link in your browser now? [Y/n]: ").strip().lower()
            if ans in ("", "y", "yes"):
                try:
                    webbrowser.open(url)
                    print("[OK] Opened video in your browser.")
                    print("     Tip: if you export cookies.txt into Downloads, mfpc will auto-detect & sync it!")
                except Exception as exc:
                    print(f"[WARN] Could not open browser automatically: {exc}")
            print()
            print("After verifying in your browser:")
            print("  1 = Auto-sync cookies.txt from Downloads (if exported) & retry now")
            print("  2 = Paste path to cookies.txt & retry now")
            print("  0 = Cancel")
            nxt = input("Choose [1/2/0]: ").strip()
            if nxt == "2":
                c_raw = input("Paste or drag & drop cookies.txt path: ").strip()
                if import_cookies_file(c_raw):
                    return download_from_url(url, LiveDashboard(use_ansi=enable_windows_ansi()), res_mon, cookies_file=str(COOKIES_PATH))
            elif nxt == "1":
                synced = auto_import_latest_downloads_cookies(open_ts)
                if synced:
                    print(f"[OK] Synced cookies.txt from Downloads ({synced}).")
                    return download_from_url(url, LiveDashboard(use_ansi=enable_windows_ansi()), res_mon, cookies_file=str(COOKIES_PATH))
                elif COOKIES_PATH.exists():
                    print("[INFO] Using existing saved cookies.txt.")
                    return download_from_url(url, LiveDashboard(use_ansi=enable_windows_ansi()), res_mon, cookies_file=str(COOKIES_PATH))
                else:
                    print("[WARN] No *cookie*.txt file found in your Downloads folder.", file=sys.stderr)
                    print("       Browsers on Windows encrypt cookies (DPAPI), so mfpc cannot auto-extract them.", file=sys.stderr)
                    print("       Export cookies.txt to Downloads (e.g. via 'Get cookies.txt LOCALLY') or choose option 2.", file=sys.stderr)
                    sys.exit(1)
        print("\nQuickest fix (1 step):", file=sys.stderr)
        print("  1. Open Settings (option 6) -> 7. YouTube cookies (saved once, used forever), OR", file=sys.stderr)
        print(f"  2. Download the video in your browser into {inputs_root()} and run mfpc.", file=sys.stderr)
        sys.exit(1)

    return in_dir, downloaded, display_label, False


def clean_input_path(raw: str) -> str:
    return raw.strip().strip('"').strip("'").strip()


AUTO_STATE_PATH = Path.home() / ".manifest_pressure" / "auto_state.json"
PROCESSED_DB_PATH = Path.home() / ".manifest_pressure" / "processed_manifest.json"


def _file_fingerprint(p: Path) -> str:
    st = p.stat()
    return f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}"


def load_auto_state() -> dict:
    try:
        if AUTO_STATE_PATH.exists():
            data = json.loads(AUTO_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"enabled": False}


def save_auto_state(enabled: bool, version: str = "v10", fmt: str = "mp4", delete_original: bool = False) -> None:
    AUTO_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(AUTO_STATE_PATH, {
        "enabled": bool(enabled),
        "version": version,
        "format": fmt,
        "delete_original": bool(delete_original),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


def load_processed_db() -> dict:
    try:
        if PROCESSED_DB_PATH.exists():
            data = json.loads(PROCESSED_DB_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def is_file_processed(src_path: Path) -> bool:
    try:
        fp = _file_fingerprint(src_path)
    except OSError:
        return False
    db = load_processed_db()
    return fp in db


def mark_file_processed(src_path: Path, dst_path: Path, ver_tag: str) -> None:
    try:
        fp = _file_fingerprint(src_path)
    except OSError:
        return
    db = load_processed_db()
    db[fp] = {
        "src": str(src_path.resolve()),
        "dst": str(dst_path.resolve()),
        "version": ver_tag,
        "processed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    PROCESSED_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(PROCESSED_DB_PATH, db)


IGNORED_TXT_NAMES = {"concat.txt", "fit.txt", "tags.txt", "preview_concat.txt"}


def is_links_file(path: Path) -> bool:
    """True when `path` looks like a user-provided `.txt` list of video URLs."""
    if not path.is_file() or path.suffix.lower() != ".txt":
        return False
    low = path.name.lower()
    if low in IGNORED_TXT_NAMES or "cookie" in low:
        return False
    return True


def parse_links_file(path: Path) -> list[str]:
    """Read pending `http://` / `https://` URLs from a text file.

    Blank lines and `#` comments (including `# DONE <url>`) are ignored.
    Duplicate URLs are removed while preserving order.
    """
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    seen: set[str] = set()
    urls: list[str] = []
    for line in raw.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if is_url(item) and item not in seen:
            seen.add(item)
            urls.append(item)
    return urls


def mark_link_done_in_file(path: Path, url: str) -> None:
    """Comment out a completed URL as `# DONE <url>` in place without losing other lines."""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return
    target = url.strip()
    out_lines: list[str] = []
    changed = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped == target:
            out_lines.append(f"# DONE {stripped}")
            changed = True
        else:
            out_lines.append(line)
    if not changed:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    content = "\n".join(out_lines) + ("\n" if raw.endswith("\n") or out_lines else "")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def scan_pending_links_files(in_root: Path, settled_sec: float = 0.0) -> list[Path]:
    """Find settled `.txt` link files anywhere under `in_root` that still contain a pending URL."""
    if not in_root.is_dir():
        return []
    now = time.time()
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(in_root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.startswith(".mp_work_"))
        base = Path(dirpath)
        for name in sorted(filenames):
            if name.startswith(".") or Path(name).suffix.lower() != ".txt":
                continue
            p = base / name
            if not is_links_file(p):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if settled_sec > 0 and now - st.st_mtime < settled_sec:
                continue
            if parse_links_file(p):
                found.append(p)
    return found


def process_links_file(
    links_path: Path,
    plan: Plan,
    dash: LiveDashboard,
    res_mon: ResourceMonitor,
    cookies_file: str | None = None,
    output_arg: str | None = None,
    card: bool = True,
) -> tuple[int, int, int]:
    """Download and compress every pending URL in `links_path` sequentially.

    Each successfully compressed URL is marked `# DONE <url>` inside `links_path`.
    Failures skip only that URL and continue with the rest of the queue.
    """
    urls = parse_links_file(links_path)
    if not urls:
        ui.say("info", f"No pending URLs in: {links_path}")
        return 0, 0, 0
    if output_arg and len(urls) > 1:
        raise RuntimeError("An output file can be named for one video only, not for a links list.")

    began = time.monotonic()
    films: list[tuple[str, int, int]] = []
    succeeded = 0
    failed = 0

    for i, url in enumerate(urls, start=1):
        vid_id = extract_video_id(url)
        ui.say("info", f"Link ({i}/{len(urls)}): {url}")
        try:
            dash.update(step=f"[1/4] Link {i}/{len(urls)}: searching locally", pct=0.0, status="Checking paused jobs and local video folders first")
            src, paused = search_local_device_for_video(url)
            if paused is not None and src is not None:
                job = {**paused, "source_url": url, "video_id": vid_id}
                a, b = run_job(job, dash, res_mon, True, plan, card=False)
                dst = delivery.delivered(Path(job["dst"]))
                label = ascii_display(src.stem, fallback=vid_id or f"link_{i}")
            else:
                if src is not None:
                    label = ascii_display(src.stem, fallback=vid_id or f"link_{i}")
                    folder = sanitize_disk_name(src.stem, fallback=vid_id or f"link_{i}")
                else:
                    in_dir, src, label, _reused = download_from_url(url, dash, res_mon, cookies_file=cookies_file)
                    folder = in_dir.name
                if bool(settings.load().get("device_check_results", True)):
                    from manifest_pressure import dedupe
                    duplicate = dedupe.find_duplicate(src)
                    if duplicate is not None:
                        dedupe.mark_already_compressed(src, duplicate)
                        mark_link_done_in_file(links_path, url)
                        succeeded += 1
                        ui.say("ok", f"Already compressed ({i}/{len(urls)}): {label} -> {duplicate.name}; skipped")
                        continue
                stem = src.stem.removesuffix("_original")
                if output_arg:
                    dst = Path(output_arg).expanduser().resolve()
                else:
                    out_dir = results_root() / folder
                    out_dir.mkdir(parents=True, exist_ok=True)
                    dst = out_dir / f"{stem}_compressed_{plan.engine}.{plan.fmt}"
                job = plan.job(src, dst, f"[{i}/{len(urls)}] {label}", source_url=url, video_id=vid_id)
                saved = load_registry().get(job_key_for(src, dst))
                a, b = run_job(as_begun(job, saved) if saved else job, dash, res_mon, saved is not None, plan, card=False)
                dst = delivery.delivered(dst)
            if dst.exists() and dst.stat().st_size > 0:
                mark_link_done_in_file(links_path, url)
                try:
                    from manifest_pressure import device_scan as ds
                    ds.mark_source_done(src, dst)
                    dash.update(compressed_total=ds.count_compressed_files(), compressed_now=succeeded + 1)
                except Exception:
                    pass
                succeeded += 1
                films.append((label, a, b))
                ui.say("ok", f"Done ({i}/{len(urls)}): {fmt_size(a)} -> {fmt_size(b)} ({ui.fmt_change(a, b)})")
            else:
                failed += 1
                ui.say("error", f"Skipped ({i}/{len(urls)}): output missing for {url}")
        except (SystemExit, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, SystemExit) and exc.code == PAUSED:
                raise KeyboardInterrupt from exc
            failed += 1
            reason = "" if isinstance(exc, SystemExit) else f" ({exc})"
            ui.say("error", f"Skipped ({i}/{len(urls)}): failed to process {url}{reason}")
            continue

    if card and films:
        dash.close()
        ui.result_card(f"{succeeded}/{len(urls)} links", sum(f[1] for f in films), sum(f[2] for f in films), str(results_root()), took=time.monotonic() - began, films=films)
    return succeeded, failed, len(urls)


LINKS_NOTE = (
    "# Put video links here (one per line), then run the tool with: mfpc\n"
    "# Lines starting with # are ignored; a finished link becomes '# DONE ...'.\n"
)


def ensure_links_file() -> Path | None:
    """Give the folder of originals a links.txt with a short note when it has no links file."""
    try:
        inbox = inputs_root()
    except OSError:
        return None
    try:
        for p in inbox.iterdir():
            if p.is_file() and p.suffix.lower() == ".txt" and p.name.lower().startswith("links"):
                return None
    except OSError:
        return None
    target = inbox / "links.txt"
    try:
        target.write_text(LINKS_NOTE, encoding="utf-8")
    except OSError:
        return None
    return target


def ask_what_to_scan(links: int, media: int) -> str:
    """What to work on when both links and media are waiting: 'links', 'media' or 'both'."""
    if links <= 0:
        return "media"
    if media <= 0:
        return "links"
    ui.menu("Both are waiting", "", [("What should be done first?", [
        f"{links} link(s) in text files, and {media} picture(s), sound or video file(s) in the folder of originals.",
        "",
        "1  Links only",
        "2  Videos in the folder only",
        "3  Both together (Enter)",
    ])])
    choice = ui.ask("Choose [1-3]").strip()
    return {"1": "links", "2": "media"}.get(choice, "both")


def process_inbox_links(
    plan: Plan,
    res_mon: ResourceMonitor,
    use_ansi: bool,
    cookies_file: str | None = None,
    settled_sec: float = 0.0,
    dry_run: bool = False,
    roots: list[Path] | None = None,
    dash: LiveDashboard | None = None,
) -> tuple[int, int]:
    """Take every `.txt` with links dropped into the folder of originals, when `device_txt` is On.

    No path has to be typed anywhere: the file only has to sit in the folder of originals
    (Desktop/ManifestPressure_Inputs at first) or in any other folder being scanned. Finished
    links are marked `# DONE` inside it, and links are processed one by one until done.
    """
    cfg = settings.load()
    if not bool(cfg.get("device_txt", True)):
        return 0, 0
    if roots is None:
        try:
            roots = [inputs_root()]
        except OSError as exc:
            ui.say("warn", f"The folder of originals cannot be used: {exc.strerror or exc}")
            return 0, 0
    files: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        for p in scan_pending_links_files(Path(root), settled_sec):
            try:
                key = p.resolve()
            except OSError:
                key = p
            if key not in seen:
                seen.add(key)
                files.append(p)
    ok_total = bad_total = 0
    for links_path in files:
        url_count = len(parse_links_file(links_path))
        shown = ascii_display(links_path.name, fallback="links.txt")
        if dry_run:
            ui.say("info", f"[DRY-RUN] links file in the folder of originals: {links_path} ({url_count} link(s))")
            continue
        ui.say("info", f"Links file found in the folder of originals: {shown}")
        own_dash = dash is None
        screen = LiveDashboard(use_ansi=use_ansi) if dash is None else dash
        try:
            ok_cnt, bad_cnt, _tot = process_links_file(links_path, plan, screen, res_mon, cookies_file=cookies_file, card=False)
        finally:
            if own_dash:
                screen.close()
        ok_total += ok_cnt
        bad_total += bad_cnt
        if bad_cnt and parse_links_file(links_path):
            ui.say("warn", f"{shown}: {ok_cnt} done, {bad_cnt} skipped; the rest stays in the file for the next try.")
    return ok_total, bad_total


def scan_pending_auto_videos(in_root: Path, settled_sec: float = 0.0) -> list[Path]:
    """Find new video files inside Inputs folder that have NOT been tagged as processed.

    `settled_sec`: leave a file alone that changed less long ago; it may still be on its way here."""
    if not in_root.exists():
        return []
    try:
        from manifest_pressure import device_scan as ds
        scan_registry = ds.load_registry()
    except Exception:
        ds = None  # type: ignore[assignment]
        scan_registry = None
    found: list[Path] = []
    for p in sorted(in_root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() not in VIDEO_EXTS:
            continue
        name_l = p.name.lower()
        if "_compressed_v7." in name_l or "_compressed_v8." in name_l or "_compressed_v9." in name_l or "_compressed_v10." in name_l:
            continue
        # The folder scan writes results beside originals and marks finished files:
        # never take its results or its finished sources as new films again.
        if ds is not None and scan_registry is not None and ds.should_skip_file(p, scan_registry, force=False):
            continue
        if is_file_processed(p) or time.time() - p.stat().st_mtime < settled_sec:
            continue
        found.append(p)
    return found


class Plan(NamedTuple):
    """How the next film is compressed: as in Settings, unless the command line says otherwise."""

    engine: str = NEWEST_ENGINE
    fmt: str = "mp4"
    mode: str = "auto"  # who works
    fast: bool = True
    crf: int = AUTO_CRF
    shift: int | None = 0  # None: `crf` is the exact strength
    preset: int | None = None
    audio: str = "48k"
    no_denoise: bool = False
    drop: bool = False
    workers: int = 0
    preview: bool = True
    delete_original: bool = False  # by the watcher

    def job(self, src: Path, dst: Path, label: str, **more: str) -> dict:
        """An entry like those in the registry of paused films."""
        return {"src": str(src), "dst": str(dst), **{tag: self.engine == tag for tag in ("v8", "v9", "v10")}, "drop": self.drop, "fast": self.fast,
                "preset": self.preset, "crf": self.crf, "shift": self.shift, "audio": self.audio, "no_denoise": self.no_denoise, "device": self.mode,
                "display_label": label, **more}


def engine_of(job: dict) -> str:
    return next((tag for tag in ("v10", "v9", "v8") if job.get(tag)), "v7")


def mode_of(job: dict) -> str:
    """Who compresses a film. Up to 8.3.1 other words were saved for it."""
    mode = str(job.get("device", "auto"))
    return mode if mode in PROCESSORS else {"cuda": "gpu", "qsv": "gpu"}.get(mode, "auto")


def usual_preset(job: dict) -> int:
    return PRESETS["fast" if job.get("fast") else "normal"].get(engine_of(job), 8)


def preset_of(job: dict) -> int:
    """The search effort of SVT-AV1 for a film."""
    return usual_preset(job) if job.get("preset") is None else int(job["preset"])


# What the finished parts depend on, and what a film has that was begun before a setting existed. (The sound is written at the end.)
MADE_WITH = {"device": "auto", "fast": False, "preset": None, "crf": AUTO_CRF, "shift": 0, "no_denoise": False, "drop": False}


def as_begun(job: dict, saved: dict) -> dict:
    """The film goes on as it was begun, whatever Settings say by now: parts made in two ways do not join."""
    return {**job, **{key: saved.get(key, before) for key, before in MADE_WITH.items()}}


def differences(saved: dict, job: dict) -> list[tuple[str, str]]:
    """What is set differently since a film was begun: in words, before and now."""
    def speed(of: dict) -> str:
        return SPEEDS["fast" if of.get("fast") else "normal"][0].lower() if preset_of(of) == usual_preset(of) else f"search effort {preset_of(of)}"

    def strength(of: dict) -> str:
        named = [settings.STRENGTHS[key][0].lower() for key, step in STRENGTH_STEPS.items() if step == of.get("shift", 0)]
        return named[0] if named and of.get("crf", AUTO_CRF) == AUTO_CRF else f"strength {of['crf']}"

    words = (lambda of: PROCESSORS[mode_of(of)][0].lower(), speed, strength, lambda of: "noise kept" if of.get("no_denoise") else "noise cleaned",
             lambda of: "some pictures left out" if of.get("drop") else "every picture kept")
    return [(word(saved), word(job)) for word in words if word(saved) != word(job)]


def run_auto_watch(choose: Callable[[], Plan], poll_sec: float = 5.0, once: bool = False) -> None:
    """The folder watcher: compresses every new video in the folder of originals, and skips those it has done.

    Made to run for months: a film that cannot be compressed is reported, and tried again after an hour or when it changes.
    `choose` is asked afresh for every film, and the folders for every look, so that a change in Settings counts from the next film on."""
    failed: dict[Path, tuple[list[int], float]] = {}  # film -> (its size and time, when to try again)
    told: tuple = ()
    trouble = ""
    plan = choose()
    save_auto_state(True, version=plan.engine, fmt=plan.fmt, delete_original=plan.delete_original)

    def announce() -> None:
        """Say what is watched and how, at the beginning and after every change."""
        nonlocal told
        if told == (plan, in_root, out_root):
            return
        if told:
            ui.say("info", "The settings were changed. From this film on:")
        told = (plan, in_root, out_root)
        ui.menu("Folder watcher", "on", [("", ui.facts([
            ("Watched folder", str(in_root)), ("Results", str(out_root)), ("Engine", f"{plan.engine[1:]}, {ENGINES[plan.engine][0].lower()}, .{plan.fmt}"),
            ("Speed", SPEEDS["fast" if plan.fast else "normal"][0].lower()),
            ("Who does the work", PROCESSORS[plan.mode][0].lower()), ("Originals", "DELETED after a checked result" if plan.delete_original else "kept"),
            ("To stop", "press Ctrl+C, or use `mfpc auto 0` in another window")], ui.panel_room()))])
        print()

    try:
        while True:
            if not load_auto_state().get("enabled", False):
                ui.say("info", "The watcher was switched off with `mfpc auto 0`.")
                break
            try:
                plan, in_root, out_root = choose(), inputs_root(), results_root()
            except OSError as exc:  # a drive that was pulled out, for example: it may come back
                if trouble != str(exc):
                    trouble = str(exc)
                    ui.say("warn", f"Waiting: {exc.strerror} ({exc.filename})")
                if once:
                    break
                time.sleep(max(1.0, poll_sec))
                continue
            trouble = ""
            announce()
            pending = [v for v in scan_pending_auto_videos(in_root, 0.0 if once else SETTLED_SEC)
                       if v not in failed or failed[v][0] != source_mark(v) or time.monotonic() > failed[v][1]]
            for i, vid in enumerate(pending, start=1):
                if not load_auto_state().get("enabled", False):
                    break
                plan = choose()
                announce()
                v_disp = ascii_display(vid.stem, fallback=f"auto_{i}")
                v_disk = sanitize_disk_name(vid.stem, fallback=f"auto_{i}")
                dst = out_root / v_disk / f"{v_disk}_compressed_{plan.engine}.{plan.fmt}"
                ui.say("info", f"New video ({i} of {len(pending)}): {v_disp}")
                dash = LiveDashboard(use_ansi=enable_windows_ansi())
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    job, saved = plan.job(vid, dst, v_disp), load_registry().get(job_key_for(vid, dst))
                    a, b = run_job(as_begun(job, saved) if saved else job, dash, ResourceMonitor(), saved is not None, plan, card=False)
                except (SystemExit, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    if isinstance(exc, SystemExit) and exc.code == PAUSED:
                        raise KeyboardInterrupt from exc
                    failed[vid] = (source_mark(vid) if vid.exists() else [], time.monotonic() + RETRY_SEC)
                    ui.say("error", f"Left alone for an hour, or until it changes: {v_disp}" + ("" if isinstance(exc, SystemExit) else f" ({exc})"))
                    continue
                finally:
                    dash.close()
                dst = delivery.delivered(dst)
                if not (dst.exists() and dst.stat().st_size > 0):
                    continue
                changed = f"{fmt_size(a)} -> {fmt_size(b)} ({ui.fmt_change(a, b)})"
                if plan.delete_original:
                    try:
                        vid.unlink()
                        ui.say("ok", f"Done, original deleted: {changed}")
                        continue
                    except OSError as exc:
                        ui.say("warn", f"The original could not be deleted: {exc}")
                mark_file_processed(vid, dst, plan.engine)
                ui.say("ok", f"Done: {changed}")
            link_files: list[Path] = []
            if bool(settings.load().get("device_txt", True)):
                link_files = [lf for lf in scan_pending_links_files(in_root, 0.0 if once else SETTLED_SEC)
                              if lf not in failed or failed[lf][0] != source_mark(lf) or time.monotonic() > failed[lf][1]]
            for lf in link_files:
                if not load_auto_state().get("enabled", False):
                    break
                plan = choose()
                announce()
                ui.say("info", f"Links list found: {ascii_display(lf.name, fallback='links.txt')}")
                dash = LiveDashboard(use_ansi=enable_windows_ansi())
                try:
                    ok_cnt, bad_cnt, _tot = process_links_file(lf, plan, dash, ResourceMonitor(), card=False)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    failed[lf] = (source_mark(lf) if lf.exists() else [], time.monotonic() + RETRY_SEC)
                    ui.say("error", f"Left alone for an hour, or until it changes: {lf.name} ({exc})")
                    continue
                finally:
                    dash.close()
                if bad_cnt > 0 and parse_links_file(lf):
                    failed[lf] = (source_mark(lf) if lf.exists() else [], time.monotonic() + RETRY_SEC)
                    ui.say("warn", f"Links list finished with {ok_cnt} done, {bad_cnt} skipped (retry in an hour or when changed).")
                else:
                    failed.pop(lf, None)
                    ui.say("ok", f"Links list finished: {ok_cnt} done.")
            if once:
                ui.say("info", f"One scan finished: {len(pending)} new video(s), {len(link_files)} links list(s).")
                break
            time.sleep(max(1.0, poll_sec))
    except KeyboardInterrupt:
        print()
        ui.say("info", "The watcher was stopped.")


COOKIES_PATH = Path.home() / ".manifest_pressure" / "cookies.txt"


def import_cookies_file(raw_path: str) -> bool:
    """Validate and copy a user-provided cookies.txt into ~/.manifest_pressure/cookies.txt."""
    cleaned = clean_input_path(raw_path)
    if not cleaned:
        return False
    src_c = Path(cleaned).expanduser().resolve()
    if not src_c.exists() or not src_c.is_file() or src_c.stat().st_size == 0:
        print(f"[ERROR] Invalid or empty cookies file: {src_c}")
        return False
    COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_c, COOKIES_PATH)
    print(f"[OK] Cookies saved to {COOKIES_PATH} ({COOKIES_PATH.stat().st_size:,} bytes). Future downloads use it automatically!")
    return True


def auto_import_latest_downloads_cookies(since_ts: float) -> bool:
    """Detect a newly exported *cookies*.txt in ~/Downloads (newer than since_ts) and auto-import it."""
    dl_dir = Path.home() / "Downloads"
    if not dl_dir.exists():
        return False
    candidates = [
        p for p in dl_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".txt" and "cookie" in p.name.lower()
        and p.stat().st_mtime >= since_ts and p.stat().st_size > 0
    ]
    if not candidates:
        return False
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    return import_cookies_file(str(newest))


ON_OFF = {True: "on", False: "off"}


def settings_facts(cfg: dict) -> list[tuple[str, str]]:
    """The settings that matter most for the next film."""
    return [(settings.TABLE[key].name, settings.words(key, cfg)) for key in ("engine", "speed", "strength", "processor", "default_format", "sound")]


def open_settings_menu(args: argparse.Namespace) -> bool:
    """The Settings screen: one page for every group. Returns True if the caller should exit."""
    groups = list(settings.GROUPS)
    last = len(groups) + 1
    while True:
        cfg = settings.load()
        changed = sum(cfg[key] != setting.first for key, setting in settings.TABLE.items())
        ui.menu("Settings", "saved at once, and used at every later start", [
            ("Open a page", ui.choice_lines([
                *(ui.Choice(str(number), group, ", ".join(settings.TABLE[key].name.lower() for key in settings.GROUPS[group])) for number, group in enumerate(groups, start=1)),
                ui.Choice(str(last), "First values", f"every setting back to the beginning ({changed} changed)" if changed else "nothing was changed yet"),
                ui.Choice("0", "Back to the menu")])),
            ("Settings now", ui.facts([*settings_facts(cfg), ("Folder watcher", ON_OFF[bool(load_auto_state().get("enabled", False))]),
                                       ("Results", settings.words("results_folder", cfg))], ui.panel_room()))])
        pick = ui.ask(f"Choose [0-{last}]")
        if pick in ("", "0"):
            return False
        if pick == str(last):
            if ui.ask("Every setting goes back to its first value. Type yes to do it").lower() == "yes":
                settings.reset()
                ui.say("ok", "Every setting has its first value again.")
        elif pick.isdecimal() and 1 <= int(pick) < last:
            if settings_page(groups[int(pick) - 1], args):
                return True
        else:
            ui.say("info", f"Please choose a number from 0 to {last}.")


def settings_page(group: str, args: argparse.Namespace) -> bool:
    """One page of Settings. Returns True if the caller should exit."""
    keys = settings.GROUPS[group]
    while True:
        cfg = settings.load()
        watching = bool(load_auto_state().get("enabled", False))
        cookies = COOKIES_PATH.exists() and COOKIES_PATH.stat().st_size > 0
        actions = {
            "Folders and watcher": [("Folder watcher", ON_OFF[watching]), ("Start watching now", "compresses every new video in the folder of originals")],
            "Downloads and updates": [("YouTube cookies", "saved" if cookies else "not set (needed only if YouTube asks to sign in)"),
                                      ("Update now", "yt-dlp, numpy, opencv, zstandard, Pillow, psutil")],
        }.get(group, [])
        last = len(keys) + len(actions)
        ui.menu(group, "saved at once, and used at every later start", [("", ui.choice_lines([
            *(ui.Choice(str(i), settings.TABLE[key].name, settings.words(key, cfg)) for i, key in enumerate(keys, start=1)),
            *(ui.Choice(str(i), *action) for i, action in enumerate(actions, start=len(keys) + 1)), ui.Choice("0", "Back")]))])
        pick = ui.ask(f"Change [1-{last}], 0 = back")
        if pick in ("", "0"):
            return False
        if not pick.isdecimal() or not 1 <= int(pick) <= last:
            ui.say("info", f"Please choose a number from 0 to {last}.")
        elif int(pick) <= len(keys):
            change_setting(keys[int(pick) - 1], cfg)
        else:
            name = actions[int(pick) - len(keys) - 1][0]
            if name == "Folder watcher":
                save_auto_state(not watching, version=settings.engine(cfg), fmt=cfg["default_format"], delete_original=cfg["auto_delete_original"])
                ui.say("ok", f"Watcher: {ON_OFF[not watching]}")
            elif name == "Start watching now":
                run_auto_watch(lambda: plan_for(args), once=args.auto_once)
                return True
            elif name == "YouTube cookies":
                ask_cookies()
            else:
                bootstrap.update_all_tools_now()


def change_setting(key: str, cfg: dict) -> None:
    """Ask for one setting and save the answer."""
    value = {"processor": ask_processor, "auto_delete_original": ask_deleting}.get(key, lambda c: settings.ask(key, c))(cfg)
    if value is None or not settings.allowed(key, value):
        ui.say("info", "Nothing was changed.")
        return
    cfg[key] = value
    settings.save(cfg)
    ui.say("ok", f"{settings.TABLE[key].name}: {settings.words(key, cfg)}")


def ask_deleting(cfg: dict) -> bool | None:
    if cfg["auto_delete_original"]:
        return False
    ui.say("warn", "The watcher will then delete every original for good once its result was checked.")
    return True if ui.ask("Type yes to switch this on").lower() == "yes" else None


def ask_cookies() -> None:
    print()
    print("  Drag the exported cookies.txt into this window, or paste its path.")
    print("  `clear` removes the saved one. Enter goes back.")
    answer = ui.ask("cookies.txt")
    if answer.lower() == "clear":
        COOKIES_PATH.unlink(missing_ok=True)
        ui.say("ok", "The saved cookies were removed.")
    elif answer:
        import_cookies_file(answer)


def ask_processor(cfg: dict) -> str | None:
    """Automatic, both together, or only one of the two."""
    found = gpu.find_encoder()
    can = {"av1": "can write AV1, like the engine", "hevc": "can write HEVC, not AV1", "h264": "can write H.264 only: far from the engine at this size"}
    modes = list(PROCESSORS)
    ui.menu("Who does the work", "used from the next film on", [
        ("This computer", ui.facts([("Graphics processor", gpu.short_name()), ("Tested just now", can[found.codec] if found else "cannot write video: it can still read films")])),
        ("", ui.choice_lines([ui.Choice(str(number), PROCESSORS[key][0], PROCESSORS[key][1] if found or key not in ("both", "gpu")
                                        else "not possible on this computer: the processor writes", cfg["processor"] == key)
                              for number, key in enumerate(modes, start=1)]))])
    answer = ui.ask(f"Choose: 1-{len(modes)}; Enter = no change")
    if not answer.isdecimal() or not 1 <= int(answer) <= len(modes):
        return None
    chosen = modes[int(answer) - 1]
    if chosen in ("both", "gpu") and found and found.codec != "av1":
        ui.say("warn", "This graphics processor cannot write AV1. The one that was measured halved the time, but the film looked plainly worse.")
        ui.say("info", "The fast setting of the engine is about as quick, and the picture loses far less.")
        if ui.ask("Type fast to use that instead, Enter = keep your choice").lower() == "fast":
            cfg["speed"] = "fast"
            return "auto"
    return chosen


def show_main_menu() -> str:
    cfg, jobs, hw = settings.load(), load_registry(), detect_hardware_info()
    from manifest_pressure import device_scan as ds
    memory = f"{hw['ram_avail_gb']:.1f} GB of {hw['ram_total_gb']:.0f} GB" if hw["ram_total_gb"] else "unknown"
    room = ui.panel_room()
    ui.menu(f"Manifest Pressure {__version__}", "small films that play everywhere", [
        ("What would you like to do?", ui.choice_lines([
            ui.Choice("1", "Compress a video", "a file, a folder or a link"),
            ui.Choice("2", "Compress a picture", "stored as AVIF"),
            ui.Choice("3", "Compress sound", "speech or music, stored as Opus"),
            ui.Choice("4", "Play a video", "with the built-in player"),
            ui.Choice("5", "Continue a paused film", f"{len(jobs)} waiting" if jobs else "nothing is waiting"),
            ui.Choice("6", "Settings", "everything that can be chosen; saved for every later start"),
            ui.Choice("7", "Scan now", "links in .txt files, then pictures, sound and video in the folder of originals"),
            ui.Choice("0", "Exit")])),
        ("Settings now, and this computer", ui.beside(ui.facts(settings_facts(cfg)), ui.facts([
            ("Processor", f"{hw['physical_cores']} cores, {hw['logical_cores']} threads"), ("Graphics processor", gpu.short_name()),
            ("Compressed files", f"{ds.count_compressed_files()} on this computer"),
            ("Free memory", memory), ("Free disk space", fmt_size(shutil.disk_usage(Path.home()).free))]), room))])
    return ui.ask("Choose [0-7]")


def make_console_output_safe() -> None:
    """Replace characters the console cannot show instead of crashing on them.

    Arabic titles and emoji raise UnicodeEncodeError when output goes to a cp1252
    stream (a pipe, a log file, an older console)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def pick_job(jobs: list[dict]) -> dict:
    """The paused job to continue; asked only when there are several."""
    if len(jobs) == 1:
        return jobs[0]
    rows = []
    for i, entry in enumerate(jobs, start=1):
        done, total = int(entry.get("last_seg", 0)), max(1, int(entry.get("total_segs", 1)))
        rows.append((str(i), entry.get("display_label", "video"), f"{done} of {total}", f"{min(100.0, done / total * 100):.0f}%", Path(entry["dst"]).suffix))
    ui.menu("Paused films", f"kept for {settings.words('keep_days', settings.load())}", [("", ui.table(("Number", "Film", "Parts finished", "Done", "File format"), rows, ui.panel_room()))])
    answer = ui.ask(f"Film [1-{len(jobs)}], Enter = 1")
    return jobs[int(answer) - 1] if answer.isdigit() and 1 <= int(answer) <= len(jobs) else jobs[0]


def plan_for(args: argparse.Namespace) -> Plan:
    """Settings as they are at this moment; what was said on the command line stays."""
    cfg = settings.load()
    engine = named_engine(args) or settings.engine(cfg)
    if args.crf is not None:
        crf, shift = args.crf, 0
    elif cfg["strength"] in STRENGTH_STEPS:
        crf, shift = AUTO_CRF, STRENGTH_STEPS[cfg["strength"]]
    else:
        crf, shift = cfg["strength"], None
    preset = args.preset
    if preset is None and not args.speed and cfg["preset"] != "auto":  # (--speed, said now, is stronger than an effort in Settings)
        preset = cfg["preset"]
    return Plan(
        engine=engine, fmt=args.format or cfg["default_format"], mode=named_processor(args) or cfg["processor"],
        fast=preset is None and engine in PRESETS["fast"] and (args.speed or cfg["speed"]) == "fast",  # an effort given by hand is used exactly as it is
        crf=crf, shift=shift, preset=preset, audio=args.audio or f"{cfg['sound']}k", no_denoise=args.no_denoise or cfg["noise"] == "off",
        drop=engine == "v9" and (args.drop or cfg["drop"]), workers=args.workers if args.workers is not None else 0 if cfg["workers"] == "auto" else cfg["workers"],
        preview=cfg["preview"], delete_original=args.delete_original or (args.input is None and cfg["auto_delete_original"]),  # a command deletes only when told to
    )


def named_engine(args: argparse.Namespace) -> str:
    return "v9" if args.v9 or args.drop else "v7" if args.v7 else "v8" if args.v8 else "v10" if args.v10 else ""


def named_processor(args: argparse.Namespace) -> str:
    return "both" if args.both else "gpu" if args.gpu else "cpu" if args.cpu else ""


def begin_again(saved: dict, job: dict) -> bool:
    """Ask whether a paused film goes on as it was begun, or begins again with the settings of today."""
    changed = differences(saved, job)
    if not changed or not sys.stdin.isatty():
        return False
    done, total = int(saved.get("last_seg", 0)), int(saved.get("total_segs", 0))
    ui.menu("This film was begun with other settings", f"{done} of {total} parts are finished", [("", ui.choice_lines([
        ui.Choice("1", "Continue as it was begun", f"{', '.join(c[0] for c in changed)}; the finished parts are kept", True),
        ui.Choice("2", "Begin again", f"{', '.join(c[1] for c in changed)}; the finished parts are thrown away")]))])
    if ui.ask("Choose [1-2], Enter = 1") != "2":
        return False
    work_dir = Path(saved.get("work_dir") or "")
    if work_dir.name.startswith(".mp_work_"):
        shutil.rmtree(work_dir, ignore_errors=True)
    remove_job(Path(saved["src"]), Path(saved["dst"]))
    return True


def run_job(job: dict, dash: LiveDashboard, res_mon: ResourceMonitor, resume: bool, plan: Plan, card: bool = True) -> tuple[int, int]:
    """Compress one film and show the result. `job` has the keys of an entry in the registry of paused jobs; `plan` adds what may change on the way."""
    src, dst = Path(job["src"]), Path(job["dst"])
    began = time.monotonic()
    try:
        before, after = compress_chunked_resumable(
            src, dst, job.get("v8", False), job["preset"], job["crf"], job["audio"], job["no_denoise"],
            mode=mode_of(job), dash=dash, res_mon=res_mon, display_label=job.get("display_label") or "video", resume=resume,
            source_url=job.get("source_url", ""), video_id=job.get("video_id", ""), workers=plan.workers, preview=plan.preview,
            v9=job.get("v9", False), v10=job.get("v10", False), drop=job.get("drop", False), fast=bool(job.get("fast")), shift=job.get("shift", 0),
        )
    except KeyboardInterrupt:
        dash.update(status="Paused. The command `mfpc work` continues from here.", keys="")
        dash.close()
        sys.exit(130)
    if card:
        dash.update(step="[4/4] Finished", finished=True, pct=100.0, jobs=[], eta="", ready_at="", status="", preview_file="", keys="", why="")
        dash.close()
        note = delivery.kept_note(before, after).strip()
        ui.result_card(job.get("display_label") or "video", before, after, str(delivery.delivered(dst)), dash.report, time.monotonic() - began, (note,) if note else ())
    return before, after


def continue_job(dash: LiveDashboard, res_mon: ResourceMonitor, args: argparse.Namespace) -> bool:
    """`mfpc work`. False when there is nothing to continue."""
    jobs = list(load_registry().values())
    if not jobs:
        ui.say("info", f"Nothing is paused. (Paused films are kept for {settings.words('keep_days', settings.load())}.)")
        return False
    saved = pick_job(jobs)
    src, dst = Path(saved["src"]), Path(saved["dst"])
    if not src.exists():
        ui.say("error", f"The original is no longer there: {src}")
        remove_job(src, dst)
        return False
    plan, engine = plan_for(args), engine_of(saved)  # the engine is in the name of the result, and stays
    plan = plan._replace(engine=engine, fast=plan.fast and engine in PRESETS["fast"], drop=plan.drop and engine == "v9")
    today = plan.job(src, dst, "")
    job = {**saved, **{key: today[key] for key in (*MADE_WITH, "audio")}}
    fresh = begin_again(saved, job)
    run_job(job if fresh else as_begun(job, saved), dash, res_mon, not fresh, plan)
    return True


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="mfpc", description="mfpc makes a video much smaller. What is not said here is taken from Settings (`mfpc`, then 6).")
    ap.add_argument("input", nargs="?", default=None, help="Video file, folder, link, or links.txt; `scan` compresses the scan folder; `work` continues a paused job; `auto 1` / `auto 0` starts / stops the folder watcher")
    ap.add_argument("output", nargs="?", default=None, help="Optional custom output file path (with `scan`: a folder or a .txt list to scan instead of the one in Settings)")
    engine = ap.add_mutually_exclusive_group()
    engine.add_argument("--v7", action="store_true", help="Engine 7: keeps every frame, fast preset")
    engine.add_argument("--v8", action="store_true", help="Engine 8: drops every second frame")
    engine.add_argument("--v9", action="store_true", help="Engine 9: smallest file; keeps every frame, smooth in every player; pictures of 1080p and up are stored a little smaller")
    engine.add_argument("--v10", action="store_true", help="Engine 10, the newest: high quality in a small file; keeps every frame and the full size")
    ap.add_argument("--drop", action="store_true", help="With engine 9, experimental: leave out the frames that manifestplayer can redraw; other players then show movement less smoothly")
    ap.add_argument("--crf", type=int, default=None, help="Strength: lower = better and larger; 42 = chosen for each film (default: the one in Settings)")
    ap.add_argument("--speed", choices=tuple(SPEEDS), default=None, help="Engines 9 and 10: `fast` takes about half the time at the same size, and the picture loses a little (default: the one in Settings)")
    ap.add_argument("--preset", type=int, default=None, help="For experts: the preset of SVT-AV1 (lower = smaller and slower), instead of --speed")
    ap.add_argument("--workers", type=int, default=None, help="Parts at the same time; 0 = chosen from the cores and the free memory (default: the one in Settings)")
    who = ap.add_mutually_exclusive_group()
    who.add_argument("--both", action="store_true", help="Both processors share the parts of the film, at the size of the engine: much faster; parts by an older graphics processor look worse")
    who.add_argument("--gpu", action="store_true", help="The graphics processor writes the film, at the size of the engine: much faster, with a worse picture on older ones")
    who.add_argument("--cpu", action="store_true", help="Leave the graphics processor alone")
    ap.add_argument("--audio", default=None, help="Sound bitrate, such as 48k (default: the one in Settings)")
    ap.add_argument("--no-denoise", action="store_true", help="Disable pre-compression denoise")
    ap.add_argument("--format", choices=("mp4", "mkv"), default=None, help="File format (default: the one in Settings)")
    ap.add_argument("--delete-original", action="store_true", help="With `auto 1`: delete the original after a checked result (default: keep it)")
    ap.add_argument("--auto-once", action="store_true", help="With `auto 1`: one scan, then exit")
    ap.add_argument("--cookies", default=None, help="Optional cookies.txt file for YouTube bot-check/403 bypass")
    ap.add_argument("--dry-run", action="store_true", help="With `scan`: show what would be compressed, without changing anything")
    ap.add_argument("--force", action="store_true", help="With `scan`: compress again files already handled at the same size and time")
    return ap


def make_device_video_runner(
    plan: Plan,
    res_mon: ResourceMonitor,
    use_ansi: bool,
    dash: LiveDashboard | None = None,
) -> Callable[[Path, Path], tuple[int, int]]:
    """A video compressor for the folder scan: writes the result to `dst`.

    With `dash`, the given live screen is shared and kept open (a desktop window, for
    example); otherwise a terminal screen is made for each film and closed.
    """
    def run(src: Path, dst: Path) -> tuple[int, int]:
        screen = dash if dash is not None else LiveDashboard(use_ansi=use_ansi)
        try:
            job = plan.job(src, dst, ascii_display(src.stem, fallback="video"))
            saved = load_registry().get(job_key_for(src, dst))
            return run_job(as_begun(job, saved) if saved else job, screen, res_mon, saved is not None, plan, card=False)
        finally:
            if dash is None:
                screen.close()
    return run


def run_device_scan_command(
    args: argparse.Namespace,
    res_mon: ResourceMonitor,
    use_ansi: bool,
    folder_value: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    settled_sec: float = 0.0,
    quiet_if_nothing: bool = False,
    dash: LiveDashboard | None = None,
    what: str = "both",
) -> None:
    """One pass over the scan sources: `.txt` files with links first, then media folders.

    With no `folder_value` the folder of originals (`ManifestPressure_Inputs`) is scanned first
    and created if missing, plus the configured scan folder and `.txt` folder lists in the inbox.
    A `.txt` with links dropped into the folder of originals costs no path copying: every link is
    downloaded and compressed one by one until done. Pictures, sound and video are taken by
    file ending only.
    """
    from manifest_pressure import device_scan as ds
    cfg = settings.load()
    plan = plan_for(args)
    if folder_value is None:
        ensure_links_file()
        link_roots = ds.load_scan_folders(cfg)
    else:
        explicit_cfg = {**cfg, "device_folder": folder_value}
        link_roots = ds.load_scan_folders(explicit_cfg, include_inbox=False, include_inputs_folder=False)
    if what in ("links", "both") and bool(cfg.get("device_txt", True)):
        process_inbox_links(
            plan, res_mon, use_ansi, cookies_file=args.cookies, settled_sec=0.0,
            dry_run=dry_run, roots=link_roots, dash=dash,
        )
    if what in ("media", "both"):
        runner = make_device_video_runner(plan, res_mon, use_ansi, dash=dash)
        ds.run_scan(
            video_runner=runner, folder_value=folder_value, dry_run=dry_run, force=force,
            settled_sec=settled_sec, quiet=quiet_if_nothing, progress=dash,
        )


def main() -> None:
    make_console_output_safe()
    try:
        ensure_local_bin_on_path()
        ap = build_parser()
        args = ap.parse_args()
        if args.drop and (args.v7 or args.v8 or args.v10):
            ap.error("--drop belongs to engine 9")
        word = (args.input or "").strip().lower()

        disable_windows_quick_edit()
        use_ansi = enable_windows_ansi()
        if not (word == "auto" and (args.output or "").strip() != "1"):  # (only a question, or the watcher is switched off)
            if not bootstrap.ready():
                sys.exit(1)
            bootstrap.auto_update_tools_background()
        res_mon = ResourceMonitor()
        if word == "work":
            continue_job(LiveDashboard(use_ansi), res_mon, args)
            return
        if word == "auto":
            flag = (args.output or "").strip()
            if flag == "0":
                save_auto_state(False)
                ui.say("ok", "The folder watcher is off.")
            elif flag == "1":
                run_auto_watch(lambda: plan_for(args), once=args.auto_once)
            else:
                ui.say("info", f"The folder watcher is {ON_OFF[bool(load_auto_state().get('enabled'))]}. `mfpc auto 1` starts it, `mfpc auto 0` stops it.")
            return
        if word == "scan":
            run_device_scan_command(args, res_mon, use_ansi, folder_value=args.output or None, dry_run=args.dry_run, force=args.force)
            return

        user_input = clean_input_path(args.input or "")
        if not user_input:
            from manifest_pressure import device_scan as ds
            cfg = settings.load()
            if cfg.get("device_auto", False):
                what = "both"
                if sys.stdin.isatty():
                    pending_media = ds.count_pending_media(cfg)
                    pending_links = 0
                    if bool(cfg.get("device_txt", True)):
                        try:
                            pending_links = sum(len(parse_links_file(p)) for p in scan_pending_links_files(inputs_root(), 0.0))
                        except OSError:
                            pending_links = 0
                    what = ask_what_to_scan(pending_links, pending_media)
                run_device_scan_command(args, res_mon, use_ansi, settled_sec=ds.SETTLED_SEC, quiet_if_nothing=True, what=what)
        while not user_input:
            pick = show_main_menu()
            if pick == "0":
                return
            if pick == "2":
                from manifest_pressure import image as mp_image
                mp_image.main()
                return
            if pick == "3":
                from manifest_pressure import audio as mp_audio
                mp_audio.main()
                return
            if pick == "4":
                from manifest_pressure import player as mp_player
                mp_player.main()
                return
            if pick == "5":
                if continue_job(LiveDashboard(use_ansi), res_mon, args):
                    return
            elif pick == "6":
                if open_settings_menu(args):
                    return
            elif pick == "7":
                run_device_scan_command(args, res_mon, use_ansi)
                continue
            elif pick == "1":
                ui.menu("Compress a video", "", [("", ["Paste a link, a links.txt file, or drag a file or a folder into this window. It will be compressed like this:"]),
                                                 ("Settings now (6 in the menu changes them)", ui.facts(settings_facts(settings.load())))])
                user_input = clean_input_path(ui.ask(FILM_QUESTION))
                if not user_input:
                    ui.say("info", "Nothing was entered.")
                    continue
            else:
                ui.say("info", "Please choose a number from 0 to 7.")
        compress_input(user_input, args, plan_for(args), LiveDashboard(use_ansi), res_mon)
    except KeyboardInterrupt:
        print()
        ui.say("info", "Stopped. `mfpc work` continues a film that was begun.")
        sys.exit(130)
    except EOFError:  # the input was closed
        sys.exit(1)
    except OSError as exc:
        ui.say("error", f"The system refused: {exc.strerror or exc}" + (f" ({exc.filename})" if exc.filename else ""))
        if exc.errno == errno.ENOMEM and os.environ.get("MANIFEST_PRESSURE_CONTAINER"):
            ui.say("info", "Docker's memory is too small or in pieces: restart Docker, or give it at least 4 GB.")
        sys.exit(1)
    finally:
        restore_windows_quick_edit()


def compress_input(user_input: str, args: argparse.Namespace, plan: Plan, dash: LiveDashboard, res_mon: ResourceMonitor) -> None:
    """Compress what the user named: a link, a folder or a file. Nothing is asked."""
    from manifest_pressure import dedupe
    user_input = clean_input_path(user_input)

    def target(folder: str, stem: str) -> Path:
        if args.output:
            return Path(args.output).expanduser().resolve()
        out_dir = results_root() / folder
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / f"{stem}_compressed_{plan.engine}.{plan.fmt}"

    def compress(job: dict, card: bool = True) -> tuple[int, int]:
        saved = load_registry().get(job_key_for(Path(job["src"]), Path(job["dst"])))
        if saved and (changed := differences(saved, job)):
            ui.say("info", f"This film goes on as it was begun ({', '.join(c[0] for c in changed)}). `mfpc work` can begin it again.")
        return run_job(as_begun(job, saved) if saved else job, dash, res_mon, saved is not None, plan, card=card)

    def give_up(message: str) -> None:
        dash.close()
        ui.say("error", message)
        sys.exit(1)

    try:
        if is_url(user_input):
            vid_id = extract_video_id(user_input)
            dash.update(step="[1/4] Looking for this film on this computer", pct=0.0, status="Paused jobs and your video folders are searched first")
            src, paused = search_local_device_for_video(user_input)
            if paused is not None and src is not None:
                run_job({**paused, "source_url": user_input, "video_id": vid_id}, dash, res_mon, True, plan)
                return
            if src is not None:
                label, folder = ascii_display(src.stem, fallback=vid_id or "video"), sanitize_disk_name(src.stem, fallback=vid_id or "video")
            else:
                in_dir, src, label, _reused = download_from_url(user_input, dash, res_mon, cookies_file=args.cookies)
                folder = in_dir.name
            dst = target(folder, src.stem.removesuffix("_original"))
            compress(plan.job(src, dst, label, source_url=user_input, video_id=vid_id))
            return

        path = Path(os.path.expandvars(os.path.expanduser(user_input))).resolve()
        # Pasting the folder of originals itself (even before it exists) means: scan it fully,
        # links included, instead of refusing it as "not found".
        is_inputs_folder = path.name.casefold() == settings.FOLDERS["inputs_folder"].casefold()
        if not is_inputs_folder:
            try:
                configured = settings.folder_path(
                    "inputs_folder", {"inputs_folder": settings.load().get("inputs_folder", "")},
                ).expanduser().resolve()
                is_inputs_folder = path == configured
            except (OSError, KeyError):
                pass
        if is_inputs_folder:
            run_device_scan_command(
                args, res_mon, getattr(dash, "use_ansi", False), folder_value=str(path),
                dry_run=bool(getattr(args, "dry_run", False)), force=bool(getattr(args, "force", False)),
            )
            return
        if not path.exists():
            give_up(f"Not found: {path}")

        if is_links_file(path):
            try:
                ok_cnt, bad_cnt, total_cnt = process_links_file(path, plan, dash, res_mon, cookies_file=args.cookies, output_arg=args.output, card=True)
            except RuntimeError as exc:
                give_up(str(exc))
            if total_cnt > 0 and ok_cnt == 0 and bad_cnt > 0:
                give_up(f"All {total_cnt} link(s) failed in {path.name}")
            return

        if path.is_dir():
            videos = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS)
            if not videos:
                give_up(f"No videos in this folder: {path}")
            if args.output and len(videos) > 1:
                give_up("An output file can be named for one video only, not for a folder.")
            began, films = time.monotonic(), []
            folder = sanitize_disk_name(path.name, fallback="batch")
            for i, vid in enumerate(videos, start=1):
                if not args.force and (duplicate := dedupe.find_duplicate(vid)) is not None:
                    ui.say("info", f"Already compressed: {vid.name} -> {duplicate.name}; skipped")
                    continue
                label = f"[{i}/{len(videos)}] {ascii_display(vid.stem, fallback=f'video_{i}')}"
                dst = target(folder, sanitize_disk_name(vid.stem, fallback=f"video_{i}"))
                a, b = compress(plan.job(vid, dst, label), card=False)
                films.append((ascii_display(vid.stem, fallback=f"video_{i}"), a, b))
            dash.close()
            ui.result_card(f"{len(videos)} videos", sum(f[1] for f in films), sum(f[2] for f in films), str(dst.parent), took=time.monotonic() - began, films=films)
            return

        if not args.force and (duplicate := dedupe.find_duplicate(path)) is not None:
            ui.say("info", f"Already compressed: {path.name} -> {duplicate.name}; skipped")
            return
        stem = sanitize_disk_name(path.stem, fallback="video")
        in_dir = inputs_root() / stem
        in_dir.mkdir(parents=True, exist_ok=True)
        src = in_dir / f"{stem}_original{path.suffix}"
        if src.resolve() != path:
            copy_patiently(path, src)
        dst = target(stem, stem)
        compress(plan.job(src, dst, ascii_display(path.stem, fallback="video")))
    finally:
        dash.close()


if __name__ == "__main__":
    main()
