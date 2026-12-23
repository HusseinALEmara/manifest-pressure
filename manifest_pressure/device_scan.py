"""Scan one general folder for pictures, sound and video and compress them in place.

What is taken is decided by the file ending alone:
- video: VIDEO_EXTS, picture: IMAGE_EXTS, sound: AUDIO_EXTS.
- Every other file is left alone, whatever its name is.
- A file already stored in the result format (.avif picture, .opus sound) is left alone too.

The only places refused are a drive root (`C:\\`, `/`) and the operating system's own
folders (Windows, System32, WinNT, /etc). Nothing is refused because of a file's name.

Output stays beside the original as `<name>_compressed.<ext>`; the original is kept
unless `device_delete_original` is On, in which case it is moved to the Recycle Bin /
Trash only after the new file was checked to be smaller. A small registry remembers
what was already handled, so later scans do not do the same work twice.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from manifest_pressure import settings, ui

REGISTRY_PATH = Path.home() / ".manifest_pressure" / "device_registry.json"
FALLBACK_TRASH_DIR = Path.home() / ".manifest_pressure" / "trash"
PRUNE_DAYS = 7
SETTLED_SEC = 60.0  # a file written to less than a minute ago may still be copying or recording

VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".mts", ".m2ts",
    ".flv", ".wmv", ".mpg", ".mpeg", ".3gp", ".ogv", ".vob", ".mxf",
}
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".jfif", ".png", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".heif",
}
AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg", ".wma", ".aiff", ".aif",
}

# Only the operating system's own folders are refused (checked on whole path parts).
CRITICAL_DIRS = {"windows", "system32", "syswow64", "winnt", "etc"}

# Helper text files the tool itself writes; a folder list dropped in the folder of originals
# is any other `.txt` whose lines are existing absolute folder paths.
INBOX_HELPER_TXT = {"concat.txt", "fit.txt", "tags.txt", "preview_concat.txt"}


@dataclass
class ScanSummary:
    scanned: int = 0
    processed: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    dry_run: bool = False


def _now_ts() -> float:
    return time.time()


# --- Safety: drive root and the operating system's own folders only ---

def is_safe_folder(path: Path) -> bool:
    """Refuse only a drive root (`C:\\`, `/`) and critical operating-system folders."""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    if resolved.parent == resolved:  # `C:\\` or `/`
        return False
    parts = [part.lower().strip() for part in resolved.parts if part.strip()]
    return not any(part in CRITICAL_DIRS for part in parts)


# --- Choosing the folder(s) to scan ---

def _clean_path_text(value: object) -> str:
    """A path as pasted or dragged: quotes, spaces and `%USERPROFILE%` / `~` are understood."""
    raw = str(value or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1].strip()
    if not raw:
        return ""
    return os.path.expandvars(os.path.expanduser(raw)).strip()


def _read_folder_list(path: Path) -> list[Path]:
    """One absolute folder path per line; comments (`#`) and other text are ignored."""
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    out: list[Path] = []
    for line in lines:
        item = _clean_path_text(line)
        if not item or item.startswith("#"):
            continue
        out.append(Path(item))
    return out


def _folders_from_setting(value: str) -> list[Path]:
    """A plain folder path, or a `.txt` file with one folder path per line."""
    raw = _clean_path_text(value)
    if not raw:
        return []
    path = Path(raw)
    if path.suffix.lower() == ".txt" and not path.is_dir():
        return _read_folder_list(path)
    return [path]


def _candidate_folders_from_setting(value: str) -> tuple[list[tuple[Path, bool]], list[str]]:
    """`(path, may_be_created)` pairs from `device_folder`, plus clear problems."""
    raw = _clean_path_text(value)
    if not raw:
        return [], []
    path = Path(raw)
    if path.suffix.lower() == ".txt" and not path.is_dir():
        if not path.is_file():
            return [], [f"the text list was not found: {path}"]
        return [(item, False) for item in _read_folder_list(path)], []
    return [(path, True)], []


def _txt_files_below(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.startswith(".mp_work_"))
        base = Path(dirpath)
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() == ".txt":
                found.append(base / name)
    return found


def inputs_folder_candidate(cfg: dict, create: bool = True) -> tuple[Path | None, str]:
    """The tool's own folder of originals (`ManifestPressure_Inputs`), created when missing."""
    try:
        inbox = settings.folder_path("inputs_folder", {"inputs_folder": cfg.get("inputs_folder", "")})
    except (OSError, KeyError) as exc:
        return None, f"the folder of originals cannot be used ({exc})"
    inbox = inbox.expanduser()
    if not is_safe_folder(inbox):
        return None, f"refused (a drive root or a system folder): {inbox}"
    try:
        if inbox.exists() and not inbox.is_dir():
            return None, f"not a folder: {inbox}"
        if create and not inbox.exists():
            inbox.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"cannot be used: {inbox} ({exc.strerror or exc})"
    return inbox, ""


