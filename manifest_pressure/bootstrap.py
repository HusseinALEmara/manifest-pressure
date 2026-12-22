#!/usr/bin/env python3
"""startmf — Manifest Pressure Isolated Environment Checker & Auto-Installer (GPL-3.0).

Strictly self-contained inside ~/.manifest_pressure/:
- Python packages live inside ~/.manifest_pressure/venv
- Portable ffmpeg/ffprobe live inside ~/.manifest_pressure/bin (never touches system packages)
- Auto-repairs PATH priority so the isolated copy always takes precedence over old global installs
- Cleans up legacy non-isolated installs if detected

`ready` runs before every piece of work: it shows what it checked, and sets up by itself whatever is missing.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import NamedTuple

from manifest_pressure import settings, ui

HOME_DIR = Path.home() / ".manifest_pressure"
VENV_DIR = HOME_DIR / "venv"
BIN_DIR = HOME_DIR / "bin"

PYTHON_PACKAGES = [
    ("yt_dlp", "yt-dlp"),
    ("yt_dlp_ejs", "yt-dlp-ejs"),  # YouTube challenge solver scripts for the JS runtime
    ("pytubefix", "pytubefix"),
    ("numpy", "numpy"),
    ("cv2", "opencv-python"),
    ("zstandard", "zstandard"),
    ("PIL", "Pillow"),
    ("psutil", "psutil"),
]

WINDOWS_FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
# One fixed release with the same SVT-AV1 (4.3.0) the measurements were made with, checked by its SHA-256.
# It can use the graphics processor, which a fully static build cannot. The container uses the same release.
JELLYFIN_FFMPEG_URL = "https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v8.1.3-2/jellyfin-ffmpeg_8.1.3-2_portable_{}-gpl.tar.xz"
PORTABLE_FFMPEG = {  # (system, processor) -> (name in the address, SHA-256)
    ("linux", "x64"): ("linux64", "1df84d04c4322902dba81c290508cdf3d89524d210b9fe03154bea6c4e3bfbb6"),
    ("linux", "arm64"): ("linuxarm64", "6522585818059cc886363fb1dee86ac9b8579fec3b914337fb92974ef9eb9884"),
    ("darwin", "x64"): ("mac64", "d394180f1155f84857544a48a99869f5741ccc50c5a1f73d2797429a2b326448"),
    ("darwin", "arm64"): ("macarm64", "d898cc819e7c4e9219d6410ddbdaada0838f14bec6ff89e283639915394cb43f"),
}


NEEDED_ENCODERS = ("libsvtav1", "libopus", "aac")  # an ffmpeg without them cannot do the work
LOW_DISK_BYTES = 2 * 1024 ** 3
LOW_MEMORY_BYTES = 1024 ** 3


def in_container() -> bool:
    """Whether this copy runs from the ready-made container image.

    The image carries every tool already and its files are read-only for the user,
    so nothing may be installed, upgraded or removed there at run time."""
    return os.environ.get("MANIFEST_PRESSURE_CONTAINER") == "1"


def venv_scripts_dir() -> Path:
    return VENV_DIR / ("Scripts" if os.name == "nt" else "bin")


def ensure_local_bin_on_path() -> None:
    if BIN_DIR.exists():
        os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")


def check_local_ffmpeg() -> tuple[str | None, str | None]:
    """Check inside the isolated bin/ directory first, then fall back to PATH."""
    exe = ".exe" if os.name == "nt" else ""
    local_ff = BIN_DIR / f"ffmpeg{exe}"
    local_fp = BIN_DIR / f"ffprobe{exe}"
    if local_ff.exists() and local_fp.exists():
        return str(local_ff), str(local_fp)
    ensure_local_bin_on_path()
    return shutil.which("ffmpeg"), shutil.which("ffprobe")


def check_python_module(import_name: str) -> bool:
    try:
        __import__(import_name)
        return True
    except ImportError:
        return False


def repair_path_priority() -> None:
    """Ensure isolated venv Scripts/bin and ~/.manifest_pressure/bin are FIRST in User PATH."""
    target_dirs = [venv_scripts_dir(), BIN_DIR]
    if os.name == "nt":
        try:
            import ctypes
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_ALL_ACCESS) as key:
                try:
                    current, _ = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    current = ""
                existing = [p for p in current.split(";") if p.strip()]
                target_lowers = {str(d).lower() for d in target_dirs}
                cleaned = [p for p in existing if p.lower() not in target_lowers]
                updated = [str(d) for d in target_dirs] + cleaned
                if updated != existing:
                    winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, ";".join(updated))
                    # Notify Windows Explorer/CMD of environment update
                    HWND_BROADCAST = 0xFFFF
                    WM_SETTINGCHANGE = 0x001A
                    ctypes.windll.user32.SendMessageTimeoutW(
                        HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", 0x0002, 2000, None
                    )
                    print("  [FIXED  ] Moved isolated Manifest Pressure paths to front of User PATH.")
                else:
                    print("  [OK     ] Isolated PATH priority is correct.")
        except Exception as exc:
            print(f"  [NOTE   ] Could not auto-update Windows PATH: {exc}")
    else:
        export_line = 'export PATH="' + ":".join(str(d) for d in target_dirs) + ':$PATH"'
        marker = "# Manifest Pressure isolated CLI"
        for rc_name in (".bashrc", ".zshrc", ".profile"):
            rc = Path.home() / rc_name
            if rc.exists() or rc_name == ".profile":
                text = rc.read_text(encoding="utf-8", errors="ignore") if rc.exists() else ""
                if export_line not in text:
                    with open(rc, "a", encoding="utf-8") as f:
                        f.write(f"\n{marker}\n{export_line}\n")


def cleanup_legacy_global_install() -> None:
    """Detect and remove any old non-isolated manifest-pressure copy in system Python."""
    sys_py = shutil.which("python") or shutil.which("python3")
    if not sys_py:
        return
    try:
        # Avoid uninstalling ourselves if currently running inside the isolated venv
        if Path(sys_py).resolve() == Path(sys.executable).resolve() and str(VENV_DIR) in str(sys.executable):
            return
        res = subprocess.run(
            [sys_py, "-m", "pip", "show", "manifest-pressure"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and str(VENV_DIR).lower() not in res.stdout.lower():
            print("  [CLEANUP] Removing legacy global copy from system Python...")
            subprocess.run(
                [sys_py, "-m", "pip", "uninstall", "manifest-pressure", "-y"],
                capture_output=True,
                check=False,
            )
            print("  [OK     ] Legacy global copy removed.")
    except Exception:
        pass


def download_with_progress(url: str, dest: Path, label: str = "ffmpeg") -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ManifestPressure/1.0 (+https://github.com/HusseinALEmara)"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = downloaded / total * 100.0
                    filled = int(28 * downloaded / total)
                    bar = "#" * filled + "-" * (28 - filled)
                    sys.stdout.write(
                        f"\r  Downloading {label}: [{bar}] {pct:5.1f}% "
                        f"({downloaded/1e6:.1f}/{total/1e6:.1f} MB)"
                    )
                else:
                    sys.stdout.write(f"\r  Downloading {label}: {downloaded/1e6:.1f} MB")
                sys.stdout.flush()
    print()


def install_portable_ffmpeg() -> bool:
    """Download ffmpeg and ffprobe strictly into ~/.manifest_pressure/bin/ (Windows, macOS, Linux; x64 and ARM64)."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    system = platform.system().lower()

    if system == "windows":
        tmp_zip = BIN_DIR / "ffmpeg_portable.zip"
        try:
            print("  Downloading portable ffmpeg directly into isolated container (~/.manifest_pressure/bin)...")
            download_with_progress(WINDOWS_FFMPEG_URL, tmp_zip, "ffmpeg")
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                for member in zf.namelist():
                    base = Path(member).name.lower()
                    if base in ("ffmpeg.exe", "ffprobe.exe"):
                        with zf.open(member) as src, open(BIN_DIR / base, "wb") as dst:
                            shutil.copyfileobj(src, dst)
            return (BIN_DIR / "ffmpeg.exe").exists() and (BIN_DIR / "ffprobe.exe").exists()
        except Exception as exc:
            print(f"  [ERROR] Portable Windows ffmpeg download failed: {exc}")
            return False
        finally:
            tmp_zip.unlink(missing_ok=True)

    machine = platform.machine().lower()
    processor = "x64" if machine in ("x86_64", "amd64") else "arm64" if machine in ("arm64", "aarch64") else machine
    build = PORTABLE_FFMPEG.get((system, processor))
    if build:
        tmp_tar = BIN_DIR / "ffmpeg_portable.tar.xz"
        tools = [BIN_DIR / "ffmpeg", BIN_DIR / "ffprobe"]
        try:
            print("  Downloading portable ffmpeg directly into isolated container (~/.manifest_pressure/bin)...")
            download_with_progress(JELLYFIN_FFMPEG_URL.format(build[0]), tmp_tar, "ffmpeg")
            if hashlib.sha256(tmp_tar.read_bytes()).hexdigest() != build[1]:
                raise ValueError("the file is not the one that was published")
            with tarfile.open(tmp_tar, "r:xz") as tf:
                for member in tf.getmembers():
                    target = BIN_DIR / Path(member.name).name
                    if target in tools and member.isfile():
                        with tf.extractfile(member) as source, open(target, "wb") as out:
                            shutil.copyfileobj(source, out)
                        target.chmod(0o755)
            for tool in tools:  # an old system may refuse to run it
                subprocess.run([str(tool), "-version"], check=True, capture_output=True, timeout=60)
            return True
        except Exception as exc:
            print(f"  [ERROR] Portable ffmpeg could not be installed: {exc}")
            for tool in tools:
                tool.unlink(missing_ok=True)
        finally:
            tmp_tar.unlink(missing_ok=True)

    print("  [NOTE] Please install ffmpeg yourself, or run Manifest Pressure from its container (README, section 1).")
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def install_python_packages(pip_names: list[str]) -> bool:
    print(f"  Installing/updating inside isolated venv: {', '.join(pip_names)} ...")
    res = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", *pip_names], check=False)
    return res.returncode == 0



