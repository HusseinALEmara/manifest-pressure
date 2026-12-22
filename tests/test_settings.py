"""What is chosen in Settings is saved, shown and used; everywhere, and at every later start."""
from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

import pytest

from manifest_pressure import audio, bootstrap, gpu, image, settings, video


@pytest.fixture(autouse=True)
def file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(video, "AUTO_STATE_PATH", tmp_path / "auto.json")
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(video, "COOKIES_PATH", tmp_path / "cookies.txt")
    # never touch the real folder of originals from a test (the automatic scan looks in it)
    real_folder_path = settings.folder_path
    monkeypatch.setattr(settings, "folder_path",
                        lambda key, cfg: tmp_path / "Inputs" if key == "inputs_folder" else real_folder_path(key, cfg))
    monkeypatch.setattr(gpu, "find_encoder", lambda: None)
    monkeypatch.delenv("MANIFEST_PRESSURE_CONTAINER", raising=False)
    return tmp_path / "settings.json"


def answers(monkeypatch: pytest.MonkeyPatch, *given: str) -> None:
    waiting = iter(given)
    monkeypatch.setattr("builtins.input", lambda _q="": next(waiting))


def args(*words: str):
    return video.build_parser().parse_args(words)


def test_every_setting_has_a_page_and_first_values_that_are_allowed() -> None:
    pages = [key for keys in settings.GROUPS.values() for key in keys]
    assert sorted(pages) == sorted(settings.TABLE)
    cfg = settings.load()
    assert all(settings.allowed(key, setting.first) and settings.words(key, cfg) for key, setting in settings.TABLE.items())


def test_the_fast_newest_engine_is_the_first_choice(file: Path) -> None:
    plan = video.plan_for(args())
    assert plan == video.Plan() and plan.engine == "v10" == max(settings.ENGINES, key=lambda e: int(e[1:])) and plan.fast
    # Also with a file of an older version, with nonsense, and with a file that is no settings at all. Nothing in it is lost.
    for text in ('{"default_engine": "v9", "universal_launch": true}', '{"speed": "warp", "engine": 5, "sound": true, "keep_days": 0, "preview": 1}', "not json", "[]"):
        file.write_text(text, encoding="utf-8")
        assert video.plan_for(args()) == video.Plan()
    file.write_text('{"default_engine": "v9", "universal_launch": true}', encoding="utf-8")
    settings.save({**settings.load(), "speed": "normal"})
    saved = json.loads(file.read_text(encoding="utf-8"))
    assert saved["universal_launch"] is True and saved["default_engine"] == "v9" and saved["speed"] == "normal"


def choose(monkeypatch: pytest.MonkeyPatch, key: str, *given: str) -> None:
    """Open Settings as a user does, and answer the question about one setting."""
    page, keys = next((str(i), keys) for i, keys in enumerate(settings.GROUPS.values(), start=1) if key in keys)
    answers(monkeypatch, page, str(keys.index(key) + 1), *given, "0", "0")
    assert video.open_settings_menu(args()) is False


@pytest.mark.parametrize(("key", "given", "value", "field", "wanted"), [
    ("engine", "3", "v9", "engine", "v9"),
    ("speed", "2", "normal", "fast", False),
    ("strength", "2", "smaller", "shift", 3),
    ("strength", "42", 42, "shift", None),  # a number is exact, also the one that means "automatic" on the command line
    ("processor", "4", "cpu", "mode", "cpu"),
    ("default_format", "2", "mkv", "fmt", "mkv"),
    ("sound", "3", 96, "audio", "96k"),
    ("sound", "64", 64, "audio", "64k"),
    ("noise", "2", "off", "no_denoise", True),
    ("preset", "4", 4, "preset", 4),
    ("workers", "2", 2, "workers", 2),
    ("preview", "2", False, "preview", False),
    ("auto_delete_original", "yes", True, "delete_original", True),
])
def test_what_is_chosen_is_used_at_the_next_start(file: Path, monkeypatch: pytest.MonkeyPatch, key: str, given: str, value: object, field: str, wanted: object) -> None:
    choose(monkeypatch, key, given)
    assert json.loads(file.read_text(encoding="utf-8"))[key] == value
    assert getattr(video.plan_for(args()), field) == wanted
    choose(monkeypatch, key, *(["1"] if key != "auto_delete_original" else [""]))  # (that one is simply switched off again)