def _usable_folder(path: Path, may_create: bool) -> tuple[Path | None, str]:
    path = path.expanduser()
    if not is_safe_folder(path):
        return None, f"refused (a drive root or a system folder): {path}"
    try:
        if path.exists() and not path.is_dir():
            return None, f"not a folder: {path}"
        if not path.exists():
            if not may_create:
                return None, ""
            path.mkdir(parents=True, exist_ok=True)
        resolved = path.resolve()
    except OSError as exc:
        return None, f"cannot be used: {path} ({exc.strerror or exc})"
    if not resolved.is_dir():
        return None, ""
    return resolved, ""


def _inbox_folder_lists(cfg: dict) -> list[Path]:
    """Folder paths listed in `.txt` files dropped into the folder of originals.

    Nothing has to be copied into Settings: a text file such as `folders.txt` is read by
    itself. Lines with links (`http://`, `https://`), comments and unknown text are ignored.
    """
    if not bool(cfg.get("device_txt", True)):
        return []
    inbox, _problem = inputs_folder_candidate(cfg, create=False)
    if inbox is None or not inbox.is_dir():
        return []
    found: list[Path] = []
    for path in _txt_files_below(inbox):
        low = path.name.lower()
        if low in INBOX_HELPER_TXT or "cookie" in low:
            continue
        for candidate in _read_folder_list(path):
            if candidate.is_absolute() and candidate.is_dir() and is_safe_folder(candidate):
                found.append(candidate)
    return found


def _collect_folders(
    cfg: dict,
    include_inbox: bool = True,
    include_inputs_folder: bool = True,
) -> tuple[list[Path], list[str]]:
    """Usable folders to scan, in order, and why any named source was left out."""
    seen: set[Path] = set()
    folders: list[Path] = []
    problems: list[str] = []

    def add(candidate: Path | None) -> None:
        if candidate is None:
            return
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved not in seen:
            seen.add(resolved)
            folders.append(resolved)

    # The tool's own folder of originals is always the first place of the automatic scan.
    if include_inputs_folder:
        inbox, problem = inputs_folder_candidate(cfg, create=True)
        if inbox is not None and inbox.is_dir():
            add(inbox)
        elif problem:
            problems.append(problem)

    candidates, config_problems = _candidate_folders_from_setting(str(cfg.get("device_folder", "")))
    problems.extend(config_problems)
    if include_inbox:
        candidates += [(p, False) for p in _inbox_folder_lists(cfg)]
    for candidate, may_create in candidates:
        usable, problem = _usable_folder(candidate, may_create)
        if usable is not None:
            add(usable)
        elif problem:
            problems.append(problem)
    return folders, problems


