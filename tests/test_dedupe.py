"""The result check: title and size first, then the first 10 seconds; and the live counter."""
from __future__ import annotations

import queue
import shutil
import subprocess
from pathlib import Path

import pytest

from manifest_pressure import dedupe, device_scan, gui, settings, video


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(device_scan, "REGISTRY_PATH", tmp_path / "device_registry.json")
    monkeypatch.delenv("MANIFEST_PRESSURE_CONTAINER", raising=False)
    dedupe.clear_cache()
    settings.save({**settings.load(), "inputs_folder": str(tmp_path / "Inputs"),
                   "results_folder": str(tmp_path / "Results"), "device_folder": ""})


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _make_video(path: Path, source: str = "testsrc2", quality: int = 2, seconds: int = 4) -> None:
    exe = _ffmpeg()
    assert exe
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([exe, "-y", "-v", "error", "-f", "lavfi", "-i", f"{source}=size=160x120:rate=10:duration={seconds}",
                    "-c:v", "mpeg4", "-q:v", str(quality), str(path)], check=True)


# --- Titles ---

def test_titles_are_compared_without_endings_and_marks() -> None:
    assert dedupe.clear_title("My Film_original.mp4") == dedupe.clear_title("My Film_compressed_v9.mp4")
    assert dedupe.clear_title("My Film_original.f401.mp4") == "my film"
    assert dedupe.clear_title("فيلمي_original.mp4") == dedupe.clear_title("فيلمي_compressed.mkv")
    assert dedupe.clear_title("My Film 2.mp4") != dedupe.clear_title("My Film.mp4")


# --- Title and size, then the first 10 seconds ---

def test_a_result_is_found_by_title_and_size_first(tmp_path: Path) -> None:
    src = tmp_path / "Inputs" / "A Film_original.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x" * 1000)
    results = tmp_path / "Results" / "A Film"
    results.mkdir(parents=True)
    (results / "A Film_compressed_v9.mp4").write_bytes(b"y" * 400)
    cfg = settings.load()
    assert dedupe.find_duplicate(src, cfg, check_content=False) == results / "A Film_compressed_v9.mp4"
    # a result that is not smaller is not one
    (results / "A Film_compressed_v9.mp4").write_bytes(b"y" * 2000)
    assert dedupe.find_duplicate(src, cfg, check_content=False) is None
    # and the setting turns the whole check off
    assert dedupe.find_duplicate(src, {**cfg, "device_check_results": False}, check_content=False) is None


def test_the_first_10_seconds_recognise_a_compressed_film(tmp_path: Path) -> None:
    if not _ffmpeg():
        pytest.skip("ffmpeg is needed for the picture comparison")
    original = tmp_path / "original.mp4"
    compressed = tmp_path / "compressed.mp4"
    other = tmp_path / "other.mp4"
    _make_video(original, quality=2)
    _make_video(compressed, quality=14)
    _make_video(other, source="smptebars", quality=2)
    assert dedupe.same_content(original, compressed)
    assert not dedupe.same_content(original, other)


def test_a_sound_file_is_compared_by_its_sound(tmp_path: Path) -> None:
    if not _ffmpeg():
        pytest.skip("ffmpeg is needed for the sound comparison")
    exe = _ffmpeg()
    a, b = tmp_path / "a.wav", tmp_path / "b.opus"
    subprocess.run([exe, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(a)], check=True)
    subprocess.run([exe, "-y", "-v", "error", "-i", str(a), "-c:a", "libopus", "-b:a", "24k", str(b)], check=True)
    assert dedupe.same_content(a, b)


# --- The registry and the counter ---

def test_marked_results_are_skipped_and_the_counter_falls_when_one_is_deleted(tmp_path: Path) -> None:
    src = tmp_path / "film.mp4"
    src.write_bytes(b"x" * 1000)
    result = tmp_path / "film_compressed.mp4"
    result.write_bytes(b"y" * 100)
    dedupe.mark_already_compressed(src, result)
    assert device_scan.is_handled_by_scan(src)
    assert device_scan.count_compressed_files() == 1
    result.unlink()
    assert device_scan.count_compressed_files() == 0  # a deleted result stops counting


def test_the_scan_skips_a_duplicate_instead_of_compressing_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media = tmp_path / "Media"
    media.mkdir()
    src = media / "Film.mp4"
    src.write_bytes(b"x" * 1000)
    result = tmp_path / "Results" / "Film_compressed.mp4"
    result.parent.mkdir(parents=True)
    result.write_bytes(b"y" * 100)
    monkeypatch.setattr(dedupe, "find_duplicate", lambda _src, cfg=None, check_content=True: result)
    called: list[Path] = []

    def runner(s: Path, d: Path) -> tuple[int, int]:
        called.append(s)
        d.write_bytes(b"z" * 10)
        return 1000, 10

    settings.save({**settings.load(), "device_folder": str(media), "device_images": False,
                   "device_audio": False, "device_video": True, "device_check_results": True})
    summary = device_scan.run_scan(video_runner=runner, settled_sec=0.0)
    assert called == [] and summary.skipped == 1
    assert device_scan.is_handled_by_scan(src)


def test_a_result_beside_its_original_is_not_compressed_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media = tmp_path / "Media"
    media.mkdir()
    (media / "Film.mp4").write_bytes(b"x" * 1000)
    (media / "Film_compressed.mp4").write_bytes(b"y" * 100)
    (media / "Holiday_compressed.mp4").write_bytes(b"h" * 100)  # no Holiday.mp4 beside it: just a name
    assert dedupe.is_existing_result(media / "Film_compressed.mp4")
    assert not dedupe.is_existing_result(media / "Holiday_compressed.mp4")
    in_results = tmp_path / "Results" / "Elsewhere_compressed.mp4"
    in_results.parent.mkdir(parents=True)
    in_results.write_bytes(b"e" * 100)
    assert dedupe.is_existing_result(in_results)
    monkeypatch.setattr(dedupe, "find_duplicate", lambda *a, **k: None)
    taken: list[str] = []

    def runner(s: Path, d: Path) -> tuple[int, int]:
        taken.append(s.name)
        d.write_bytes(b"z" * 10)
        return 1000, 10

    settings.save({**settings.load(), "device_folder": str(media), "device_images": False,
                   "device_audio": False, "device_video": True})
    device_scan.run_scan(video_runner=runner, settled_sec=0.0)
    assert "Film_compressed.mp4" not in taken
    assert "Holiday_compressed.mp4" in taken  # a film may really be called that


# --- The window's live screen (no display needed) ---

def test_the_window_dashboard_sends_what_the_terminal_would_draw() -> None:
    messages: "queue.Queue[tuple[str, object]]" = queue.Queue()
    dash = gui.GuiDashboard(messages)
    dash.update(step="[2/4] Downloading (My Film)", pct=42.0, title="My Film")
    kind, data = messages.get_nowait()
    assert kind == "update" and data["title"] == "My Film" and data["pct"] == 42.0
    dash.close()  # nothing is closed between jobs
    dash.clear_screen()


# --- Settings ---

def test_the_check_is_in_the_settings_and_on_by_default() -> None:
    cfg = settings.load()
    assert cfg["device_check_results"] is True
    assert settings.words("device_check_results", cfg) == "on"
    assert "device_check_results" in settings.GROUPS["Folder scan"]
