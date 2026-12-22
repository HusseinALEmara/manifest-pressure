"""What the user sees and chooses: the live screen, the settings and the menus."""
from __future__ import annotations

import io
import json
import os
import types
from pathlib import Path

import pytest

from manifest_pressure import gpu, settings, ui, video

FULL = {
    "step": "[3/4] Compressing the parts of the film", "engine": "Engine 10, high quality, .mp4", "shared_by": "Who does the work: both together",
    "film": ("a film", "1920 x 1080", "30", "VP9", "23:55", "809.2 MB"), "pct": 45.6, "time_info": "10:54 of 23:55", "used": "40 minutes",
    "eta": "1 hour 15 minutes", "ready_at": "14:35", "pace": "5.8 seconds", "out_mb": "71.3 MB", "end_size": "143.0 MB, 82.3% smaller",
    "jobs": [ui.Job("Processor", "writes HEVC", "23 of 47", 23.1, "2 minutes", 98.0, "14"),
             ui.Job("Graphics processor", "reads and writes HEVC", "24 of 47", 71.0, "20 seconds", 35.0, "9")],
    "cpu_pct": 98.0, "core_pcts": [98.0, 97.0, 99.0, 98.0], "gpu_pct": 35.0, "ram_used": "1.2 GB", "ram_free": "2.2 GB of 8 GB",
    "disk_free": "4.9 GB", "environment": "checked, everything ready", "preview_file": "a_preview.mp4", "status": "2 of 47 parts are finished", "keys": "Ctrl+C pauses",
}
REPORT = ui.Report((1920, 1080), "VP9", (1600, 900), "AV1", 600.0, 1200.0, (ui.Work("Processor", "wrote AV1", 540.0, 900.0, 30, 96.0),
                                                                             ui.Work("Graphics processor", "read and wrote AV1", 300.0, 300.0, 10, None)))


class Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Terminal:
    out = Terminal()
    monkeypatch.setattr(ui, "sys", types.SimpleNamespace(stdout=out, stderr=out))
    monkeypatch.delenv("NO_COLOR", raising=False)
    return out


def sized(monkeypatch: pytest.MonkeyPatch, columns: int, lines: int = 40) -> None:
    monkeypatch.setattr(ui.shutil, "get_terminal_size", lambda *_a: os.terminal_size((columns, lines)))


@pytest.mark.parametrize("columns", [40, 60, 80, 200])
def test_no_line_is_wider_than_the_window(terminal: Terminal, monkeypatch: pytest.MonkeyPatch, columns: int) -> None:
    sized(monkeypatch, columns)
    dash = ui.LiveDashboard(use_ansi=True)
    dash.data.update(FULL, preview_file="x" * 300)
    assert all(ui.seen_width(line) <= columns for line in dash.lines())


def shown(lines: list[str]) -> str:
    return "\n".join(ui._ANSI.sub("", line) for line in lines)


def test_both_processors_and_what_they_do_are_shown_in_a_table(terminal: Terminal, monkeypatch: pytest.MonkeyPatch) -> None:
    sized(monkeypatch, 120, 30)
    dash = ui.LiveDashboard(use_ansi=True)
    dash.data.update(FULL)
    lines = dash.lines()
    text = shown(lines)
    assert len(lines) < 30  # the usual window of Windows shows everything
    assert "..." not in text and len({ui.seen_width(line) for line in lines}) == 1  # nothing is cut, and it fills the width
    heads = next(line for line in text.splitlines() if "Parts done" in line)
    works = [line for line in text.splitlines() if "writes HEVC" in line]
    assert len(works) == 2 and all([i for i, c in enumerate(line) if c == "│"] == [i for i, c in enumerate(heads) if c == "│"] for line in works)
    for word in ("Time left", "1 hour 15 minutes", "Work for one second of film", "Free disk space", "everything ready", "both together"):
        assert word in text


def test_a_low_window_keeps_the_progress(terminal: Terminal, monkeypatch: pytest.MonkeyPatch) -> None:
    sized(monkeypatch, 120, 20)
    dash = ui.LiveDashboard(use_ansi=True)
    dash.update(**FULL)
    assert dash._last_lines < 20 and "45.6%" in terminal.getvalue() and "14:35" in terminal.getvalue()