def load_scan_folders(
    cfg: dict | None = None,
    include_inbox: bool = True,
    include_inputs_folder: bool = True,
) -> list[Path]:
    """Safe folders to scan: the folder of originals first, then `device_folder` and inbox `.txt` folder lists.

    A folder that is named by hand but does not exist yet is created and accepted, not refused.
    Only a drive root and the operating system's own folders are left out.
    """
    cfg = settings.load() if cfg is None else cfg
    folders, _problems = _collect_folders(cfg, include_inbox=include_inbox, include_inputs_folder=include_inputs_folder)
    return folders


def has_scan_folders(cfg: dict | None = None) -> bool:
    cfg = settings.load() if cfg is None else cfg
    folders, _problems = _collect_folders(cfg, include_inbox=True, include_inputs_folder=True)
    return bool(folders)


# --- Registry: what was already handled ---

def _file_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _file_sig(path: Path) -> tuple[int, int]:
    st = path.stat()
    return int(st.st_size), int(st.st_mtime)


def load_registry(path: Path | None = None) -> dict:
    target = REGISTRY_PATH if path is None else path
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "entries": {}}


def save_registry(data: dict, path: Path | None = None) -> None:
    target = REGISTRY_PATH if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def prune_registry(data: dict, now: float | None = None, prune_days: int = PRUNE_DAYS) -> int:
    """Forget entries whose file has been missing for `prune_days` days."""
    ts = _now_ts() if now is None else now
    cutoff = prune_days * 86400.0
    entries = data.get("entries", {})
    to_remove: list[str] = []
    for key, rec in entries.items():
        if Path(key).exists():
            rec.pop("missing_since", None)
            continue
        missing_since = rec.get("missing_since")
        if missing_since is None:
            rec["missing_since"] = ts
        elif ts - float(missing_since) >= cutoff:
            to_remove.append(key)
    for key in to_remove:
        entries.pop(key, None)
    return len(to_remove)


def should_skip_file(path: Path, data: dict, force: bool = False) -> bool:
    """Skip files already handled at the same size and time (results, unchanged originals, restored originals)."""
    rec = data.get("entries", {}).get(_file_key(path))
    if not rec:
        return False
    try:
        size, mtime = _file_sig(path)
    except OSError:
        return True
    if rec.get("size") != size or rec.get("mtime") != mtime:
        return False
    if rec.get("status") == "output_created":
        return True  # our own result file: never compress it again, even with --force
    if force:
        return False
    return rec.get("status") in {"done", "skipped_not_smaller", "trashed_original", "already_compressed"}


def mark_source_done(
    src: Path,
    output: Path | None = None,
    status: str = "done",
    registry_path: Path | None = None,
) -> None:
    """Remember a file that was finished somewhere else (for example a link download in inputs)."""
    try:
        size, mtime = _file_sig(src)
    except OSError:
        return
    path = REGISTRY_PATH if registry_path is None else registry_path
    reg = load_registry(path)
    rec: dict = {"size": size, "mtime": mtime, "status": status, "ts": _now_ts()}
    if output is not None:
        rec["output"] = str(output)
    reg.setdefault("entries", {})[_file_key(src)] = rec
    try:
        save_registry(reg, path)
    except OSError:
        return


def is_handled_by_scan(path: Path, registry_path: Path | None = None, force: bool = False) -> bool:
    """True when the folder scan already handled `path` (its own result, a finished source, or one already small)."""
    reg = load_registry(registry_path)
    return should_skip_file(path, reg, force=force)


def count_results_in(reg: dict) -> int:
    """How many results recorded in `reg` are still on the computer (a deleted one stops counting)."""
    outputs: set[str] = set()
    for key, rec in reg.get("entries", {}).items():
        if rec.get("status") not in {"output_created", "done", "trashed_original", "already_compressed"}:
            continue
        out = rec.get("output") or (key if rec.get("status") == "output_created" else "")
        if not out:
            continue
        try:
            p = Path(out)
            if p.exists() and p.stat().st_size > 0:
                outputs.add(str(p.resolve()))
        except OSError:
            continue
    return len(outputs)