UPDATE_META_PATH = HOME_DIR / "last_update.json"
UPDATE_LOG_PATH = HOME_DIR / "last_update.log"


def is_auto_update_enabled() -> bool:
    return not in_container() and settings.load()["auto_update_tools"]


def _run_upgrade_all(quiet: bool = True) -> bool:
    pip_names = [pip_name for _imp, pip_name in PYTHON_PACKAGES]
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", *pip_names]
    if quiet:
        cmd.insert(4, "--quiet")
    try:
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(cmd, capture_output=quiet, text=True, check=False, timeout=180)
        ok = (res.returncode == 0)
        UPDATE_META_PATH.write_text(
            json.dumps({"last_check_ts": time.time(), "ok": ok, "packages": pip_names}, indent=2),
            encoding="utf-8",
        )
        if quiet:
            with open(UPDATE_LOG_PATH, "a", encoding="utf-8") as lf:
                status = "OK" if ok else f"FAIL({res.returncode})"
                lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] auto-update {status}: {', '.join(pip_names)}\n")
        return ok
    except Exception as exc:
        if quiet:
            try:
                with open(UPDATE_LOG_PATH, "a", encoding="utf-8") as lf:
                    lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] auto-update ERR: {exc}\n")
            except Exception:
                pass
        return False


def update_all_tools_now() -> bool:
    """Foreground update of all isolated Python tools (yt-dlp, numpy, opencv-python, zstandard, Pillow, psutil)."""
    pip_names = [p for _i, p in PYTHON_PACKAGES]
    print(f"Updating all isolated tools in background container: {', '.join(pip_names)} ...")
    ok = _run_upgrade_all(quiet=False)
    print("[OK] All tools are up to date!" if ok else "[WARN] Some tools could not be updated (check internet connection).")
    return ok


