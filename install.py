#!/usr/bin/env python3
"""Universal Cross-Platform Isolated Installer for Manifest Pressure.

1. Automatically removes any legacy non-isolated copy from system Python.
2. Creates/updates isolated virtual environment at ~/.manifest_pressure/venv.
3. Installs manifest-pressure + dependencies strictly inside the isolated venv.
4. Places isolated bin/Scripts directories at the FRONT of User PATH so they always win.
5. Runs startmf to verify/download portable ffmpeg strictly into ~/.manifest_pressure/bin.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME_DIR = Path.home() / ".manifest_pressure"
VENV_DIR = HOME_DIR / "venv"
BIN_DIR = HOME_DIR / "bin"


def venv_python() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def venv_scripts_dir() -> Path:
    return VENV_DIR / ("Scripts" if os.name == "nt" else "bin")


def remove_legacy_global_copy() -> None:
    """Remove any old manifest-pressure installed directly into system Python."""
    try:
        res = subprocess.run(
            [sys.executable, "-m", "pip", "show", "manifest-pressure"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and str(VENV_DIR).lower() not in res.stdout.lower():
            print("  Removing old global copy from system Python...")
            subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "manifest-pressure", "-y"],
                capture_output=True,
                check=False,
            )
            print("  Old global copy removed cleanly.")
    except Exception:
        pass


def main() -> None:
    system = platform.system()
    print("=== Manifest Pressure Universal Isolated Installer ===")
    print(f"System         : {system} {platform.release()}")
    print(f"Container Dir  : {HOME_DIR}\n")

    print("[Step 1/4] Cleaning any old non-isolated copy...")
    remove_legacy_global_copy()

    print("\n[Step 2/4] Preparing isolated Python environment...")
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    if not venv_python().exists():
        venv.EnvBuilder(with_pip=True).create(str(VENV_DIR))
        print("  Created new isolated environment.")
    else:
        print("  Existing isolated environment found (updating in place).")

    py = str(venv_python())
    print("\n[Step 3/4] Installing Manifest Pressure strictly inside container...")
    res = subprocess.run(
        [py, "-m", "pip", "install", "--upgrade", str(ROOT)],
        check=False,
    )
    if res.returncode != 0:
        print("[ERROR] Installation inside isolated environment failed.", file=sys.stderr)
        sys.exit(res.returncode)

    print("\n[Step 4/4] Verifying PATH priority and portable tools (startmf)...")
    subprocess.run([py, "-m", "manifest_pressure.bootstrap"], check=False)

    print("\n=== Setup Complete ===")
    print("Close this window, open a NEW terminal anywhere, and type:")
    print("  startmf   -> Check/update isolated tools & repair PATH")
    print("  mfpc      -> Compress video + audio (local file or URL)")
    print("  mfpp      -> Compress image (AVIF)")
    print("  mfpv      -> Compress audio/voice (Opus)")
    print("  mfpcut    -> List and cut the scenes of a compressed video")


if __name__ == "__main__":
    main()