def count_compressed_files(registry_path: Path | None = None) -> int:
    """The number the user sees: results made by the tool that are on this computer now."""
    return count_results_in(load_registry(REGISTRY_PATH if registry_path is None else registry_path))


def clean_old_links(days: int = 30, registry_path: Path | None = None, dry_run: bool = False) -> tuple[int, int]:
    """After `days`, remove the link of a finished original and put the original in the Recycle Bin.

    Only when its result still exists: the result is never lost. A file that cannot be moved
    keeps its link for the next try. Returns (links removed, originals moved).
    """
    if days <= 0:
        return 0, 0
    path = REGISTRY_PATH if registry_path is None else registry_path
    reg = load_registry(path)
    entries = reg.get("entries", {})
    now = _now_ts()
    removed = moved = 0
    for key, rec in list(entries.items()):
        if rec.get("status") not in {"done", "already_compressed", "trashed_original"}:
            continue
        result = rec.get("output")
        if not result or not Path(result).exists():
            continue  # the only copy must never be lost
        src = Path(key)
        try:
            made = float(rec.get("ts") or 0.0)
        except (TypeError, ValueError):
            made = 0.0
        if not made:
            try:
                made = min(Path(result).stat().st_mtime, src.stat().st_mtime if src.exists() else Path(result).stat().st_mtime)
            except OSError:
                continue
        if now - made < days * 86400.0:
            continue
        if src.exists() and src.is_file():
            if dry_run:
                moved += 1
            else:
                move_to_trash(src)
                if src.exists():
                    continue  # it could not be moved: keep the link and try next time
                moved += 1
        elif src.exists():
            continue  # a folder or something else is never deleted here
        if not dry_run:
            entries.pop(key, None)
        removed += 1
    if removed and not dry_run:
        save_registry(reg, path)
    return removed, moved


def count_pending_media(cfg: dict | None = None, settled_sec: float = SETTLED_SEC) -> int:
    """How many pictures, sound files or videos the scan would take now (no content check yet)."""
    cfg = settings.load() if cfg is None else cfg
    folders, _problems = _collect_folders(cfg, include_inbox=True, include_inputs_folder=True)
    if not folders:
        return 0
    reg = load_registry()
    found = iter_media(
        folders,
        include_images=bool(cfg.get("device_images", True)),
        include_audio=bool(cfg.get("device_audio", True)),
        include_video=bool(cfg.get("device_video", True)),
        settled_sec=settled_sec,
        skip_folders=_own_folders(cfg),
    )
    return sum(1 for _kind, path in found if not should_skip_file(path, reg))


# --- Moving an original to the Recycle Bin / Trash (never a hard delete) ---

def move_to_trash(target: Path) -> bool:
    if not target.exists():
        return True
    if os.name == "nt":
        ps_cmd = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{str(target).replace(chr(39), chr(39) * 2)}', "
            "'OnlyErrorDialogs', 'SendToRecycleBin')"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                capture_output=True, timeout=30, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0 and not target.exists():
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    elif sys.platform == "darwin":
        try:
            esc = str(target).replace('"', '\\"')
            r = subprocess.run(
                ["osascript", "-e", f'tell application "Finder" to delete POSIX file "{esc}"'],
                capture_output=True, timeout=30, check=False,
            )
            if r.returncode == 0 and not target.exists():
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        gio = shutil.which("gio")
        if gio:
            try:
                r = subprocess.run([gio, "trash", str(target)], capture_output=True, timeout=30, check=False)
                if r.returncode == 0 and not target.exists():
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
    try:
        FALLBACK_TRASH_DIR.mkdir(parents=True, exist_ok=True)
        dest = FALLBACK_TRASH_DIR / f"{int(_now_ts())}_{target.name}"
        shutil.move(str(target), str(dest))
        return not target.exists()
    except OSError:
        return False


# --- Finding media by file ending only ---