def auto_update_tools_background(force: bool = False, min_interval_sec: int = 3600) -> bool:
    """Start a non-blocking daemon thread to silently upgrade ALL isolated tools if enabled in settings."""
    import threading
    if not is_auto_update_enabled():
        return False
    if not force and UPDATE_META_PATH.exists():
        try:
            meta = json.loads(UPDATE_META_PATH.read_text(encoding="utf-8"))
            if (time.time() - float(meta.get("last_check_ts", 0.0))) < min_interval_sec:
                return False
        except Exception:
            pass
    t = threading.Thread(target=_run_upgrade_all, kwargs={"quiet": True}, daemon=True)
    t.start()
    return True


# --- Before every piece of work ---

class Check(NamedTuple):
    """One line of the check of the environment."""

    name: str
    state: str  # ready, set up now, attention or missing
    note: str = ""


def missing_packages() -> list[str]:
    """Names of the Python packages that are not installed. (Looked up, not loaded: loading all takes seconds.)"""
    return [pip_name for import_name, pip_name in PYTHON_PACKAGES if importlib.util.find_spec(import_name) is None]


def ffmpeg_state() -> tuple[str, str]:
    """(version, what is wrong with it). The second is empty when it can do everything that is needed."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return "", "not installed"
    try:
        version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=60, check=True).stdout.split()[2].split("-")[0]
        listed = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError, IndexError):
        return "", "does not start"
    lacking = [name for name in NEEDED_ENCODERS if f" {name} " not in listed]
    return version, f"cannot write {', '.join(lacking)}" if lacking else ""


def set_up_missing(packages: list[str], ffmpeg: bool) -> None:
    """Download what is missing, with a message that says what happens and why."""
    ui.menu("First use", "this happens once", [("Setting up", [
        "Manifest Pressure now downloads the tools it needs. Nothing has to be done by hand.",
        *ui.facts([("Needed", ", ".join([*packages, *(["ffmpeg (about 100 MB)"] if ffmpeg else [])])),
                   ("Goes into", f"{HOME_DIR} (nothing else on this computer is changed)")])])])
    if packages and not install_python_packages(packages):
        ui.say("error", "The packages could not be installed. Is there a connection to the internet?")
    if ffmpeg:
        install_portable_ffmpeg()
        ensure_local_bin_on_path()


def _update_note() -> str:
    if in_container():
        return "they come with a new container image"
    if not is_auto_update_enabled():
        return "switched off (Settings)"
    try:
        meta = json.loads(UPDATE_META_PATH.read_text(encoding="utf-8"))
        age = ui.fmt_wait(max(0.0, time.time() - float(meta["last_check_ts"])))
        return f"automatic, last one {age} ago" + ("" if meta.get("ok") else ", it failed and will be tried again")
    except (OSError, ValueError, KeyError, TypeError):
        return "automatic, not done yet"


def _writable(folder: Path) -> bool:
    probe = folder / f".write_test_{os.getpid()}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"x")
        probe.unlink()
        return True
    except OSError:
        return False


def _results_folder() -> Check:
    cfg = settings.load()
    path = settings.folder_path("results_folder", cfg)
    if _writable(path):
        return Check("Results folder", "ready", str(path))
    if cfg["results_folder"] and not in_container():  # this does not stop the program: Settings is where another one is chosen
        return Check("Results folder", "attention", f"nothing can be written to {path}: please choose another in Settings")
    return Check("Results folder", "missing", f"nothing can be written to {path}")


def check_environment(video: bool = True) -> list[Check]:
    """Look at everything the work needs, and set up what is missing. `video`: also try the graphics processor."""
    ensure_local_bin_on_path()
    packages = missing_packages()
    version, fault = ffmpeg_state()
    new_packages, new_ffmpeg = list(packages), bool(fault)
    may_install = not in_container() and (Path(sys.prefix) == VENV_DIR or not packages)
    if (packages or fault) and may_install:
        set_up_missing(packages, bool(fault))
        importlib.invalidate_caches()
        packages = missing_packages()
        version, fault = ffmpeg_state()

    def state(bad: bool, new: bool) -> str:
        return "missing" if bad else "set up now" if new else "ready"

    checks = [
        Check("Own folder", "ready" if _writable(HOME_DIR) else "missing", str(HOME_DIR)),
        _results_folder(),
        Check("Program parts", state(bool(packages), bool(new_packages)), f"not installed: {', '.join(packages)}" if packages else f"all {len(PYTHON_PACKAGES)} are installed"),
        Check("Video tool ffmpeg", state(bool(fault), new_ffmpeg), fault or f"version {version}, writes AV1, Opus and AAC"),
    ]
    if video and not fault:
        from manifest_pressure import gpu
        found = gpu.find_encoder()
        checks.append(Check("Graphics processor", "ready" if gpu.adapters() or found else "not needed",
                            gpu.short_name() + (f", writes {gpu.LABELS[found.codec]}" if found else ", cannot write video" if gpu.adapters() else "")))
    try:
        import psutil
        memory = psutil.virtual_memory()
        checks.append(Check("Free memory", "attention" if memory.available < LOW_MEMORY_BYTES else "ready",
                            f"{ui.fmt_size(memory.available)} of {memory.total / 1e9:.0f} GB" + (": please close other programs" if memory.available < LOW_MEMORY_BYTES else "")))
    except ImportError:
        pass
    free = shutil.disk_usage(Path.home()).free
    checks.append(Check("Free disk space", "attention" if free < LOW_DISK_BYTES else "ready", ui.fmt_size(free) + (": please make room" if free < LOW_DISK_BYTES else "")))
    checks.append(Check("Updates of the tools", "ready", _update_note()))
    return checks


_verdict = ""  # of the last check, for the live screen


def verdict() -> str:
    return _verdict


def ready(video: bool = True) -> bool:
    """Check the environment, show the result, and say whether the work can begin. Once for every start of the program."""
    global _verdict
    if _verdict:
        return True
    print(f"\n  {ui.paint('Checking the environment...', 'dim')}", flush=True)
    checks = check_environment(video)
    styles = {"ready": "good", "set up now": "accent", "missing": "bad", "attention": "warn"}
    rows = [(c.name, ui.paint(c.state, styles.get(c.state, "dim")), c.note) for c in checks]
    missing = [c.name for c in checks if c.state == "missing"]
    warned = [c.name for c in checks if c.state == "attention"]
    verdict = (f"The work cannot begin: {', '.join(missing).lower()}" if missing
               else f"The work can begin. Please look at: {', '.join(warned).lower()}" if warned else "Everything is ready")
    ui.menu("Environment", "checked before every use", [
        ("", ui.table(("Checked", "State", "Details"), rows, ui.panel_room())),
        ("", [ui.paint(verdict, "bad" if missing else "warn" if warned else "good")])])
    if missing:
        ui.say("error", "The container image is incomplete: build it again (README, section 2)." if in_container()
               else "Run `startmf`, or the launcher `start.bat` / `start.sh` of the downloaded folder, with a connection to the internet.")
        return False
    _verdict = "checked: please see " + ", ".join(warned).lower() if warned else "checked, everything ready"
    return True


def print_commands_menu() -> None:
    print()
    print("All required tools are installed and ready (isolated inside ~/.manifest_pressure/)!")
    print()
    print("Available commands (run from ANY terminal anywhere):")
    print("  startmf   -> Check/update isolated tools, clean old copies, and fix PATH")
    print("  mfpc      -> Compress video + audio (local file path or online URL)")
    print("  mfpp      -> Compress image to 10-bit AVIF")
    print("  mfpv           -> Compress voice/audio to Opus")
    print("  manifestplayer -> Built-in player (sound, and dropped frames painted back)")
    print("  mfpcut         -> List and cut the scenes of a compressed video (no re-encoding)")
    print()


def main() -> None:
    print("=== Manifest Pressure (startmf) — Isolated Tool Check ===")
    print(f"Container : {HOME_DIR}")
    print(f"Python    : {sys.version.split()[0]} ({sys.executable})\n")

    print("[1/3] Checking PATH priority & legacy global copies...")
    if in_container():
        print("  [OK     ] Running from the container image: nothing to repair.")
    else:
        cleanup_legacy_global_install()
        repair_path_priority()

    print("\n[2/3] Checking isolated tools & libraries...")
    missing_pip: list[str] = []
    for import_name, pip_name in PYTHON_PACKAGES:
        ok = check_python_module(import_name)
        print(f"  [{'OK' if ok else 'MISSING':7s}] {pip_name}")
        if not ok:
            missing_pip.append(pip_name)

    ff_path, fp_path = check_local_ffmpeg()
    print(f"  [{'OK' if ff_path else 'MISSING':7s}] ffmpeg" + (f" ({ff_path})" if ff_path else ""))
    print(f"  [{'OK' if fp_path else 'MISSING':7s}] ffprobe" + (f" ({fp_path})" if fp_path else ""))

    if not missing_pip and ff_path and fp_path:
        if auto_update_tools_background(force=True):
            print("\n  [AUTO-UPDATE] Updating all isolated tools quietly in the background...")
        print_commands_menu()
        return

    if in_container():
        print("\n[ERROR] The container image is incomplete. Build it again (see README, section 2).", file=sys.stderr)
        sys.exit(1)

    print("\n[3/3] Installing missing tools strictly inside isolated container...")
    if missing_pip:
        install_python_packages(missing_pip)
    if not ff_path or not fp_path:
        install_portable_ffmpeg()

    still_missing = [p for i, p in PYTHON_PACKAGES if not check_python_module(i)]
    ff2, fp2 = check_local_ffmpeg()
    if not ff2:
        still_missing.append("ffmpeg")
    if not fp2:
        still_missing.append("ffprobe")

    if still_missing:
        print(f"\n[WARNING] Still missing: {', '.join(still_missing)}")
        print("Check your internet connection and run: startmf")
        sys.exit(1)

    print_commands_menu()


if __name__ == "__main__":
    main()