def test_wrong_answers_change_nothing(file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for key, given in (("engine", "11"), ("speed", ""), ("strength", "99"), ("sound", "-5"), ("preset", "13"), ("keep_days", "0"), ("auto_delete_original", "y"),
                       ("workers", "two"), ("processor", "9"), ("preview", "\u0662\u0663")):
        choose(monkeypatch, key, given)
        assert not file.exists(), key
    assert capsys.readouterr().out.count("Nothing was changed") == 10


def test_first_values_come_back_only_after_yes(file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first_values_page = str(len(settings.GROUPS) + 1)  # (the "First values" page comes after every group)
    choose(monkeypatch, "speed", "2")
    answers(monkeypatch, first_values_page, "", "0")
    video.open_settings_menu(args())
    assert settings.load()["speed"] == "normal"
    answers(monkeypatch, first_values_page, "yes", "0")
    video.open_settings_menu(args())
    assert settings.load() == {key: setting.first for key, setting in settings.TABLE.items()}


def test_the_command_line_wins_over_settings(file: Path) -> None:
    file.write_text(json.dumps({"engine": "v9", "processor": "both", "default_format": "mkv", "speed": "normal", "strength": "smaller", "sound": 96, "workers": 3,
                                "drop": True, "preset": 5, "auto_delete_original": True}), encoding="utf-8")
    plan = video.plan_for(args("auto", "1"))
    assert plan[:4] == ("v9", "mkv", "both", False) and (plan.shift, plan.audio, plan.workers, plan.drop, plan.preset) == (3, "96k", 3, True, 5)
    assert plan.delete_original is False and video.plan_for(args()).delete_original is True  # a command deletes only when told to
    plan = video.plan_for(args("a.mp4", "--v10", "--cpu", "--format", "mp4", "--speed", "fast", "--crf", "50", "--audio", "32k", "--workers", "0"))
    assert plan == video.Plan(mode="cpu", crf=50, audio="32k", drop=False)
    assert video.plan_for(args("a.mp4", "--speed", "fast", "--preset", "7"))[3:7] == (False, 42, 3, 7)  # an effort given by hand is used as it is


def test_nothing_is_asked_after_the_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    film = tmp_path / "film.mp4"
    film.write_bytes(b"x")
    began: list[tuple] = []
    monkeypatch.setattr(video, "compress_input", lambda given, _args, plan, *_: began.append((given, plan)))
    monkeypatch.setattr(bootstrap, "ready", lambda: True)
    monkeypatch.setattr(bootstrap, "auto_update_tools_background", lambda: None)
    monkeypatch.setattr(sys, "argv", ["mfpc"])
    answers(monkeypatch, "1", str(film))  # a further question would end the test
    video.main()
    settings.save({**settings.load(), "engine": "v9", "default_format": "mkv"})
    answers(monkeypatch, "1", str(film))
    video.main()
    assert began == [(str(film), video.Plan()), (str(film), video.Plan(engine="v9", fmt="mkv"))]
    assert "9, smallest file" in capsys.readouterr().out  # what will be done is shown beside the question for the film


@pytest.mark.parametrize("columns", [60, 80, 120, 200])
def test_every_page_fits_the_window(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], columns: int) -> None:
    monkeypatch.setattr(video.ui.shutil, "get_terminal_size", lambda *_a: os.terminal_size((columns, 30)))
    for page, keys in [("", ())] + [(str(i), keys) for i, keys in enumerate(settings.GROUPS.values(), start=1)]:
        for pick in ("", *(str(i) for i in range(1, len(keys) + 1))):
            answers(monkeypatch, *([page] if page else []), *([pick, ""] if pick else []), *(["0"] if page else []), "0")
            video.open_settings_menu(args())
            lines = capsys.readouterr().out.splitlines()
            assert max(len(line) for line in lines if line.startswith(" \u2502")) < columns  # (a plain sentence may go on in the next line)
            if columns >= 120:
                for screen in "\n".join(lines).split("\u2514")[:-1]:
                    assert screen.count("\n") <= 28


# --- Folders ---

def test_other_folders_are_used_and_a_bad_one_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "file").write_text("x")
    for bad in ("films", str(tmp_path / "file" / "films")):
        choose(monkeypatch, "results_folder", bad)
        assert settings.load()["results_folder"] == ""
    choose(monkeypatch, "results_folder", f'"{tmp_path / "my results"}"')  # as dragged into the window
    assert settings.results_root() == tmp_path / "my results"
    choose(monkeypatch, "inputs_folder", str(tmp_path))  # the watcher would take every result for a new film
    assert settings.load()["inputs_folder"] == "" and "outside of each other" in capsys.readouterr().out
    choose(monkeypatch, "results_folder", "usual")
    assert settings.load()["results_folder"] == ""


def test_a_folder_that_went_away_is_named_and_never_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "file").write_text("x")
    gone = tmp_path / "file" / "results"
    settings.save({**settings.load(), "results_folder": str(gone)})
    with pytest.raises(OSError, match="Settings"):
        settings.results_root()
    check = bootstrap._results_folder()
    assert check.state == "attention" and str(gone) in check.note  # the program opens: Settings is where it is put right
    monkeypatch.setattr(settings, "inputs_root", lambda: tmp_path)
    video.run_auto_watch(video.Plan, once=True)
    assert "Waiting" in capsys.readouterr().out


def test_in_the_container_the_launcher_chooses_the_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANIFEST_PRESSURE_CONTAINER", "1")
    cfg = {**settings.load(), "results_folder": str(tmp_path)}
    assert settings.folder_path("results_folder", cfg).name == "ManifestPressure_Results" and settings.folder_fault("results_folder", tmp_path, cfg)