def _own_folders(cfg: dict) -> set[Path]:
    """The tool's results folder is never walked (its files are results, not new work).

    The folder of originals is not skipped: it is the main place the automatic scan works in.
    """
    out: set[Path] = set()
    for key in ("results_folder",):
        try:
            out.add(settings.folder_path(key, cfg).resolve())
        except (OSError, KeyError):
            continue
    return out


def iter_media(
    folders: list[Path],
    include_images: bool,
    include_audio: bool,
    include_video: bool,
    settled_sec: float = SETTLED_SEC,
    skip_folders: set[Path] | None = None,
) -> list[tuple[str, Path]]:
    """Walk the folders and return `(kind, path)` for files whose ending is an enabled media type."""
    now = _now_ts()
    skip = skip_folders or set()
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for root in folders:
        if not root.is_dir() or not is_safe_folder(root):
            continue
        try:
            if root.resolve() in skip:
                continue
        except OSError:
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            base = Path(dirpath)
            kept: list[str] = []
            for d in sorted(dirnames):
                if d.startswith(".") or d.startswith(".mp_work_"):
                    continue
                try:
                    if (base / d).resolve() in skip:
                        continue
                except OSError:
                    continue
                kept.append(d)
            dirnames[:] = kept
            for name in sorted(filenames):
                if name.startswith("."):
                    continue  # hidden files and our own .mp_tmp_* temporary files
                p = base / name
                ext = p.suffix.lower()
                if include_images and ext in IMAGE_EXTS:
                    kind = "image"
                elif include_audio and ext in AUDIO_EXTS and ext != ".opus":
                    kind = "audio"
                elif include_video and ext in VIDEO_EXTS:
                    kind = "video"
                else:
                    continue
                try:
                    st = p.stat()
                    key = p.resolve()
                except OSError:
                    continue
                if key in seen:
                    continue
                if st.st_size <= 0:
                    continue
                if settled_sec > 0 and now - st.st_mtime < settled_sec:
                    continue
                seen.add(key)
                found.append((kind, p))
    return found


# --- Finalising one file in place ---

def _remove_tmp(tmp_out: Path, src: Path) -> None:
    tmp_out.unlink(missing_ok=True)
    # `delivery.keep_source` may have put the kept source under the source's own ending instead
    alt = tmp_out.with_suffix(src.suffix)
    if alt != tmp_out:
        alt.unlink(missing_ok=True)


def _result_paths(src: Path, target_ext: str, reg: dict) -> tuple[Path, Path]:
    """The final `<name>_compressed.<ext>` and its hidden temporary file.

    A second source with the same name but another ending (clip.mp4 and clip.mkv) must not
    overwrite the first result, so an existing result that is not this file's own gets a number.
    """
    entries = reg.get("entries", {})
    recorded = str(entries.get(_file_key(src), {}).get("output") or "")
    if recorded:
        final_out = Path(recorded)
    else:
        final_out = src.with_name(f"{src.stem}_compressed{target_ext}")
        taken = set(entries)
        number = 2
        while final_out.exists() or _file_key(final_out) in taken:
            final_out = src.with_name(f"{src.stem}_compressed_{number}{target_ext}")
            number += 1
    tmp_out = src.with_name(f".mp_tmp_{final_out.stem}{target_ext}")
    return tmp_out, final_out


