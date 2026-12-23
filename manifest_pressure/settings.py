"""Every setting of the tool, in one table: its name, its choices and its first value.

The file, the menu and every command read this table, so that a setting cannot be shown, saved or used in two different ways. What was
chosen once counts for every later start, until it is changed. A missing, old or unknown value falls back to the first one.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple

from manifest_pressure import ui

PATH = Path.home() / ".manifest_pressure" / "settings.json"
NEWEST_ENGINE = "v10"
ENGINES = {
    "v10": ("High quality", "small file, every frame, full size"),
    "v9": ("Smallest file", "every frame; 1080p is stored as 1600x900"),
    "v8": ("Every second frame", "for very slow connections"),
    "v7": ("Quick", "every frame, larger file"),
}
PROCESSORS = {
    "auto": ("Automatic", "every film is tried out; whoever keeps up with the engine's picture gets to write"),
    "both": ("Both together", "they share the parts of a film: much faster; an older one writes worse parts"),
    "gpu": ("Graphics processor only", "the fastest way to the same size; on an older one the whole film looks worse"),
    "cpu": ("Processor only", "the best picture at this size; the graphics processor rests"),
}
SPEEDS = {  # of engines 9 and 10; the older two are quick already
    "fast": ("Fast", "about half the time at the same size; the picture loses a little"),
    "normal": ("Best picture", "the engine takes its time: the best picture at this size"),
}
STRENGTHS = {  # measured with engine 10 (ALGORITHMS.md, section 6); engine 9 is near its limit already and hardly gets smaller
    "balanced": ("Balanced", "about a sixth of the original; the person stays clearer than the surroundings"),
    "smaller": ("Smaller file", "about a ninth of the original, and visibly softer"),
    "better": ("Better picture", "up to two fifths of the original, and sharper"),
}
ON_OFF = {True: ("On", ""), False: ("Off", "")}


class Setting(NamedTuple):
    name: str
    first: object
    choices: dict = {}  # value -> its name and a note
    numbers: tuple[int, int] = (0, -1)  # a number in this range may be typed as well
    unit: str = ""
    about: str = ""
    folder: bool = False


TABLE = {
    "engine": Setting("Engine", "auto", {"auto": ("Automatic", f"always the newest, now {NEWEST_ENGINE[1:]}"),
                                           **{tag: (f"{tag[1:]}, {name.lower()}", note) for tag, (name, note) in ENGINES.items()}}),
    "speed": Setting("Speed", "fast", SPEEDS, about="of engines 9 and 10"),
    "strength": Setting("Size or picture", "balanced", STRENGTHS, (20, 63), about="a number sets the strength exactly: lower = better and larger"),
    "processor": Setting("Who does the work", "auto", PROCESSORS),
    "default_format": Setting("File format", "mp4", {"mp4": (".mp4", "plays everywhere, AAC sound"), "mkv": (".mkv", "Opus sound")}),
    "sound": Setting("Sound of films", 48, {48: ("48 kilobits per second", "good for speech and films"), 32: ("32 kilobits per second", "the smallest"),
                                             96: ("96 kilobits per second", "for music"), 160: ("160 kilobits per second", "for concerts")},
                     (16, 320), "kilobits per second"),
    "noise": Setting("Camera noise", "auto", {"auto": ("Cleaned when needed", "noise costs much space and shows nothing"), "off": ("Never cleaned", "")}),
    "drop": Setting("Leave out pictures", False, {False: ("No", "every picture is kept"), True: ("Yes", "experimental, engine 9 only: smooth only in `manifestplayer`")}),
    "preset": Setting("Search effort", "auto", {"auto": ("Automatic", "follows the speed")}, (0, 12), about="for experts: lower = smaller and much slower"),
    "workers": Setting("Parts at the same time", "auto", {"auto": ("Automatic", "from the cores and the free memory")}, (1, 8), about="each needs about 3 GB of memory for 1080p"),
    "inputs_folder": Setting("Folder of originals", "", folder=True),
    "results_folder": Setting("Folder of results", "", folder=True),
    "auto_delete_original": Setting("Delete originals", False, {False: ("No", "originals are kept"), True: ("Yes", "the watcher deletes each one after a checked result")}),
    "preview": Setting("Preview while working", True, {True: ("On", "the finished beginning can be watched"), False: ("Off", "saves a few seconds for each part")}),
    "keep_days": Setting("Keep paused films", 7, numbers=(1, 365), unit="days", about="afterwards their finished parts are deleted; the originals stay"),
    "download_quality": Setting("Quality of downloads", 0, {0: ("The best", "that the free disk space allows"),
                                                             **{h: (f"Up to {h} lines", n) for h, n in ((2160, "4K"), (1440, ""), (1080, "Full HD"), (720, "HD"), (480, ""))}}),
    "auto_update_tools": Setting("Automatic updates", True, {True: ("On", "looked for at every start, at most once an hour"), False: ("Off", "the tools change only when you say so")}),
    "picture_strength": Setting("Pictures", "balanced", {"balanced": ("Balanced", ""), "smaller": ("Smaller file", "softer"), "better": ("Better picture", "larger")}, (10, 63),
                                about="a number sets the strength exactly: lower = better and larger"),
    "picture_noise": Setting("Noise of pictures", "clean", {"clean": ("Cleaned", ""), "off": ("Never cleaned", "")}),
    "recording": Setting("Sound files", "speech", {"speech": ("Speech", "24 kilobits per second"), "music": ("Music", "96 kilobits per second"),
                                                   "lowdelay": ("Low delay", "96 kilobits per second, for programs that play live")}),
    "recording_bitrate": Setting("Size of sound files", "auto", {"auto": ("Automatic", "follows the kind of sound")}, (6, 320), "kilobits per second"),
    "device_folder": Setting("Scan folder", "", folder=True,
                             about="empty = scan the folder of originals first; or one folder, or a .txt file with one folder path per line; only video, picture and sound files are taken, by their ending; a missing folder is created"),
    "device_auto": Setting("Scan at every start", True, {True: ("On", "the scan folder is processed first when mfpc opens"), False: ("Off", "only when asked")}),
    "device_txt": Setting("Scan: text files (.txt)", True, {True: ("On", "links and folder lists dropped in the folder of originals are taken automatically"),
                                                             False: ("Off", "text files in the folder of originals are left alone")}),
    "device_check_results": Setting("Scan: skip films already compressed", True,
                                    {True: ("On", "the results are searched by title and size, and the first 10 seconds are compared"),
                                     False: ("Off", "every media file is compressed again")}),
    "device_video": Setting("Scan: videos", True, {True: ("On", ""), False: ("Off", "")}),
    "device_images": Setting("Scan: pictures", True, {True: ("On", ""), False: ("Off", "")}),
    "device_audio": Setting("Scan: sound", True, {True: ("On", ""), False: ("Off", "")}),
    "device_delete_original": Setting("Scan: move originals to Recycle Bin", False, {False: ("No", "originals are kept"), True: ("Yes", "after a verified smaller result")}),
    "device_clean_inputs": Setting("Scan: old originals after", 30,
                                   {0: ("Never", "originals are kept for ever"),
                                    30: ("30 days", "moved to the Recycle Bin; the result stays"),
                                    60: ("60 days", "moved to the Recycle Bin; the result stays"),
                                    90: ("90 days", "moved to the Recycle Bin; the result stays")},
                                   about="an original whose result exists is removed after this time, and its link leaves the registry"),
}
GROUPS = {
    "Compression": ("engine", "speed", "strength", "processor", "default_format", "sound", "noise", "drop", "preset", "workers"),
    "Folders and watcher": ("inputs_folder", "results_folder", "auto_delete_original", "preview", "keep_days"),
    "Downloads and updates": ("download_quality", "auto_update_tools"),
    "Pictures and sound files": ("picture_strength", "picture_noise", "recording", "recording_bitrate"),
    "Folder scan": ("device_folder", "device_auto", "device_txt", "device_check_results", "device_video", "device_images", "device_audio", "device_delete_original", "device_clean_inputs"),
}
FOLDERS = {"inputs_folder": "ManifestPressure_Inputs", "results_folder": "ManifestPressure_Results"}


def allowed(key: str, value: object) -> bool:
    """Whether a setting may have this value. (True and 1 are the same to Python, but not here.)"""
    setting = TABLE[key]
    if setting.folder:
        return isinstance(value, str) and (not value or Path(value).is_absolute())
    if any(type(value) is type(choice) and value == choice for choice in setting.choices):
        return True
    return type(value) is int and setting.numbers[0] <= value <= setting.numbers[1]


def load() -> dict:
    """All settings. Entries of other versions stay in the file, untouched."""
    cfg = {key: setting.first for key, setting in TABLE.items()}
    try:
        raw = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if isinstance(raw, dict):
        cfg.update({key: value for key, value in raw.items() if key not in TABLE or allowed(key, value)})
    return cfg


def save(cfg: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PATH)


def reset() -> None:
    """Every setting back to its first value."""
    save({**load(), **{key: setting.first for key, setting in TABLE.items()}})


def engine(cfg: dict) -> str:
    """The engine for the next film: the newest one, unless another was chosen."""
    return NEWEST_ENGINE if cfg["engine"] == "auto" else cfg["engine"]


def words(key: str, cfg: dict) -> str:
    """The value of a setting, for people."""
    setting, value = TABLE[key], cfg[key]
    if setting.folder:
        if key == "device_folder" and not cfg[key]:
            return f"the folder of originals ({folder_path('inputs_folder', cfg)})"
        return str(folder_path(key, cfg))
    if key == "engine":
        return f"{engine(cfg)[1:]}, {ENGINES[engine(cfg)][0].lower()}" + (" (always the newest)" if value == "auto" else "")
    name = next((name for choice, (name, _note) in setting.choices.items() if type(choice) is type(value) and choice == value), "")
    return name.lower() if name else f"{value} {setting.unit}".strip()


# --- Folders ---

def folder_path(key: str, cfg: dict) -> Path:
    fixed = os.environ.get("MANIFEST_PRESSURE_CONTAINER") == "1"  # there only the two folders handed in reach the computer
    return Path(cfg[key]) if cfg[key] and not fixed else Path.home() / "Desktop" / FOLDERS[key]


def _root(key: str) -> Path:
    path = folder_path(key, load())
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # never somewhere else instead: the user would look in vain, and the watcher would take films it was not given
        raise OSError(exc.errno, f"{TABLE[key].name} (in Settings) cannot be used: {exc.strerror}", str(path)) from exc
    return path


def inputs_root() -> Path:
    return _root("inputs_folder")


def results_root() -> Path:
    return _root("results_folder")


def folder_fault(key: str, path: Path, cfg: dict) -> str:
    """Why a folder cannot be used; empty if it can. It is created and written to."""
    if key == "device_folder":
        if not path.is_absolute():
            return "please give the whole path, such as D:\\Media"
        if path.suffix.lower() == ".txt" and not path.is_dir():
            if path.is_file():
                return ""
            return f"that text list was not found: {path}"
        if path.exists() and not path.is_dir():
            return f"that is a file, not a folder: {path}"
        if path.resolve().parent == path.resolve():
            return "a drive root cannot be scanned; choose a folder on it instead"
        if any(part.lower() in {"windows", "system32", "syswow64", "winnt", "etc"} for part in path.resolve().parts if part.strip()):
            return "the operating system's own folders cannot be scanned"
        probe = path / f".write_test_{os.getpid()}"
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe.write_bytes(b"x")
            probe.unlink()
        except OSError as exc:
            return f"nothing can be written there ({exc.strerror or exc})"
        return ""
    if os.environ.get("MANIFEST_PRESSURE_CONTAINER") == "1":
        return "in the container the launcher chooses the folders (MANIFEST_PRESSURE_DIR)"
    if not path.is_absolute():
        return "please give the whole path, such as D:\\Films"
    other = folder_path(next(k for k in FOLDERS if k != key), cfg)
    if path == other or path in other.parents or other in path.parents:
        return "originals and results need folders outside of each other: the watcher would take results for new films"
    probe = path / f".write_test_{os.getpid()}"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"x")
        probe.unlink()
    except OSError as exc:
        return f"nothing can be written there ({exc.strerror or exc})"
    return ""


# --- Asking ---

def ask(key: str, cfg: dict) -> object | None:
    """Show the choices of one setting. Returns the new value, or None when nothing was chosen."""
    setting = TABLE[key]
    if setting.folder:
        if key == "device_folder":
            ui.menu(setting.name, "used from the next scan on", [("", ui.facts([("Now", words(key, cfg))], ui.panel_room())),
                                                                  *([("", [ui.paint(setting.about, "dim")])] if setting.about else [])])
            answer = ui.ask("Drag a folder or a .txt list here, or type its path; Enter = no change").strip('"').strip("'").strip()
            if not answer:
                return None
            path = Path(os.path.expandvars(os.path.expanduser(answer)))
            if fault := folder_fault(key, path, cfg):
                ui.say("warn", f"Not possible: {fault}")
                return None
            return str(path.resolve())
        ui.menu(setting.name, "used from the next film on", [("", ui.facts([("Now", words(key, cfg)), ("Usual place", str(folder_path(key, {key: ""})))], ui.panel_room()))])
        answer = ui.ask("Drag a folder here or type its path, `usual` = the usual place, Enter = no change").strip('"').strip("'").strip()
        if not answer:
            return None
        if answer.lower() == "usual":
            return ""
        path = Path(answer).expanduser()
        if fault := folder_fault(key, path, cfg):
            ui.say("warn", f"Not possible: {fault}")
            return None
        return str(path)
    low, high = setting.numbers
    by_letter = len(setting.choices) == 1  # (a number there is always the value itself)
    keys = {("a" if by_letter else str(i)): value for i, value in enumerate(setting.choices, start=1)}
    lines = ui.choice_lines([ui.Choice(k.upper(), *setting.choices[value], value == cfg[key]) for k, value in keys.items()]) if keys else ui.facts([("Now", words(key, cfg))])
    ui.menu(setting.name, "used from the next film on", [("", lines), *([("", [ui.paint(setting.about, "dim")])] if setting.about else [])])
    ways = [*(["A = automatic"] if by_letter else [f"1-{len(keys)}"] if keys else []), *([f"a number from {low} to {high}"] if high >= low else [])]
    answer = ui.ask(f"Choose: {', or '.join(ways)}; Enter = no change").lower()
    if answer in keys:
        return keys[answer]
    if answer.isdecimal() and allowed(key, int(answer)) and low <= int(answer) <= high:
        return int(answer)
    return None
