"""Tests for the URL download planning helpers in manifest_pressure.video.

Each test pins down a problem found on 2026-12-19, so it cannot return:
- a 4.6 GB 4K/HDR stream filled the disk, then the error blamed YouTube;
- a leftover single-stream part (no sound) could be reused as a finished download;
- a failed download deleted the partial file, so resuming never worked;
- a scheme-less www. link reached the downloaders without https://.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from manifest_pressure import video

GB = 1_000_000_000


@pytest.mark.parametrize(
    "name",
    [
        "Clip_original.mp4",
        "48 ساعة في أخطر دولة للمافيات Uganda 🇺🇬_original.mp4",
        "talk.final.webm",
        "My.Video.2026_original.mkv",
    ],
)
def test_finished_names_are_accepted(name: str) -> None:
    assert video.is_finished_download_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "Clip_original.f401.mp4",  # video stream only, not merged yet
        "Clip_original.f251.webm",  # audio stream only
        "Clip_original.f251-1.webm",  # dubbed-audio stream id
        "Clip_original.f401.mp4.part",
        "Clip_original.mp4.part",
        "Clip_original.mp4.ytdl",
        "Clip_original.temp.mp4",
        "Clip_vtmp.mp4",  # pytubefix video-only temp
        "Clip_atmp.m4a",
        "notes.txt",
    ],
)
def test_parts_and_temps_are_rejected(name: str) -> None:
    assert not video.is_finished_download_name(name)


def test_find_existing_download_skips_unmerged_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "Clip"
    folder.mkdir()
    (folder / "Clip_original.f401.mp4").write_bytes(b"x" * 50_000)  # larger, but one stream
    monkeypatch.setattr(video, "inputs_root", lambda: tmp_path)
    monkeypatch.setattr(video, "probe_duration", lambda _p: 12.0)
    assert video.find_existing_download("Clip") is None

    merged = folder / "Clip_original.mp4"
    merged.write_bytes(b"y" * 20_000)
    assert video.find_existing_download("Clip") == (folder, merged)


def test_find_existing_download_skips_unplayable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "Clip"
    folder.mkdir()
    (folder / "Clip_original.mp4").write_bytes(b"z" * 20_000)
    monkeypatch.setattr(video, "inputs_root", lambda: tmp_path)
    monkeypatch.setattr(video, "probe_duration", lambda _p: 0.0)  # ffprobe finds no duration
    assert video.find_existing_download("Clip") is None


def test_pick_height_keeps_best_when_it_fits() -> None:
    sizes = [(None, 1 * GB), (1080, int(0.5 * GB))]
    assert video.pick_height_for_disk(sizes, free_bytes=10 * GB) == (None, 1 * GB, True)


def test_pick_height_steps_down_to_what_fits() -> None:
    # The case that failed: best 4.6 GB with 3.7 GB free.
    sizes = [(None, int(4.6 * GB)), (1440, int(2.0 * GB)), (1080, int(1.0 * GB))]
    height, size, fits = video.pick_height_for_disk(sizes, free_bytes=int(3.7 * GB))
    assert (height, size, fits) == (1080, 1 * GB, True)
    assert video.required_disk_bytes(size) <= int(3.7 * GB)


def test_pick_height_refuses_when_nothing_fits() -> None:
    sizes = [(None, 4 * GB), (720, 2 * GB)]
    assert video.pick_height_for_disk(sizes, free_bytes=1 * GB) == (720, 2 * GB, False)


def test_pick_height_accepts_unknown_size() -> None:
    assert video.pick_height_for_disk([(None, 0)], free_bytes=1) == (None, 0, True)


def test_pick_height_with_no_options() -> None:
    assert video.pick_height_for_disk([], free_bytes=1) == (None, 0, True)


def test_required_disk_bytes_counts_merge_peak_and_headroom() -> None:
    assert video.required_disk_bytes(GB) == int(GB * video.MERGE_PEAK_FACTOR) + video.DISK_HEADROOM_BYTES


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: unable to write data: [Errno 28] No space left on device",
        "[WinError 112] There is not enough space on the disk",
        "OSError: No space left on device",
    ],
)
def test_disk_full_errors_are_recognised(message: str) -> None:
    assert video.is_disk_full_error(message)


def test_bot_check_is_not_a_disk_error() -> None:
    assert not video.is_disk_full_error("Sign in to confirm you're not a bot")


def test_format_spec() -> None:
    assert video.youtube_format_spec(None) == "bestvideo+bestaudio/best"
    assert video.youtube_format_spec(1080) == "bestvideo[height<=1080]+bestaudio/best[height<=1080]"


def test_estimated_download_bytes_sums_streams() -> None:
    info = {"requested_formats": [{"filesize": 100}, {"filesize_approx": 50}, {"filesize": None}]}
    assert video.estimated_download_bytes(info) == 150
    assert video.estimated_download_bytes({"filesize_approx": 70}) == 70


def test_normalize_url() -> None:
    assert video.normalize_url("www.youtube.com/watch?v=abc") == "https://www.youtube.com/watch?v=abc"
    assert video.normalize_url("  https://youtu.be/abc ") == "https://youtu.be/abc"


def test_downloaded_file_from_info(tmp_path: Path) -> None:
    out = tmp_path / "Clip_original.mp4"
    out.write_bytes(b"v")
    assert video.downloaded_file_from_info({"requested_downloads": [{"filepath": str(out)}]}) == out
    assert video.downloaded_file_from_info({"filepath": str(tmp_path / "missing.mp4")}) is None
    assert video.downloaded_file_from_info(None) is None


def test_keep_partial_or_discard(tmp_path: Path) -> None:
    kept_dir = tmp_path / "kept"
    kept_dir.mkdir()
    (kept_dir / "Clip_original.f401.mp4.part").write_bytes(b"p")
    assert video._keep_partial_or_discard(kept_dir) is True
    assert kept_dir.exists()

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert video._keep_partial_or_discard(empty_dir) is False
    assert not empty_dir.exists()


def test_mfpc_help_renders(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # A bare "%" in an argparse help text made `mfpc --help` crash (TypeError).
    from manifest_pressure import bootstrap

    monkeypatch.setattr(bootstrap, "auto_update_tools_background", lambda *a, **k: None)
    monkeypatch.setattr(video.sys, "argv", ["mfpc", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        video.main()
    assert exit_info.value.code == 0
    assert "--v9" in capsys.readouterr().out


def test_js_runtimes_follow_what_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video.shutil, "which", lambda name: "C:/node.exe" if name == "node" else None)
    assert video.available_js_runtimes() == {"node": {}}
    monkeypatch.setattr(video.shutil, "which", lambda _name: None)
    assert video.available_js_runtimes() == {}


def test_container_copy_never_installs_or_repairs_anything(monkeypatch, capsys):
    """Found while building the image: startmf upgraded packages and edited ~/.profile inside it."""
    from manifest_pressure import bootstrap

    def forbidden(*_a, **_k):
        raise AssertionError("the container image must not change itself")

    monkeypatch.setenv("MANIFEST_PRESSURE_CONTAINER", "1")
    for name in ("_run_upgrade_all", "cleanup_legacy_global_install", "repair_path_priority",
                 "install_python_packages", "install_portable_ffmpeg"):
        monkeypatch.setattr(bootstrap, name, forbidden)
    assert bootstrap.is_auto_update_enabled() is False
    monkeypatch.setattr(bootstrap, "check_python_module", lambda _n: True)
    monkeypatch.setattr(bootstrap, "check_local_ffmpeg", lambda: ("/usr/local/bin/ffmpeg", "/usr/local/bin/ffprobe"))
    bootstrap.main()
    assert "Available commands" in capsys.readouterr().out

    monkeypatch.setattr(bootstrap, "check_local_ffmpeg", lambda: (None, None))
    with pytest.raises(SystemExit) as stop:
        bootstrap.main()
    assert stop.value.code == 1


def test_container_files_carry_the_same_version():
    import re
    from pathlib import Path

    from manifest_pressure import __version__

    root = Path(__file__).resolve().parent.parent
    for name in ("pyproject.toml", "Dockerfile", "manifest-pressure.sh", "manifest-pressure.ps1"):
        found = re.findall(r'(?:^version = "|manifest-pressure:)(\d+\.\d+\.\d+)', (root / name).read_text(encoding="utf-8"), re.M)
        assert found and set(found) == {__version__}, name
