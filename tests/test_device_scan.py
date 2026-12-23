"""The general folder scan: ending only, unsafe roots only, in-place results, links.txt, weak devices."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from manifest_pressure import device_scan, settings, video


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read or write the real Desktop settings folders or the real device registry from a test."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(device_scan, "REGISTRY_PATH", tmp_path / "device_registry.json")
    monkeypatch.setattr(device_scan, "FALLBACK_TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(video, "PROCESSED_DB_PATH", tmp_path / "processed.json")
    monkeypatch.delenv("MANIFEST_PRESSURE_CONTAINER", raising=False)
    # The real Desktop folders are never read or written by a test, not even for a result check.
    from manifest_pressure import dedupe
    dedupe.clear_cache()
    settings.save({**settings.load(), "inputs_folder": str(tmp_path / "Inputs"), "results_folder": str(tmp_path / "Results")})


# --- Ending only ---

def test_scan_takes_media_by_ending_only_whatever_the_name(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    for name in ("film.mp4", "photo.JPG", "voice.mp3", "sub/inner.mkv", "film_compressed_preview.mp4",
                 "windows.mp4", "readme.txt", "archive.zip", "program.exe", "film.mp4.txt", "data.json"):
        (tmp_path / name).write_bytes(b"x" * 20)
    for name in ("old.avif", "old.opus", ".mp_tmp_hidden.mp4"):
        (tmp_path / name).write_bytes(b"x" * 20)

    found = device_scan.iter_media([tmp_path], include_images=True, include_audio=True, include_video=True, settled_sec=0.0)
    kinds = {p.name: kind for kind, p in found}
    assert kinds == {"film.mp4": "video", "photo.JPG": "image", "voice.mp3": "audio", "inner.mkv": "video",
                     "windows.mp4": "video", "film_compressed_preview.mp4": "video"}


def test_scan_respects_enabled_kinds(tmp_path: Path) -> None:
    for name in ("film.mp4", "photo.jpg", "voice.mp3"):
        (tmp_path / name).write_bytes(b"x" * 20)
    only_video = device_scan.iter_media([tmp_path], include_images=False, include_audio=False, include_video=True, settled_sec=0.0)
    assert [p.name for _, p in only_video] == ["film.mp4"]


# --- Safety: drive root and critical system folders only ---

def test_only_drive_root_and_system_folders_are_refused(tmp_path: Path) -> None:
    root = Path(Path.home().anchor)
    assert not device_scan.is_safe_folder(root)
    assert not device_scan.is_safe_folder(tmp_path / "Windows")
    assert not device_scan.is_safe_folder(tmp_path / "Windows" / "System32")
    assert not device_scan.is_safe_folder(tmp_path / "etc")
    assert device_scan.is_safe_folder(tmp_path)
    assert device_scan.is_safe_folder(tmp_path / "Media")


def test_folder_list_file_and_unsafe_entries(tmp_path: Path) -> None:
    good1, good2, bad = tmp_path / "one", tmp_path / "two", tmp_path / "etc"
    for d in (good1, good2, bad):
        d.mkdir()
    listing = tmp_path / "folders.txt"
    listing.write_text(f"# my folders\n{good1}\n\n{good2}\n{bad}\n", encoding="utf-8")
    cfg = {**settings.load(), "device_folder": str(listing), "inputs_folder": str(tmp_path / "Inputs")}
    assert device_scan.load_scan_folders(cfg) == [(tmp_path / "Inputs").resolve(), good1.resolve(), good2.resolve()]
    assert device_scan.load_scan_folders(cfg, include_inputs_folder=False) == [good1.resolve(), good2.resolve()]
    assert device_scan.has_scan_folders(cfg)


def test_a_txt_folder_list_dropped_in_the_folder_of_originals_is_taken_automatically(tmp_path: Path) -> None:
    inputs = tmp_path / "Inputs"
    inputs.mkdir()
    media = tmp_path / "Pictures and films"
    media.mkdir()
    (inputs / "my folders.txt").write_text(f"# just type or paste folder paths here\n{media}\n", encoding="utf-8")
    base = {**settings.load(), "inputs_folder": str(inputs), "device_folder": "", "device_txt": True}
    # the folder of originals itself is always scanned first; the listed folder is added by its .txt
    assert device_scan.load_scan_folders(base) == [inputs.resolve(), media.resolve()]
    assert device_scan.has_scan_folders(base)
    assert device_scan.load_scan_folders({**base, "device_txt": False}) == [inputs.resolve()]
    assert device_scan.load_scan_folders({**base, "device_folder": str(media)}, include_inbox=False) == [inputs.resolve(), media.resolve()]
    assert device_scan.load_scan_folders({**base, "device_folder": str(media)}, include_inbox=False, include_inputs_folder=False) == [media.resolve()]


def test_a_txt_of_links_in_the_folder_of_originals_is_not_mistaken_for_a_folder_list(tmp_path: Path) -> None:
    inputs = tmp_path / "Inputs"
    inputs.mkdir()
    (inputs / "links.txt").write_text(f"https://a.example/1\nhttps://b.example/2\n", encoding="utf-8")
    (inputs / "readme.txt").write_text("just some notes\n", encoding="utf-8")
    (inputs / "cookies.txt").write_text(f"{tmp_path}\n", encoding="utf-8")
    cfg = {**settings.load(), "inputs_folder": str(inputs), "device_folder": "", "device_txt": True}
    assert device_scan.load_scan_folders(cfg) == [inputs.resolve()]  # only the folder of originals, no extra folder list


def test_the_folder_of_originals_is_scanned_directly_even_when_empty_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from manifest_pressure import image as mp_image
    inputs = tmp_path / "ManifestPressure_Inputs"
    cfg = {**settings.load(), "inputs_folder": str(inputs), "device_folder": "", "device_txt": True}
    assert not inputs.exists()
    assert device_scan.load_scan_folders(cfg) == [inputs.resolve()]
    assert inputs.is_dir()  # created by itself, not refused as "not found"

    def fake_image(src: Path, dst: Path, **_k):
        dst.write_bytes(b"small" * 2)
        return src.stat().st_size, 10

    monkeypatch.setattr(mp_image, "compress_one_image", fake_image)
    (inputs / "sub").mkdir()
    (inputs / "sub" / "photo.JPG").write_bytes(b"p" * 100)
    (inputs / "sub" / "sound.wav").write_bytes(b"s" * 100)
    (inputs / "clip.mp4").write_bytes(b"v" * 100)
    (inputs / "notes.docx").write_bytes(b"n" * 100)
    (inputs / "links.txt").write_text("https://a.example/1\n", encoding="utf-8")
    settings.save({**cfg, "device_images": True, "device_audio": False, "device_video": True, "device_delete_original": False})
    reg = tmp_path / "registry.json"
    summary = device_scan.run_scan(video_runner=lambda s, d: (d.write_bytes(b"x" * 10) or (100, 10)), settled_sec=0.0, registry_path=reg)
    assert (summary.scanned, summary.processed, summary.failed) == (2, 2, 0)
    assert (inputs / "sub" / "photo_compressed.avif").exists() and (inputs / "clip_compressed.mp4").exists()
    assert not (inputs / "sub" / "sound.opus").exists()  # sound was switched off
    assert (inputs / "notes.docx").stat().st_size == 100 and (inputs / "links.txt").exists()  # not media


def test_a_pasted_folder_path_is_accepted_and_created_instead_of_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pasted = tmp_path / "Desktop" / "ManifestPressure_Inputs"
    cfg = {**settings.load(), "inputs_folder": str(tmp_path / "other"), "device_folder": "", "device_txt": True}
    settings.save(cfg)
    reg = tmp_path / "registry.json"
    # as `mfpc scan "C:\\...\\ManifestPressure_Inputs"` with a folder that does not exist yet
    summary = device_scan.run_scan(folder_value=str(pasted), settled_sec=0.0, registry_path=reg)
    assert pasted.is_dir()
    assert summary.scanned == 0
    out = capsys.readouterr().out
    assert "not found" not in out.lower() and "not allowed" not in out.lower()
    # and as the Scan folder in Settings
    cfg2 = {**cfg, "device_folder": str(tmp_path / "new scan folder")}
    assert device_scan.load_scan_folders(cfg2) == [(tmp_path / "other").resolve(), (tmp_path / "new scan folder").resolve()]


# --- In-place results and the registry ---

def _cfg(tmp_path: Path, folder: Path, **more: object) -> dict:
    return {**settings.load(), "device_folder": str(folder), "inputs_folder": str(tmp_path / "Inputs"),
            "device_video": True, "device_images": False, "device_audio": False, "device_txt": True,
            "device_delete_original": False, **more}


def test_pasting_the_inputs_folder_as_the_main_input_scans_it_instead_of_refusing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Dash:
        use_ansi = False

        def close(self) -> None:
            pass

    pasted = tmp_path / "Desktop" / "ManifestPressure_Inputs"
    cfg = {**settings.load(), "inputs_folder": str(tmp_path / "other"), "device_folder": ""}
    settings.save(cfg)
    args = video.build_parser().parse_args([str(pasted), "--dry-run"])
    video.compress_input(str(pasted), args, video.Plan(preview=False), Dash(), object())
    out = capsys.readouterr().out
    assert pasted.is_dir() and "not found" not in out.lower()
    (pasted / "photo.PNG").write_bytes(b"p" * 100)
    called: list[str] = []
    monkeypatch.setattr(video, "run_device_scan_command", lambda _a, _r, _u, **kw: called.append(kw["folder_value"]))
    video.compress_input(f'"{pasted}"', args, video.Plan(preview=False), Dash(), object())
    assert called == [str(pasted)]


def test_scan_writes_beside_original_and_skips_it_next_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))
    reg = tmp_path / "registry.json"
    calls: list[tuple[str, int]] = []

    def runner(src: Path, dst: Path) -> tuple[int, int]:
        calls.append((src.name, dst.stat().st_size if dst.exists() else -1))
        dst.write_bytes(b"b" * 100)
        return 1000, 100

    first = device_scan.run_scan(video_runner=runner, settled_sec=0.0, registry_path=reg)
    assert (first.scanned, first.processed, first.failed) == (1, 1, 0)
    assert (scan_dir / "clip.mp4").read_bytes() == b"a" * 1000  # original kept
    assert (scan_dir / "clip_compressed.mp4").read_bytes() == b"b" * 100
    assert not (scan_dir / ".mp_tmp_clip.mp4").exists()

    second = device_scan.run_scan(video_runner=runner, settled_sec=0.0, registry_path=reg)
    assert (second.scanned, second.processed) == (2, 0)  # original and result both skipped
    assert second.skipped == 2
    assert len(calls) == 1

    forced = device_scan.run_scan(video_runner=runner, force=True, settled_sec=0.0, registry_path=reg)
    assert forced.processed == 1 and len(calls) == 2  # the result itself is never compressed again


def test_a_result_that_is_not_smaller_is_thrown_away(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))
    reg = tmp_path / "registry.json"

    def runner(src: Path, dst: Path) -> tuple[int, int]:
        dst.write_bytes(b"b" * 2000)
        return 1000, 2000

    summary = device_scan.run_scan(video_runner=runner, settled_sec=0.0, registry_path=reg)
    assert (summary.processed, summary.skipped) == (0, 1)
    assert (scan_dir / "clip.mp4").read_bytes() == b"a" * 1000
    assert not (scan_dir / "clip_compressed.mp4").exists()
    assert not (scan_dir / ".mp_tmp_clip.mp4").exists()


def test_original_moves_to_trash_only_after_a_smaller_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir, device_delete_original=True))
    reg = tmp_path / "registry.json"
    trashed: list[Path] = []

    def fake_trash(target: Path) -> bool:
        trashed.append(target)
        target.unlink(missing_ok=True)
        return True

    monkeypatch.setattr(device_scan, "move_to_trash", fake_trash)

    def runner(src: Path, dst: Path) -> tuple[int, int]:
        dst.write_bytes(b"b" * 100)
        return 1000, 100

    summary = device_scan.run_scan(video_runner=runner, settled_sec=0.0, registry_path=reg)
    assert summary.processed == 1 and trashed == [scan_dir / "clip.mp4"]
    assert not (scan_dir / "clip.mp4").exists()
    assert (scan_dir / "clip_compressed.mp4").exists()


def test_two_files_with_the_same_name_do_not_overwrite_each_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    (scan_dir / "clip.mkv").write_bytes(b"c" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))
    reg = tmp_path / "registry.json"

    def video_runner(src: Path, dst: Path) -> tuple[int, int]:
        dst.write_bytes((b"v1" if src.suffix == ".mp4" else b"v2") * 10)
        return 1000, 20

    results = device_scan.run_scan(video_runner=video_runner, settled_sec=0.0, registry_path=reg)
    assert results.processed == 2 and results.failed == 0
    outputs = sorted(p.name for p in scan_dir.glob("*_compressed*.mp4"))
    assert outputs == ["clip_compressed.mp4", "clip_compressed_2.mp4"]
    assert sorted((scan_dir / name).read_bytes() for name in outputs) == [b"v1" * 10, b"v2" * 10]


def test_a_kept_source_under_its_own_ending_is_cleaned_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mkv").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))
    reg = tmp_path / "registry.json"

    def runner(src: Path, dst: Path) -> tuple[int, int]:
        # what delivery.keep_source does when the result is not smaller: copy the source under its own ending
        dst.with_suffix(src.suffix).write_bytes(src.read_bytes())
        return 1000, 1000

    summary = device_scan.run_scan(video_runner=runner, settled_sec=0.0, registry_path=reg)
    assert (summary.processed, summary.skipped) == (0, 1)
    assert sorted(p.name for p in scan_dir.iterdir()) == ["clip.mkv"]


def test_dry_run_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))
    reg = tmp_path / "registry.json"
    summary = device_scan.run_scan(video_runner=lambda s, d: (0, 0), dry_run=True, settled_sec=0.0, registry_path=reg)
    assert (summary.scanned, summary.processed) == (1, 1)
    assert sorted(p.name for p in scan_dir.iterdir()) == ["clip.mp4"]
    assert not reg.exists()


# --- Weak devices: GPU left out only in auto and both ---

def test_weak_device_disables_gpu_only_in_auto_and_both() -> None:
    weak = {"physical_cores": 2, "logical_cores": 4, "ram_total_gb": 8.0}
    strong = {"physical_cores": 8, "logical_cores": 16, "ram_total_gb": 32.0}
    assert video.is_weak_device(weak) and not video.is_weak_device(strong)
    assert video.effective_processor("auto", False, weak) == ("cpu", True)
    assert video.effective_processor("both", False, weak) == ("cpu", True)
    assert video.effective_processor("gpu", False, weak) == ("gpu", False)  # chosen by hand: kept
    assert video.effective_processor("cpu", False, strong) == ("cpu", False)
    assert video.effective_processor("auto", False, strong) == ("auto", False)
    assert video.effective_processor("auto", True, strong) == ("cpu", False)  # --drop already uses the CPU


# --- links.txt ---

def test_links_file_is_parsed_and_marked_done(tmp_path: Path) -> None:
    links = tmp_path / "links.txt"
    links.write_text("# queue\nhttps://a.example/1\n\nhttps://b.example/2\nhttps://a.example/1\nnot a link\n", encoding="utf-8")
    assert video.parse_links_file(links) == ["https://a.example/1", "https://b.example/2"]
    video.mark_link_done_in_file(links, "https://a.example/1")
    text = links.read_text(encoding="utf-8")
    assert "# DONE https://a.example/1" in text and "https://b.example/2" in text
    assert video.parse_links_file(links) == ["https://b.example/2"]
    assert video.scan_pending_links_files(tmp_path, settled_sec=0.0) == [links]


def test_helper_text_files_are_not_link_lists(tmp_path: Path) -> None:
    for name in ("cookies.txt", "concat.txt", "fit.txt", "tags.txt", "preview_concat.txt"):
        p = tmp_path / name
        p.write_text("https://a.example/1\n", encoding="utf-8")
        assert not video.is_links_file(p)
    real = tmp_path / "links.txt"
    real.write_text("https://a.example/1\n", encoding="utf-8")
    assert video.is_links_file(real)


def test_links_txt_in_the_folder_of_originals_is_processed_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inputs = tmp_path / "Inputs"
    inputs.mkdir()
    links = inputs / "my links.txt"  # any name ending in .txt is enough; no path goes into Settings
    links.write_text("https://a.example/1\nhttps://b.example/2\n", encoding="utf-8")
    (inputs / "folders.txt").write_text(f"{tmp_path}\n", encoding="utf-8")  # a folder list, not a links queue
    (inputs / "cookies.txt").write_text("https://a.example/3\n", encoding="utf-8")
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save({**settings.load(), "inputs_folder": str(inputs), "device_txt": True})
    called: list[Path] = []

    def fake_process(path: Path, _plan, _dash, _res_mon, cookies_file=None, card=True):
        called.append(path)
        for url in video.parse_links_file(path):
            video.mark_link_done_in_file(path, url)
        return 2, 0, 2

    monkeypatch.setattr(video, "process_links_file", fake_process)
    plan = video.Plan(preview=False)
    res_mon = video.ResourceMonitor()
    ok, bad = video.process_inbox_links(plan, res_mon, False)
    assert (ok, bad) == (2, 0)
    assert called == [links]
    assert video.parse_links_file(links) == []
    assert "# DONE https://a.example/1" in links.read_text(encoding="utf-8")
    assert video.scan_pending_links_files(inputs, settled_sec=0.0) == []  # done links are not queued again
    # a .txt with links in a subfolder of the folder of originals is found too
    nested = inputs / "sub"
    nested.mkdir()
    nested_links = nested / "more links.txt"
    nested_links.write_text("https://d.example/5\n", encoding="utf-8")
    ok, bad = video.process_inbox_links(plan, res_mon, False)
    assert (ok, bad) == (2, 0) and called[-1] == nested_links
    # with the setting off, text files in the folder of originals are left alone
    links2 = inputs / "second.txt"
    links2.write_text("https://c.example/4\n", encoding="utf-8")
    settings.save({**settings.load(), "inputs_folder": str(inputs), "device_txt": False})
    assert video.process_inbox_links(plan, res_mon, False) == (0, 0)
    assert called == [links, nested_links]


def test_scan_with_a_pasted_inputs_folder_lists_its_links_and_media(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    inputs = tmp_path / "ManifestPressure_Inputs"
    inputs.mkdir()
    (inputs / "links.txt").write_text("https://a.example/1\nhttps://b.example/2\n", encoding="utf-8")
    (inputs / "folders.txt").write_text(f"{tmp_path}\n", encoding="utf-8")
    (inputs / "photo.PNG").write_bytes(b"p" * 100)
    args = video.build_parser().parse_args(["scan", str(inputs), "--dry-run"])
    video.run_device_scan_command(args, object(), False, folder_value=str(inputs), dry_run=True)
    out = capsys.readouterr().out
    assert "links.txt" in out and "2 link(s)" in out
    assert "photo.PNG" in out and "photo_compressed.avif" in out
    assert "folders.txt" not in out
    assert "not found" not in out.lower() and "not allowed" not in out.lower()


def test_a_finished_link_download_is_remembered_so_the_scan_does_not_do_it_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inputs = tmp_path / "Inputs"
    nested = inputs / "Clip"
    nested.mkdir(parents=True)
    src = nested / "Clip_original.mp4"
    src.write_bytes(b"v" * 1000)
    links = inputs / "links.txt"
    links.write_text("https://youtu.be/abc\n", encoding="utf-8")
    results = tmp_path / "Results"
    monkeypatch.setattr(video, "search_local_device_for_video", lambda _url: (src, None))
    monkeypatch.setattr(video, "results_root", lambda: results)

    def fake_run_job(job, _dash, _res_mon, _resume, _plan, card=False):
        dst = Path(job["dst"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"r" * 100)
        return 1000, 100

    monkeypatch.setattr(video, "run_job", fake_run_job)

    class Dash:
        def update(self, **_k) -> None:
            pass

        def close(self) -> None:
            pass

    ok, bad, total = video.process_links_file(links, video.Plan(preview=False), Dash(), object())
    assert (ok, bad, total) == (1, 0, 1)
    assert video.parse_links_file(links) == [] and "# DONE https://youtu.be/abc" in links.read_text(encoding="utf-8")
    assert device_scan.is_handled_by_scan(src)
    assert device_scan.load_scan_folders({**settings.load(), "inputs_folder": str(inputs), "device_folder": ""}) == [inputs.resolve()]
    cfg = {**settings.load(), "inputs_folder": str(inputs), "device_folder": "", "device_images": False,
           "device_audio": False, "device_video": True, "device_delete_original": False}
    settings.save(cfg)
    summary = device_scan.run_scan(video_runner=lambda s, d: pytest.fail("the downloaded original was compressed twice"), settled_sec=0.0)
    assert (summary.scanned, summary.processed, summary.skipped) == (1, 0, 1)


def test_the_watcher_skips_files_and_results_already_handled_by_the_folder_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_dir = tmp_path / "Media"
    scan_dir.mkdir()
    (scan_dir / "clip.mp4").write_bytes(b"a" * 1000)
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    settings.save(_cfg(tmp_path, scan_dir))

    def runner(src: Path, dst: Path) -> tuple[int, int]:
        dst.write_bytes(b"b" * 100)
        return 1000, 100

    assert device_scan.run_scan(video_runner=runner, settled_sec=0.0).processed == 1
    assert (scan_dir / "clip_compressed.mp4").exists()
    (scan_dir / "new.mp4").write_bytes(b"c" * 1000)
    pending = video.scan_pending_auto_videos(scan_dir, settled_sec=0.0)
    # original handled by scan, result written by scan and the original of new film: only new.mp4 is new work
    assert pending == [scan_dir / "new.mp4"]


def test_opening_mfpc_processes_links_in_the_folder_of_originals_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = tmp_path / "ManifestPressure_Inputs"
    inputs.mkdir()
    links = inputs / "links.txt"
    links.write_text("https://a.example/1\nhttps://b.example/2\n", encoding="utf-8")
    settings.save({**settings.load(), "inputs_folder": str(inputs), "device_folder": "",
                   "device_auto": True, "device_txt": True, "device_images": True, "device_audio": True, "device_video": True})
    processed: list[Path] = []

    def fake_process(path: Path, _plan, _dash, _res_mon, cookies_file=None, card=True):
        processed.append(path)
        for url in video.parse_links_file(path):
            video.mark_link_done_in_file(path, url)
        return 2, 0, 2

    monkeypatch.setattr(video, "process_links_file", fake_process)
    monkeypatch.setattr(video, "ResourceMonitor", lambda: object())
    monkeypatch.setattr(video.bootstrap, "ready", lambda: True)
    monkeypatch.setattr(video.bootstrap, "auto_update_tools_background", lambda: None)
    monkeypatch.setattr(video, "disable_windows_quick_edit", lambda: None)
    monkeypatch.setattr(video, "restore_windows_quick_edit", lambda: None)
    monkeypatch.setattr(video, "enable_windows_ansi", lambda: False)
    monkeypatch.setattr(video, "show_main_menu", lambda: "0")
    monkeypatch.setattr(video.sys, "argv", ["mfpc"])
    video.main()
    assert processed == [links]
    assert video.parse_links_file(links) == [] and "# DONE https://a.example/1" in links.read_text(encoding="utf-8")
    assert not (inputs / "photo_compressed.avif").exists()


# --- The links file, and what to work on ---

def test_the_links_file_is_made_with_a_note_when_missing(tmp_path: Path) -> None:
    inputs = tmp_path / "Inputs"
    settings.save({**settings.load(), "inputs_folder": str(inputs)})
    made = video.ensure_links_file()
    assert made == inputs / "links.txt" and made.is_file()
    text = made.read_text(encoding="utf-8")
    assert "Put video links here" in text and "mfpc" in text
    assert all(line.startswith("#") for line in text.splitlines() if line.strip())  # nothing to process
    assert video.ensure_links_file() is None  # it is there now, nothing is overwritten
    made.write_text("# my own\nhttps://a.example/1\n", encoding="utf-8")
    assert video.ensure_links_file() is None
    assert "https://a.example/1" in made.read_text(encoding="utf-8")
    made.unlink()
    (inputs / "links.txt.txt").write_text("", encoding="utf-8")
    assert video.ensure_links_file() is None  # any links*.txt counts


def test_what_to_scan_is_asked_only_when_both_are_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(video.ui, "ask", lambda prompt: asked.append(prompt) or "1")
    assert video.ask_what_to_scan(2, 3) == "links" and asked
    monkeypatch.setattr(video.ui, "ask", lambda prompt: "2")
    assert video.ask_what_to_scan(2, 3) == "media"
    monkeypatch.setattr(video.ui, "ask", lambda prompt: "")
    assert video.ask_what_to_scan(2, 3) == "both"
    monkeypatch.setattr(video.ui, "ask", lambda prompt: pytest.fail("must not ask"))
    assert video.ask_what_to_scan(0, 3) == "media"
    assert video.ask_what_to_scan(2, 0) == "links"


def test_the_choice_decides_what_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    monkeypatch.setattr(video, "process_inbox_links", lambda *a, **k: done.append("links") or (0, 0))
    monkeypatch.setattr(video, "make_device_video_runner", lambda *a, **k: (lambda s, d: (0, 0)))
    monkeypatch.setattr(device_scan, "run_scan", lambda **k: done.append("media") or device_scan.ScanSummary())
    args = video.build_parser().parse_args(["scan"])
    settings.save({**settings.load(), "device_txt": True})
    video.run_device_scan_command(args, object(), False, what="links")
    assert done == ["links"]
    done.clear()
    video.run_device_scan_command(args, object(), False, what="media")
    assert done == ["media"]
    done.clear()
    video.run_device_scan_command(args, object(), False)
    assert done == ["links", "media"]


def test_pending_media_counts_only_new_work(tmp_path: Path) -> None:
    inputs = tmp_path / "Inputs"
    inputs.mkdir()
    (inputs / "a.mp4").write_bytes(b"a" * 100)
    (inputs / "b.png").write_bytes(b"b" * 100)
    settings.save({**settings.load(), "inputs_folder": str(inputs), "device_folder": "",
                   "device_images": True, "device_video": True, "device_audio": False})
    assert device_scan.count_pending_media(settings.load(), settled_sec=0.0) == 2
    reg = device_scan.load_registry()
    reg["entries"][device_scan._file_key(inputs / "a.mp4")] = {
        "size": 100, "mtime": int((inputs / "a.mp4").stat().st_mtime), "status": "done",
    }
    device_scan.save_registry(reg)
    assert device_scan.count_pending_media(settings.load(), settled_sec=0.0) == 1


# --- Old links ---

def _old_link(tmp_path: Path, days_old: int = 31) -> tuple[Path, Path]:
    src = tmp_path / "Inputs" / "old.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"x" * 100)
    result = tmp_path / "Results" / "old_compressed.mp4"
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_bytes(b"y" * 10)
    reg = device_scan.load_registry()
    reg["entries"][device_scan._file_key(src)] = {
        "size": 100, "mtime": int(src.stat().st_mtime), "status": "done",
        "output": str(result), "ts": time.time() - days_old * 86400,
    }
    reg["entries"][device_scan._file_key(result)] = {
        "size": 10, "mtime": int(result.stat().st_mtime), "status": "output_created",
    }
    device_scan.save_registry(reg)
    return src, result


def test_an_old_link_is_cleaned_and_its_result_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, result = _old_link(tmp_path)
    monkeypatch.setattr(device_scan, "move_to_trash", lambda p: (p.unlink(), True)[1])
    assert device_scan.count_compressed_files() == 1
    assert device_scan.clean_old_links(30) == (1, 1)
    assert not src.exists() and result.exists()
    assert device_scan.count_compressed_files() == 1  # the result still counts
    assert device_scan._file_key(src) not in device_scan.load_registry()["entries"]


def test_a_young_link_is_kept(tmp_path: Path) -> None:
    src, _result = _old_link(tmp_path, days_old=3)
    assert device_scan.clean_old_links(30) == (0, 0)
    assert src.exists()


def test_a_link_whose_result_is_gone_is_kept(tmp_path: Path) -> None:
    src, result = _old_link(tmp_path)
    result.unlink()
    assert device_scan.clean_old_links(30) == (0, 0)  # the original is the only copy now
    assert src.exists()


def test_nothing_is_cleaned_when_the_setting_is_off(tmp_path: Path) -> None:
    src, _result = _old_link(tmp_path)
    assert device_scan.clean_old_links(0) == (0, 0)
    assert src.exists()


def test_a_dry_run_only_counts(tmp_path: Path) -> None:
    src, _result = _old_link(tmp_path)
    assert device_scan.clean_old_links(30, dry_run=True) == (1, 1)
    assert src.exists() and device_scan._file_key(src) in device_scan.load_registry()["entries"]


def test_an_original_that_cannot_be_moved_keeps_its_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, _result = _old_link(tmp_path)
    monkeypatch.setattr(device_scan, "move_to_trash", lambda p: False)
    assert device_scan.clean_old_links(30) == (0, 0)
    assert src.exists() and device_scan._file_key(src) in device_scan.load_registry()["entries"]


# --- Settings ---

def test_scan_folder_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    cfg = settings.load()
    assert cfg["device_folder"] == "" and "folder of originals" in settings.words("device_folder", cfg)
    assert cfg["device_auto"] is True and cfg["device_txt"] is True and settings.words("device_txt", cfg) == "on"
    assert settings.allowed("device_folder", str(tmp_path))
    assert settings.folder_fault("device_folder", tmp_path, cfg) == ""
    missing = tmp_path / "new" / "folder"
    assert settings.folder_fault("device_folder", missing, cfg) == "" and missing.is_dir()  # created, not refused
    listing = tmp_path / "folders.txt"
    listing.write_text(str(tmp_path), encoding="utf-8")
    assert settings.folder_fault("device_folder", listing, cfg) == ""
    assert settings.folder_fault("device_folder", tmp_path / "missing.txt", cfg) != ""
    assert settings.folder_fault("device_folder", Path("relative"), cfg) != ""
    assert settings.folder_fault("device_folder", Path(Path.home().anchor), cfg) != ""
