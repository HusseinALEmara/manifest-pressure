#!/usr/bin/env python3
"""mfpv — Manifest Pressure Voice/Audio Compressor (GPL-3.0).

Upgrades:
- Saves inputs and outputs in the folders named in Settings (on the Desktop unless others were chosen).
- Disables Windows CMD QuickEdit Mode so accidental mouse clicks never freeze encoding.
- Supports single audio files AND whole folders (batch mode).
- Preserves Unicode/Arabic filenames on disk with ASCII-safe terminal labels.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from manifest_pressure import bootstrap, delivery, settings, ui
from manifest_pressure.settings import inputs_root, results_root

BIN_DIR = Path.home() / ".manifest_pressure" / "bin"
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma"}
KINDS = {"speech": ("voip", 24), "music": ("audio", 96), "lowdelay": ("lowdelay", 96)}  # how Opus listens, and kilobits per second
_ORIG_WIN_STDIN_MODE: int | None = None


def ensure_local_bin_on_path() -> None:
    if BIN_DIR.exists():
        os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")


def disable_windows_quick_edit() -> None:
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h_in = kernel32.GetStdHandle(-10)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h_in, ctypes.byref(mode)):
            _ORIG_WIN_STDIN_MODE = mode.value
            kernel32.SetConsoleMode(h_in, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


def restore_windows_quick_edit() -> None:
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt" or _ORIG_WIN_STDIN_MODE is None:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleMode(ctypes.windll.kernel32.GetStdHandle(-10), _ORIG_WIN_STDIN_MODE)
    except Exception:
        pass
    _ORIG_WIN_STDIN_MODE = None


def sanitize_disk_name(name: str, fallback: str = "audio") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:70].strip(" ._") if cleaned else fallback


def ascii_display(name: str, fallback: str = "audio") -> str:
    if all(ord(c) < 128 for c in name):
        return name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return cleaned[:45] if len(cleaned) >= 3 else fallback


def clean_input_path(raw: str) -> str:
    s = raw.strip()
    if s.startswith("& "):
        s = s[2:].strip()
    return s.strip('"').strip("'")


def compress_one_audio(src_orig: Path, dst: Path, bitrate: str, app: str) -> tuple[int, int]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src_orig),
        "-c:a", "libopus", "-application", app,
        "-b:a", bitrate,
        str(dst),
    ], check=True)
    try:
        delivery.check_whole(src_orig, dst, ("audio",))
    except RuntimeError as exc:
        dst.unlink(missing_ok=True)
        print(f"[ERROR] Not delivered: {exc}. The original is untouched; run the same command again.", file=sys.stderr)
        sys.exit(1)
    return src_orig.stat().st_size, delivery.keep_smaller(src_orig, dst).stat().st_size


def main() -> None:
    disable_windows_quick_edit()
    try:
        ensure_local_bin_on_path()
        ap = argparse.ArgumentParser(prog="mfpv", description="mfpv — Manifest Pressure Voice/Audio Compressor (Opus)")
        ap.add_argument("input", nargs="?", default=None, help="Input audio file or folder")
        ap.add_argument("output", nargs="?", default=None, help="Optional custom output path")
        ap.add_argument("--bitrate", default=None, help="Bitrate, such as 24k (default: the one in Settings)")
        ap.add_argument("--app", choices=["voip", "audio", "lowdelay"], default=None, help="voip = speech, audio = music, lowdelay = live (default: the one in Settings)")
        args = ap.parse_args()
        cfg = settings.load()
        args.app = args.app or KINDS[cfg["recording"]][0]
        usual = next(rate for app, rate in KINDS.values() if app == args.app)
        args.bitrate = args.bitrate or f"{usual if cfg['recording_bitrate'] == 'auto' else cfg['recording_bitrate']}k"

        if not bootstrap.ready(video=False):
            sys.exit(1)

        if not args.input:
            print("=== Manifest Pressure (mfpv) — Voice/Audio Compressor (Opus) ===")
            print("  1. Paste or drag & drop a local audio file OR a FOLDER of audio files.")
            print(f"  2. Inputs save to {inputs_root()}.")
            print(f"  3. Results save to {results_root()}.")
            print()
        raw_input = clean_input_path(args.input or input("Enter audio path or folder: "))
        if not raw_input:
            print("[ERROR] No path entered.", file=sys.stderr)
            sys.exit(1)
        src_path = Path(raw_input).expanduser().resolve()
        if not src_path.exists():
            print(f"[ERROR] Path not found: {src_path}", file=sys.stderr)
            sys.exit(1)

        if src_path.is_dir():
            files = sorted(p for p in src_path.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
            if not files:
                print(f"[ERROR] No supported audio files found in folder: {src_path}", file=sys.stderr)
                sys.exit(1)
            folder_disk = sanitize_disk_name(src_path.name, fallback="audio_batch")
            out_dir = results_root() / folder_disk
            out_dir.mkdir(parents=True, exist_ok=True)
            total_in = total_out = 0
            for i, aud in enumerate(files, start=1):
                lbl = ascii_display(aud.stem, fallback=f"audio_{i}")
                dst = out_dir / f"{sanitize_disk_name(aud.stem, fallback=f'audio_{i}')}_compressed.opus"
                print(f"[{i}/{len(files)}] Compressing audio: {lbl} ...")
                a, b = compress_one_audio(aud, dst, args.bitrate, args.app)
                total_in += a
                total_out += b
            pct = (total_out - total_in) / max(1, total_in) * 100.0
            print(f"\nBatch Done ({len(files)} audio files)! {total_in/1024:.1f} KB -> {total_out/1024:.1f} KB ({pct:+.1f}%)")
            print(f"Saved in: {out_dir}")
            return

        disk_stem = sanitize_disk_name(src_path.stem, fallback="audio")
        disp_stem = ascii_display(src_path.stem, fallback="audio")
        if args.output:
            dst = Path(args.output).expanduser().resolve()
            src = src_path
        else:
            in_dir = inputs_root() / disk_stem
            in_dir.mkdir(parents=True, exist_ok=True)
            src = in_dir / f"{disk_stem}_original{src_path.suffix}"
            if src.resolve() != src_path:
                shutil.copy2(src_path, src)
            out_dir = results_root() / disk_stem
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"{disk_stem}_compressed.opus"

        print(f"Compressing audio: {disp_stem} ...")
        a, b = compress_one_audio(src, dst, args.bitrate, args.app)
        print(f"\nDone (mfpv)! Original: {a/1024:.1f} KB -> Compressed: {b/1024:.1f} KB ({(b-a)/max(1,a)*100:+.1f}%){delivery.kept_note(a, b)}")
        print(f"Saved in: {dst.parent}")
    except KeyboardInterrupt:
        print("\n[CANCELLED] Interrupted by user.")
        sys.exit(130)
    except OSError as exc:
        ui.say("error", f"The system refused: {exc.strerror or exc}" + (f" ({exc.filename})" if exc.filename else ""))
        sys.exit(1)
    finally:
        restore_windows_quick_edit()


if __name__ == "__main__":
    main()
