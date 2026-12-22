#!/usr/bin/env python3
"""Everything the terminal shows: the menus, the live screen and the result (GPL-3.0).

Everything stands in tables with headings, in whole words, over the full width of the window; where the window is
too narrow for a table, its columns are listed below each other. No package is needed. Colours and block characters are used only where the terminal can show them
(`NO_COLOR` is respected); a pipe or a log file gets plain text.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
from typing import NamedTuple

MAX_WIDTH = 150
LABEL_WIDTH = 20
GAP = " │ "  # between the columns of a table
STEPS = ("Find", "Download", "Compress", "Join")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_CODES = {"bold": "1", "dim": "90", "accent": "96", "good": "92", "warn": "93", "bad": "91"}
_PLAIN = str.maketrans({"█": "#", "░": "-", "─": "-", "│": "|", "┌": "+", "┐": "+", "└": "+", "┘": "+", "├": "+", "┤": "+",
                        "·": "-", "►": ">", "√": "+", "≈": "~"})


# --- Text ---

def _fancy() -> bool:
    """Whether block characters and dashes can be written to this output."""
    try:
        "█░─│┌┐└┘├┤·►√≈".encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def plain(text: str) -> str:
    return text if _fancy() else text.translate(_PLAIN)


def colours() -> bool:
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ


def paint(text: str, style: str) -> str:
    return f"\x1b[{_CODES[style]}m{text}\x1b[0m" if colours() else text


def seen_width(text: str) -> int:
    return len(_ANSI.sub("", text))


def fit(text: str, width: int) -> str:
    """Cut to the width of the screen, so that a line never wraps. Colour codes take no room."""
    if seen_width(text) <= width:
        return text
    out, room = "", max(1, width - 3)
    for part in re.split(f"({_ANSI.pattern})", text):
        if _ANSI.fullmatch(part):
            out += part
        elif room > 0:
            out += part[:room]
            room -= len(part[:room])
    return out + "..." + ("\x1b[0m" if colours() else "")


def screen_width() -> int:
    return max(40, min(MAX_WIDTH, shutil.get_terminal_size((100, 30)).columns - 1))


def fmt_time(seconds: float) -> str:
    if seconds < 0 or seconds != seconds:
        return "--:--"
    h, rem = divmod(int(round(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _count(number: int, word: str) -> str:
    return f"{number} {word}" + ("" if number == 1 else "s")


def fmt_wait(seconds: float) -> str:
    """A length of time in words: 1 hour 15 minutes, 4 minutes, 30 seconds."""
    if seconds < 0 or seconds != seconds:
        return "working it out..."
    if round(seconds) < 60:
        return _count(int(round(seconds)), "second")
    minutes = int(round(seconds / 60))
    if minutes < 60:
        return _count(minutes, "minute")
    return _count(minutes // 60, "hour") + (f" {_count(minutes % 60, 'minute')}" if minutes % 60 else "")


def fmt_size(size: float) -> str:
    return f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB" if size >= 1e5 else f"{size / 1e3:.1f} KB"


def fmt_speed(ratio: float) -> str:
    """Film seconds per real second -> the work that one second of film takes."""
    return "measuring..." if ratio <= 0 else f"{1 / ratio:.1f} seconds" if ratio < 10 else f"{1 / ratio:.2f} seconds"


def fmt_change(before: float, after: float) -> str:
    return f"{(after - before) / max(1.0, before) * 100:+.1f}%"


def draw_bar(pct: float, width: int, style: str = "accent") -> str:
    filled = int(round(width * max(0.0, min(100.0, pct)) / 100.0))
    return paint(plain("█" * filled), style) + paint(plain("░" * (width - filled)), "dim")


def rule() -> str:
    return "  " + paint(plain("─" * (screen_width() - 2)), "dim")


def row(label: str, value: str) -> str:
    return f"  {paint(label.ljust(LABEL_WIDTH), 'dim')}{plain(value)}"


# --- Tables ---

def pad(text: str, width: int) -> str:
    """Exactly this wide: cut or filled up."""
    text = fit(text, width) if width > 3 else text[:width]
    return text + " " * (width - seen_width(text))


def table(headings: tuple[str, ...], rows: list[tuple[str, ...]], width: int, keep: int = 30) -> list[str]:
    """A table over the whole width. Columns that do not fit beside each other are listed below each other.

    `keep`: a text up to this long is never cut to make the columns fit."""
    rows = [tuple(plain(cell) for cell in cells) for cells in rows]
    sizes = [max(len(head), *(seen_width(cells[i]) for cells in rows)) if rows else len(head) for i, head in enumerate(headings)]
    room = width - len(GAP) * (len(headings) - 1)
    if sum(sizes) > room:  # the widest columns give way first, but never below their heading
        least = [max(len(head), min(keep, size)) for head, size in zip(headings, sizes)]
        if sum(least) > room:
            label = min(max(len(head) for head in headings) + 2, width // 2)
            blocks = [[pad(paint(head, "dim"), label) + cell for head, cell in zip(headings, cells) if cell] for cells in rows]
            return [pad(line, width) for block in blocks for line in block]
        while sum(sizes) > room:
            widest = max((i for i in range(len(sizes)) if sizes[i] > least[i]), key=lambda i: sizes[i])
            sizes[widest] -= 1
    else:
        spare = room - sum(sizes)
        sizes = [size + spare // len(sizes) + (i < spare % len(sizes)) for i, size in enumerate(sizes)]
    gap = paint(plain(GAP), "dim")
    return [gap.join(pad(paint(cell, "dim") if line == 0 else cell, size) for cell, size in zip(cells, sizes))
            for line, cells in enumerate([headings, *rows])]


def panel(sections: list[tuple[str, list[str]]]) -> list[str]:
    """A frame with a heading over every section."""
    width = screen_width() - 1
    out = []
    for i, (heading, lines) in enumerate(sections):
        left, right = ("┌", "┐") if i == 0 else ("├", "┤")
        name = f" {heading.upper()} " if heading else ""
        out.append(paint(plain(f"{left}─"), "dim") + paint(name, "accent") + paint(plain("─" * (width - 3 - len(name)) + right), "dim"))
        out += [paint(plain("│ "), "dim") + pad(line, width - 4) + paint(plain(" │"), "dim") for line in lines]
    return [f" {line}" for line in [*out, paint(plain("└" + "─" * (width - 2) + "┘"), "dim")]]


def panel_room() -> int:
    """How wide a line inside a panel may be."""
    return screen_width() - 5


def beside(left: list[str], right: list[str], width: int) -> list[str]:
    """Two blocks of lines next to each other where there is room, otherwise one below the other."""
    half = (width - len(GAP)) // 2
    if half < 46:
        return [*left, "", *right]
    count = max(len(left), len(right))
    left, right = left + [""] * (count - len(left)), right + [""] * (count - len(right))
    return [pad(a, half) + paint(plain(GAP), "dim") + pad(b, half) for a, b in zip(left, right)]


# --- Menus ---

def heading(text: str, note: str = "") -> str:
    """The first line of a screen: its name on the left, a note on the right."""
    space = screen_width() - 2 - len(text) - len(note)
    return f"  {paint(text.upper(), 'bold')}{' ' * max(3, space)}{paint(plain(note), 'dim')}"


def title(text: str, note: str = "") -> None:
    print()
    print(fit(heading(text, note), screen_width() + 1))
    print(rule())


class Choice(NamedTuple):
    """One line of a menu."""

    key: str
    name: str
    note: str = ""
    picked: bool = False


def choice_lines(choices: list[Choice]) -> list[str]:
    wide = max(len(c.name) for c in choices) + 3
    return [f"{paint(plain('►'), 'good') if c.picked else ' '}{paint(c.key.rjust(2), 'accent')}   {c.name.ljust(wide)}{paint(plain(c.note), 'dim')}" for c in choices]


def facts(values: list[tuple[str, str]], width: int = 0) -> list[str]:
    """Lines of a name and its value. `width`: longer values go on in the next line instead of being cut."""
    wide = max(len(name) for name, _ in values) + 3
    out = []
    for name, value in values:
        value, room = plain(value), max(8, width - wide) if width else max(1, len(value))
        pieces = [value[i:i + room] for i in range(0, len(value), room)] or [""]
        out += [paint((name if i == 0 else "").ljust(wide), "dim") + piece for i, piece in enumerate(pieces)]
    return out


def menu(name: str, note: str, groups: list[tuple[str, list[str]]]) -> None:
    """Print a framed menu: a heading and lines for every group."""
    print()
    print(fit(heading(name, note), screen_width() + 1))
    for line in panel(groups):
        print(line)


def ask(question: str) -> str:
    return input(f"\n  {question} {plain('►')} ").strip()


def say(kind: str, text: str) -> None:
    """One line of news: `ok`, `info`, `warn` or `error` (errors go to stderr)."""
    style = {"ok": "good", "info": "accent", "warn": "warn", "error": "bad"}[kind]
    print(f"  {paint(f'[{kind.upper()}]', style)} {plain(text)}", file=sys.stderr if kind == "error" else sys.stdout)


# --- The result ---

class Work(NamedTuple):
    """What one of the processors did for a film."""

    who: str
    task: str
    seconds: float  # at work
    film: float  # seconds of film written
    parts: int
    load: float | None  # average, in percent


class Report(NamedTuple):
    """Everything the last screen says about a finished film."""

    picture: tuple[int, int]
    codec: str
    new_picture: tuple[int, int]
    new_codec: str
    seconds: float  # from the start to the delivery, over all sittings
    length: float  # of the film
    work: tuple[Work, ...]


def fmt_picture(size: tuple[int, int]) -> str:
    return f"{size[0]} x {size[1]}"


def result_card(name: str, before: int, after: int, saved: str, report: Report | None = None, took: float = 0.0, notes: tuple[str, ...] = (),
                films: list[tuple[str, int, int]] = ()) -> None:
    """What came out: the file before and after, the time, who did how much of the work, and where the file is."""
    room = panel_room()
    change = f"{fmt_size(before - after)} saved, {(before - after) / max(1, before) * 100:.1f}% smaller" if after < before else "not smaller"
    rows = [("File size", fmt_size(before), fmt_size(after), paint(change, "good" if after < before else "warn"))]
    if report:
        same = report.picture == report.new_picture
        rows += [("Picture size", fmt_picture(report.picture), fmt_picture(report.new_picture), "the same" if same else "stored smaller, shown in full size"),
                 ("Video format", report.codec, report.new_codec, "")]
        if report.length > 0:
            minute = 60 / report.length
            rows.append(("One minute of film", fmt_size(before * minute), fmt_size(after * minute), f"{before / max(1, after):.1f} times smaller"))
        took = report.seconds
    sections = [("Before and after", table(("", "Original film", "Compressed film", "Difference"), rows, room))]
    if films:
        sections.append(("Films", table(("Name", "Original size", "Compressed size", "Saved"),
                                        [(film, fmt_size(a), fmt_size(b), f"{(a - b) / max(1, a) * 100:.1f}%") for film, a, b in films], room)))
    if report and report.work:
        whole = max(0.001, report.seconds)
        sections.append(("Who did the work", table(
            ("Worker", "Task", "Time at work", "Share of time", "Film written", "Parts", "Average load"),
            [(w.who, w.task, fmt_wait(w.seconds) if w.seconds else "none", f"{min(100.0, w.seconds / whole * 100):.0f}%",
              f"{w.film / max(0.001, report.length) * 100:.0f}%", str(w.parts), f"{w.load:.0f}%" if w.load is not None else "not reported") for w in report.work], room)))
    end = [("Whole time", fmt_wait(took) + (f", {fmt_speed(report.length / took)} for one second of film" if report and report.length and took else ""))] if took > 0 else []
    sections.append(("Result", facts([*end, *(("Note", note) for note in notes), ("Saved as", saved)], room)))
    print()
    print(f"  {paint(plain('√ FINISHED'), 'good')}   {name}")
    for line in panel(sections):
        print(line)
    print()


# --- The live screen ---

class Job(NamedTuple):
    """One line of the table of who is at work."""

    who: str
    task: str
    part: str = ""  # "23 of 47"
    pct: float | None = None
    left: str = ""
    load: float | None = None
    done: str = ""


class LiveDashboard:
    """The screen during work. It is redrawn in place, and no line is ever longer than the terminal."""

    def __init__(self, use_ansi: bool) -> None:
        self.use_ansi = use_ansi
        self.lock = threading.Lock()
        self.data: dict = {"step": "[1/4] Starting", "pct": 0.0}
        self.report: Report | None = None  # filled when a film is finished
        self._last_lines = 0
        self._last_plain = ""
        self._cleared = False

    def clear_screen(self) -> None:
        """Remove the menu above the screen once the work begins."""
        with self.lock:
            if self._cleared:
                return
            self._cleared, self._last_lines = True, 0
            if self.use_ansi:
                sys.stdout.write("\x1b[2J\x1b[H\x1b[?25l")
                sys.stdout.flush()

    def update(self, **values: object) -> None:
        with self.lock:
            self.data.update(values)
            self._draw()

    def sections(self) -> list[tuple[str, list[str]]]:
        """The parts of the screen, as (heading, lines)."""
        d, room = self.data, panel_room()
        number, _, doing = str(d["step"]).partition("] ")
        at = len(STEPS) + 1 if d.get("finished") else int(number[1]) if number[1:2].isdigit() else 1
        pct = float(d.get("pct") or 0.0)
        out = []
        if d.get("film"):  # (name, then the columns)
            name, *film = d["film"]
            out.append(("Film", [plain(name), *table(("Picture size", "Pictures per second", "Video format", "Length", "File size"), [tuple(film)], room)]))

        steps = "    ".join(
            paint(plain(f"√ {name}"), "good") if i < at else paint(plain(f"► {name}"), "accent") if i == at else paint(f"  {name}", "dim")
            for i, name in enumerate(STEPS, start=1))
        progress = [steps, plain(doing or str(d["step"])), f"{draw_bar(pct, max(10, room - 8))} {pct:5.1f}%"]
        for group in ((("Done", "time_info"), ("Time used", "used"), ("Time left", "eta"), ("Ready at about", "ready_at")),
                      (("Work for one second of film", "pace"), ("Speed", "chunk_speed"), ("Size so far", "out_mb"), ("Size at the end", "end_size"))):
            numbers = [(head, str(d[key])) for head, key in group if d.get(key)]
            if numbers:
                progress += table(tuple(h for h, _ in numbers), [tuple(v for _, v in numbers)], room)
        out.append(("Progress", progress))

        jobs: list[Job] = d.get("jobs") or []
        if jobs:
            size = max(8, min(40, room - 104))
            out.append(("Who is at work", table(
                ("Worker", "Task", "Part", "Progress", "Time left", "Parts done", "Load"),
                [(j.who, j.task, j.part or "-", f"{draw_bar(j.pct, size)} {j.pct:3.0f}%" if j.pct is not None else "-", j.left or "-", j.done or "-",
                  f"{j.load:.0f}%" if j.load is not None else "") for j in jobs], room, keep=12)))
        if d.get("cpu_pct") is not None:
            cores = d.get("core_pcts") or []
            values = [("Load of every core" if len(cores) <= 8 else "Processor load",
                       "  ".join(f"{c:.0f}%" for c in cores) if 0 < len(cores) <= 8 else f"{d['cpu_pct']:.0f}% of {len(cores)} threads"),
                      *((head, str(d[key])) for head, key in (("Memory used by this work", "ram_used"), ("Free memory", "ram_free"), ("Free disk space", "disk_free"),
                                                              ("Environment", "environment")) if d.get(key))]
            out.append(("This computer", table(tuple(h for h, _ in values), [tuple(v for _, v in values)], room)))
        if d.get("compressed_total") is not None:
            out.append(("Compressed files", table(
                ("On this computer", "In this run", "Skipped"),
                [(str(d["compressed_total"]), str(d.get("compressed_now", 0)), str(d.get("compressed_skipped", 0)))],
                room)))
        notes = [(head, str(d[key])) for head, key in (("Now", "status"), ("Why", "why"), ("Preview", "preview_file"), ("Keys", "keys")) if d.get(key)]
        if notes:
            out.append(("Notes", facts(notes)))
        return out

    def lines(self) -> list[str]:
        """The whole screen as text."""
        d = self.data
        note = " · ".join(str(d[k]) for k in ("engine", "shared_by") if d.get(k))
        return [fit(line, screen_width()) for line in [heading("Manifest Pressure", note), *panel(self.sections())]]

    def _draw(self) -> None:
        if not self.use_ansi:
            self._draw_plain()
            return
        lines = self.lines()
        height = shutil.get_terminal_size((80, 24)).lines
        if len(lines) >= height:  # a window too low for everything: the least important parts go first, then the end
            sections = self.sections()
            for heading_ in ("This computer", "Film", "Notes"):
                sections = [s for s in sections if s[0] != heading_]
                lines = [lines[0], *(fit(line, screen_width()) for line in panel(sections))]
                if len(lines) < height:
                    break
            lines = lines[:max(1, height - 1)]
        left_over = max(0, self._last_lines - len(lines))
        text = f"\x1b[{self._last_lines}A" if self._last_lines else "\x1b[?25l"
        text += "".join(f"\r{ln}\x1b[K\n" for ln in lines) + "\r\x1b[K\n" * left_over
        text += f"\x1b[{left_over}A" if left_over else ""
        # The progress is in the window's title too, so it can be read from the taskbar.
        text += f"\x1b]0;{float(self.data.get('pct') or 0):.0f}% Manifest Pressure\x07"
        sys.stdout.write(text)
        sys.stdout.flush()
        self._last_lines = len(lines)

    def _draw_plain(self) -> None:
        """For a pipe or a log: one line per whole percent, not two a second."""
        d = self.data
        line = f"{d['step']} | {int(float(d.get('pct') or 0)):3d}%"
        if line != self._last_plain:
            self._last_plain = line
            extra = " | ".join(f"{head} {d[k]}" for head, k in (("done", "time_info"), ("time left", "eta"), ("size so far", "out_mb"), ("size at the end", "end_size")) if d.get(k))
            print(plain(f"{line} | {extra}" if extra else line), flush=True)

    def close(self) -> None:
        if self.use_ansi:
            sys.stdout.write("\x1b[?25h\x1b]0;\x07")
            sys.stdout.flush()