def _finalize_in_place(
    src: Path,
    tmp_out: Path,
    final_out: Path,
    delete_original: bool,
    reg: dict,
) -> tuple[bool, int, int]:
    """Keep `tmp_out` only when it is smaller; place it beside `src`, optionally trashing `src`."""
    orig_size, orig_mtime = _file_sig(src)
    if not tmp_out.exists() or tmp_out.stat().st_size <= 0:
        _remove_tmp(tmp_out, src)
        return False, orig_size, orig_size
    new_size = tmp_out.stat().st_size
    if new_size >= orig_size:
        _remove_tmp(tmp_out, src)
        reg["entries"][_file_key(src)] = {
            "size": orig_size, "mtime": orig_mtime, "status": "skipped_not_smaller", "ts": _now_ts(),
        }
        return False, orig_size, orig_size

    os.replace(tmp_out, final_out)
    _remove_tmp(tmp_out, src)
    trashed = move_to_trash(src) if delete_original else False
    status = "trashed_original" if trashed else "done"
    reg["entries"][_file_key(src)] = {
        "size": orig_size, "mtime": orig_mtime, "status": status, "output": str(final_out), "ts": _now_ts(),
    }
    out_size, out_mtime = _file_sig(final_out)
    reg["entries"][_file_key(final_out)] = {
        "size": out_size, "mtime": out_mtime, "status": "output_created", "ts": _now_ts(),
    }
    return True, orig_size, new_size


# --- One scan pass ---