@pytest.mark.parametrize("columns", [50, 80, 120, 200])
def test_the_result_says_what_changed_and_who_did_it(terminal: Terminal, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], columns: int) -> None:
    sized(monkeypatch, columns)
    ui.result_card("a film", 100_000_000, 20_000_000, "C:/x.mp4", REPORT)
    text = shown(capsys.readouterr().out.splitlines())
    for word in ("100.0 MB", "20.0 MB", "80.0 MB saved, 80.0% smaller", "1920 x 1080", "1600 x 900", "VP9", "AV1", "5.0 times smaller", "10 minutes",
                 "90%", "75%", "50%", "25%", "96%", "C:/x.mp4"):
        assert word in text or columns == 50 and word[:20] in text, word
    assert all(len(line) <= columns for line in text.splitlines())
    place = "C:/Users/somebody/Desktop/ManifestPressure_Results/" + "a long name " * 12 + "end.mp4"  # it must be possible to copy it
    ui.result_card("a film", 100, 20, place)
    lines = shown(capsys.readouterr().out.splitlines()).splitlines()
    first = next(i for i, line in enumerate(lines) if "Saved as" in line)
    assert "".join(line[3:-2].replace("Saved as", "").replace(" ", "") for line in lines[first:-1]) == place.replace(" ", "")


def test_the_screen_is_redrawn_in_place_also_in_a_low_window(terminal: Terminal, monkeypatch: pytest.MonkeyPatch) -> None:
    sized(monkeypatch, 80, 10)
    dash = ui.LiveDashboard(use_ansi=True)
    dash.update(**FULL)
    dash.update(pct=50.0)
    assert dash._last_lines <= 9  # more would scroll, and every redraw would leave a copy behind
    assert f"\x1b[{dash._last_lines}A" in terminal.getvalue()
    dash.close()
    assert terminal.getvalue().count("\x1b[?25l") == terminal.getvalue().count("\x1b[?25h") == 1  # the cursor comes back


def test_an_old_console_gets_plain_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(ui, "sys", types.SimpleNamespace(stdout=out, stderr=out))
    monkeypatch.setattr("builtins.print", lambda *a, **_k: out.write(" ".join(map(str, a)) + "\n"))
    ui.result_card("a film", 100_000_000, 20_000_000, "C:/x.mp4", REPORT)
    dash = ui.LiveDashboard(use_ansi=False)
    dash.update(**FULL)
    dash.update(**FULL)  # the same percent again: not a second line
    out.flush()
    text = out.buffer.getvalue().decode("cp1252")
    assert "80.0% smaller" in text and "|" in text and "\x1b" not in text and text.count("Compressing") == 1


def test_words_for_numbers() -> None:
    assert [ui.fmt_wait(s) for s in (-1, 1, 30, 59.7, 240, 3600, 4500)] == [
        "working it out...", "1 second", "30 seconds", "1 minute", "4 minutes", "1 hour", "1 hour 15 minutes"]
    assert ui.fmt_speed(0.2) == "5.0 seconds" and ui.fmt_speed(0) == "measuring..."


# --- Menus ---

def answers(monkeypatch: pytest.MonkeyPatch, *given: str) -> None:
    waiting = iter(given)
    monkeypatch.setattr("builtins.input", lambda _q="": next(waiting))


@pytest.fixture
def saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings, "PATH", path)
    monkeypatch.setattr(video, "AUTO_STATE_PATH", tmp_path / "auto.json")
    return path


@pytest.mark.parametrize(("codec", "given", "result"), [("hevc", ("2", "fast"), ("auto", "fast")), ("hevc", ("3", ""), ("gpu", "normal")),
                                                         ("av1", ("2",), ("both", "normal"))])
def test_a_card_that_cannot_write_av1_is_warned_about_and_the_fast_setting_offered(
        saved: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], codec: str, given: tuple, result: tuple) -> None:
    monkeypatch.setattr(gpu, "find_encoder", lambda: gpu.Encoder("x", codec, (), "nv12"))
    answers(monkeypatch, *given)
    video.change_setting("processor", {**settings.load(), "speed": "normal"})
    cfg = settings.load()
    assert (cfg["processor"], cfg["speed"]) == result
    assert ("plainly worse" in capsys.readouterr().out) is (codec != "av1")


def test_the_main_menu_shows_the_computer_and_the_settings(saved: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(video, "load_registry", dict)
    monkeypatch.setattr(gpu, "adapters", lambda: ("Intel(R) HD Graphics 520",))
    answers(monkeypatch, "0")
    assert video.show_main_menu() == "0"
    out = capsys.readouterr().out
    assert "Intel HD Graphics 520" in out and "10, high quality (always the newest)" in out and "automatic" in out and "fast" in out
    # A change counts at once, and the menu shows it.
    saved.write_text(json.dumps({"engine": "v9", "processor": "both"}), encoding="utf-8")
    answers(monkeypatch, "0")
    video.show_main_menu()
    out = capsys.readouterr().out
    assert "9, smallest file" in out and "both together" in out