# --- Paused films ---

BEGUN = {"v10": False, "v9": False, "v8": False, "preset": 8, "crf": 42, "audio": "48k", "no_denoise": False, "device": "cpu"}  # as 8.3.1 saved it


def test_a_film_begun_by_an_older_version_keeps_all_it_was_begun_with() -> None:
    plan = video.Plan(engine="v7", fast=False, shift=3, no_denoise=True)
    job = video.as_begun(plan.job(Path("a"), Path("b"), "x"), BEGUN)
    assert (job["shift"], job["crf"], job["preset"], job["no_denoise"], job["device"], job["fast"], job["drop"]) == (0, 42, 8, False, "cpu", False, False)
    assert video.differences(BEGUN, plan.job(Path("a"), Path("b"), "x")) == [("processor only", "automatic"), ("balanced", "smaller file"), ("noise cleaned", "noise kept")]
    assert video.differences(BEGUN, video.Plan(engine="v7", fast=False, mode="cpu", audio="96k").job(Path("a"), Path("b"), "x")) == []  # the sound is written at the end
    assert [video.mode_of({"device": d}) for d in ("cuda", "qsv", "none", "both")] == ["gpu", "gpu", "auto", "both"]


@pytest.mark.parametrize(("answer", "resumed"), [("", True), ("1", True), ("2", False)])
def test_only_continue_a_paused_film_asks_about_other_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, resumed: bool) -> None:
    work = tmp_path / ".mp_work_film"
    work.mkdir()
    (tmp_path / "a.mp4").write_bytes(b"x")
    ran: list[tuple] = []
    monkeypatch.setattr(video, "run_job", lambda job, _dash, _mon, resume, plan, **_k: ran.append((resume, job["device"], job["shift"], job["v10"], job["video_id"])) or (1, 1))
    video.upsert_job({**BEGUN, "v10": True, "fast": True, "src": str(tmp_path / "a.mp4"), "dst": str(tmp_path / "b.mp4"), "work_dir": str(work), "last_seg": 3,
                      "total_segs": 9, "video_id": "abc"})
    settings.save({**settings.load(), "strength": "better"})
    monkeypatch.setattr(video.sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
    video.continue_job(None, None, args("work"))  # nobody there to ask: nothing is thrown away
    monkeypatch.setattr(video.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    answers(monkeypatch, answer)
    video.continue_job(None, None, args("work"))
    as_it_was = (True, "cpu", 0, True, "abc")
    assert ran == [as_it_was, as_it_was if resumed else (False, "auto", -5, True, "abc")]
    assert work.exists() is resumed and bool(video.load_registry()) is resumed


# --- Downloads, pictures, sound ---

def test_downloads_stay_below_the_chosen_quality() -> None:
    class Offers:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *_a) -> None:
            return None

        def process_ie_result(self, _info: dict, download: bool) -> dict:
            return {"format_id": self.opts["format"], "filesize": 1000}

    offers = types.SimpleNamespace(YoutubeDL=Offers)
    assert video.plan_youtube_quality(offers, {}, {}, 10**12)[0] is None
    assert video.plan_youtube_quality(offers, {}, {}, 10**12, 1080)[0] == 1080


@pytest.mark.parametrize(("saved", "words", "wanted"), [({}, (), (34, False)), ({"picture_strength": "smaller", "picture_noise": "off"}, (), (39, True)),
                                                         ({"picture_strength": 50}, (), (50, False)), ({"picture_strength": "better"}, ("--crf", "30"), (30, False))])
def test_pictures_follow_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: dict, words: tuple, wanted: tuple) -> None:
    assert run_tool(image, "compress_one_image", tmp_path / "a.png", saved, words, monkeypatch) == wanted


@pytest.mark.parametrize(("saved", "words", "wanted"), [({}, (), ("24k", "voip")), ({"recording": "music"}, (), ("96k", "audio")),
                                                         ({"recording": "music", "recording_bitrate": 64}, (), ("64k", "audio")),
                                                         ({"recording": "music"}, ("--app", "voip", "--bitrate", "16k"), ("16k", "voip"))])
def test_sound_files_follow_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: dict, words: tuple, wanted: tuple) -> None:
    assert run_tool(audio, "compress_one_audio", tmp_path / "a.wav", saved, words, monkeypatch) == wanted


def run_tool(tool: types.ModuleType, work: str, source: Path, saved: dict, words: tuple, monkeypatch: pytest.MonkeyPatch) -> tuple:
    source.write_bytes(b"x")
    settings.save({**settings.load(), **saved, "inputs_folder": str(source.parent / "in"), "results_folder": str(source.parent / "out")})
    seen: list[tuple] = []
    monkeypatch.setattr(tool, work, lambda src, dst, *how: seen.append((dst, how)) or (2, 1))
    monkeypatch.setattr(bootstrap, "ready", lambda **_k: True)
    monkeypatch.setattr(sys, "argv", ["tool", str(source), *words])
    tool.main()
    ((dst, how),) = seen
    assert dst.parent == source.parent / "out" / "a"
    return how