def run_scan(
    video_runner: Callable[[Path, Path], tuple[int, int]] | None = None,
    folder_value: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    settled_sec: float = SETTLED_SEC,
    registry_path: Path | None = None,
    quiet: bool = False,
    progress: object | None = None,
) -> ScanSummary:
    """Scan the folders once and compress every media file found, by ending only.

    With no `folder_value`, the folder of originals (`ManifestPressure_Inputs`) is scanned first
    and created if missing, plus the configured scan folder and `.txt` folder lists in the inbox.
    With `folder_value`, that folder is scanned instead (and created if missing).

    `progress` is a live screen (anything with `update(**values)`): it is told how many results
    exist on the computer and how many were handled in this pass, after every file.
    """
    cfg = settings.load()
    if folder_value is not None:
        cfg = {**cfg, "device_folder": folder_value}
    explicit = folder_value is not None
    summary = ScanSummary(dry_run=dry_run)
    folders, problems = _collect_folders(
        cfg, include_inbox=not explicit, include_inputs_folder=not explicit,
    )
    if problems:
        for problem in problems:
            ui.say("warn", f"Scan folder: {problem}")
    if not folders:
        if not quiet:
            ui.say("warn", "No scan folder could be used. Set one in Settings -> Folder scan, or run: mfpc scan <folder>")
        return summary

    include_images = bool(cfg.get("device_images", True))
    include_audio = bool(cfg.get("device_audio", True))
    include_video = bool(cfg.get("device_video", True))
    candidates = iter_media(
        folders, include_images=include_images, include_audio=include_audio, include_video=include_video,
        settled_sec=settled_sec, skip_folders=_own_folders(cfg),
    )
    summary.scanned = len(candidates)
    if not candidates:
        if not quiet:
            ui.say("info", "Scan finished: no new pictures, sound or video found.")
        return summary

    reg_path = REGISTRY_PATH if registry_path is None else registry_path
    reg = load_registry(reg_path)
    if prune_registry(reg) and not dry_run:
        save_registry(reg, reg_path)
    clean_days = int(cfg.get("device_clean_inputs", 30) or 0)
    if clean_days and not dry_run:
        links_gone, originals_gone = clean_old_links(clean_days, reg_path)
        if links_gone:
            ui.say("info", f"Old originals moved to the Recycle Bin: {originals_gone}; links removed: {links_gone} (results kept)")
            reg = load_registry(reg_path)

    delete_orig = bool(cfg.get("device_delete_original", False))
    vid_ext = "." + str(cfg.get("default_format", "mp4")).lstrip(".")

    def publish() -> None:
        if progress is None:
            return
        try:
            progress.update(compressed_total=count_results_in(reg), compressed_now=summary.processed,
                            compressed_skipped=summary.skipped)
        except Exception:
            pass

    publish()

    def compress_image(src: Path, tmp: Path) -> None:
        from manifest_pressure import image as mp_image
        strength = cfg.get("picture_strength", "balanced")
        crf = mp_image.STRENGTHS.get(strength, strength) if isinstance(strength, str) else int(strength)
        mp_image.compress_one_image(src, tmp, crf=crf, no_denoise=cfg.get("picture_noise") == "off")

    def compress_audio(src: Path, tmp: Path) -> None:
        from manifest_pressure import audio as mp_audio
        app, default_kb = mp_audio.KINDS.get(str(cfg.get("recording", "speech")), ("voip", 24))
        rate = cfg.get("recording_bitrate", "auto")
        bitrate = f"{rate}k" if isinstance(rate, int) else f"{default_kb}k"
        mp_audio.compress_one_audio(src, tmp, bitrate=bitrate, app=app)

    if not quiet:
        ui.say("info", f"Scanning {len(folders)} folder(s) for pictures, sound and video (by file ending only)...")
    from manifest_pressure import dedupe
    check_results = bool(cfg.get("device_check_results", True))
    for kind, src in candidates:
        if should_skip_file(src, reg, force=force):
            summary.skipped += 1
            publish()
            continue
        if not force and dedupe.is_existing_result(src, cfg):
            # A result written beside its original (or in the results folder) is not new work.
            summary.skipped += 1
            publish()
            continue
        if not force and check_results:
            # The result files are the truth, not a `# DONE` line that can be lost:
            # title and size first, then the first 10 seconds of both are compared.
            duplicate = dedupe.find_duplicate(src, cfg=cfg)
            if duplicate is not None:
                summary.skipped += 1
                if dry_run:
                    ui.say("info", f"[DRY-RUN] ({kind}) {src} is already compressed: {duplicate}")
                else:
                    dedupe.mark_already_compressed(src, duplicate, reg_path)
                    reg = load_registry(reg_path)
                    ui.say("info", f"({kind}) {src.name}: already compressed ({duplicate.name}); skipped")
                publish()
                continue
        target_ext = ".avif" if kind == "image" else ".opus" if kind == "audio" else vid_ext
        tmp_out, final_out = _result_paths(src, target_ext, reg)
        if dry_run:
            ui.say("info", f"[DRY-RUN] ({kind}) {src} -> {final_out}")
            summary.processed += 1
            publish()
            continue
        if kind == "video" and video_runner is None:
            summary.skipped += 1
            continue
        try:
            if kind == "image":
                compress_image(src, tmp_out)
            elif kind == "audio":
                compress_audio(src, tmp_out)
            else:
                assert video_runner is not None
                video_runner(src, tmp_out)
            ok, before, after = _finalize_in_place(src, tmp_out, final_out, delete_orig, reg)
            save_registry(reg, reg_path)
            if ok:
                summary.processed += 1
                summary.bytes_before += before
                summary.bytes_after += after
                ui.say("ok", f"({kind}) {src.name} -> {final_out.name}: {before / 1024:.1f} KB -> {after / 1024:.1f} KB")
            else:
                summary.skipped += 1
                ui.say("info", f"({kind}) {src.name}: already small; original kept")
            publish()
        except KeyboardInterrupt:
            _remove_tmp(tmp_out, src)
            save_registry(reg, reg_path)
            raise
        except SystemExit as exc:
            _remove_tmp(tmp_out, src)
            save_registry(reg, reg_path)
            if exc.code == 130:  # paused by the user: let it stop the whole scan
                raise
            summary.failed += 1
            ui.say("error", f"Failed ({kind}) {src.name}")
            publish()
        except Exception as exc:
            _remove_tmp(tmp_out, src)
            save_registry(reg, reg_path)
            summary.failed += 1
            ui.say("error", f"Failed ({kind}) {src.name}: {exc}")
            publish()

    if not dry_run:
        save_registry(reg, reg_path)
    if not quiet or summary.processed or summary.failed or dry_run:
        verb = "would compress" if dry_run else "compressed"
        ui.say("ok", f"Scan finished: found={summary.scanned}, {verb}={summary.processed}, "
                     f"skipped={summary.skipped}, failed={summary.failed}")
    return summary
