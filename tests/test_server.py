"""Running unattended, on any kind of computer."""
from __future__ import annotations

import errno
import hashlib
import http.server
import importlib.util
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from manifest_pressure import bootstrap, delivery, image, video


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("AUTO_STATE_PATH", "PROCESSED_DB_PATH", "REGISTRY_FILE"):
        monkeypatch.setattr(video, name, tmp_path / f"{name}.json")
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(video, "inputs_root", lambda: tmp_path / "in")
    monkeypatch.setattr(video, "results_root", lambda: tmp_path / "out")
    return tmp_path


def watch(once: bool) -> None:
    video.run_auto_watch(lambda: video.Plan(no_denoise=True, mode="cpu"), once=once)


def test_one_bad_film_does_not_stop_the_watcher(desk: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("a_bad.mp4", "b_good.mp4"):
        (desk / "in" / name).write_bytes(b"x" * 1000)
        os.utime(desk / "in" / name, (time.time() - 60,) * 2)
    asked: list[str] = []

    def compress(src: Path, dst: Path, *_a, **_k):
        asked.append(src.name)
        if "bad" in src.name:
            raise SystemExit(1)
        dst.write_bytes(b"y" * 10)
        return 1000, 10

    scans = 0

    def next_scan(_sec: float) -> None:
        nonlocal scans
        scans += 1
        if scans == 2:  # somebody replaces the bad film
            (desk / "in" / "a_bad.mp4").write_bytes(b"x" * 2000)
            os.utime(desk / "in" / "a_bad.mp4", (time.time() - 30,) * 2)
        if scans == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(video, "compress_chunked_resumable", compress)
    monkeypatch.setattr(video.time, "sleep", next_scan)
    watch(once=False)
    assert asked == ["a_bad.mp4", "b_good.mp4", "a_bad.mp4"]  # not tried again until it changed
    assert "or until it changes" in capsys.readouterr().err


@pytest.fixture(scope="module")
def film(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not video.shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    out = tmp_path_factory.mktemp("film") / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x72:r=25:d=12", "-f", "lavfi", "-i", "sine=d=12",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    return out


class Dash:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def make(film: Path, dst: Path) -> None:
    video.compress_chunked_resumable(film, dst, False, 12, 50, "48k", True, mode="cpu", dash=Dash(), res_mon=video.ResourceMonitor(),
                                     display_label="t", workers=1, v10=True)


@pytest.mark.parametrize("failures", [1, 99])
def test_a_source_that_cannot_be_read_to_its_end_never_becomes_a_shorter_film(film: Path, desk: Path, monkeypatch: pytest.MonkeyPatch, failures: int) -> None:
    """Seen in a container on 2026-12-20: 160 of 360 pictures, reported as done."""
    real, calls = video.encode_chunk, []

    def stops_early(cmd, *a):
        calls.append(cmd)
        if len(calls) <= failures:
            cmd = [*cmd[:-1], "-frames:v", "130", cmd[-1]]  # and ffmpeg ends well
        return real(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", stops_early)
    if failures == 1:
        make(film, desk / "out" / "film.mp4")
        assert video.count_pictures(desk / "out" / "film.mp4") == 300 and len(calls) == 2
    else:
        with pytest.raises(SystemExit):
            make(film, desk / "out" / "film.mp4")
        assert not (desk / "out" / "film.mp4").exists() and len(calls) == video.CHUNK_TRIES


def test_a_film_that_is_itself_a_little_damaged_is_accepted() -> None:
    video.check_pictures([300], 300)
    video.check_pictures([298, 298], 300)
    for counts in ([298], [297, 298], [200, 200], [400, 400]):
        with pytest.raises(video.PicturesMissing):
            video.check_pictures(counts, 300)
    assert video.pictures_wanted({"frames": 301}, True) == 151 and video.pictures_wanted({}, False) is None


def test_the_last_check_reads_both_files_to_the_end(film: Path, tmp_path: Path) -> None:
    delivery.check_whole(film, film)
    for options, missing in ((["-t", "8"], "picture"), (["-af", "atrim=end=8"], "sound")):
        short = tmp_path / f"{missing}.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(film), *options, str(short)], check=True)
        with pytest.raises(RuntimeError, match=missing):
            delivery.check_whole(film, short)


def test_a_film_that_is_still_arriving_is_left_alone(desk: Path) -> None:
    film = desk / "in" / "film.mp4"
    film.write_bytes(b"x")
    assert video.scan_pending_auto_videos(desk / "in", video.SETTLED_SEC) == []
    os.utime(film, (time.time() - 60,) * 2)
    assert video.scan_pending_auto_videos(desk / "in", video.SETTLED_SEC) == [film]


@pytest.mark.parametrize(("system", "machine", "build"), [("Darwin", "arm64", "macarm64"), ("Darwin", "x86_64", "mac64"), ("Linux", "aarch64", "linuxarm64"), ("Linux", "x86_64", "linux64")])
def test_every_system_gets_its_own_ffmpeg_and_a_wrong_file_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, machine: str, build: str) -> None:
    asked: list[str] = []

    def download(url: str, dest: Path, _label: str) -> None:
        asked.append(url)
        dest.write_bytes(b"not the published file")

    monkeypatch.setattr(bootstrap, "BIN_DIR", tmp_path)
    monkeypatch.setattr(bootstrap.platform, "system", lambda: system)
    monkeypatch.setattr(bootstrap.platform, "machine", lambda: machine)
    monkeypatch.setattr(bootstrap, "download_with_progress", download)
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _n: None)
    assert bootstrap.install_portable_ffmpeg() is False
    assert f"_{build}-gpl" in asked[0] and not list(tmp_path.iterdir())


def test_a_shared_folder_that_fails_for_a_moment_costs_no_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video.time, "sleep", lambda _s: None)
    (tmp_path / "film").write_bytes(b"film")
    real, tries = video.shutil.copy2, []

    def flaky(src, dst):
        tries.append(1)
        if len(tries) < 3:
            raise OSError(errno.ENOMEM, "Cannot allocate memory")
        return real(src, dst)

    monkeypatch.setattr(video.shutil, "copy2", flaky)
    video.copy_patiently(tmp_path / "film", tmp_path / "copy")
    assert (tmp_path / "copy").read_bytes() == b"film"

    (tmp_path / "seg").write_bytes(b"x" * 500)
    answers = iter([False, False, True])
    monkeypatch.setattr(video, "verify_segment_ok", lambda _p: next(answers))
    assert video.damaged_chunks([{"seg_file": "seg", "size": 500}], tmp_path) == []
    monkeypatch.setattr(video, "verify_segment_ok", lambda _p: False)
    assert video.damaged_chunks([{"seg_file": "seg", "size": 500}], tmp_path) == [tmp_path / "seg"]
    assert video.damaged_chunks([{"seg_file": "gone", "size": 500}, {"seg_file": "seg", "size": 499}], tmp_path) == [tmp_path / "gone", tmp_path / "seg"]


def test_pictures_without_libaom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not video.shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    source = tmp_path / "p.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=321x201", "-frames:v", "1", str(source)], check=True)
    monkeypatch.setattr(image, "picture_encoder", lambda: ("-c:v", "libsvtav1", "-preset", "4", "-svtav1-params", "avif=1:tune=2"))
    before, after = image.compress_one_image(source, tmp_path / "p.avif", 34, True)
    assert 0 < after < before and (tmp_path / "p.avif").exists()


def test_the_container_download_goes_on_after_a_broken_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = Path(__file__).parent.parent / "docker" / "fetch_ffmpeg.py"
    if not script.exists():
        pytest.skip("only the source folder has it")
    spec = importlib.util.spec_from_file_location("fetch_ffmpeg", script)
    fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch)
    data, asked = bytes(range(256)) * 2000, []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
            asked.append(start)
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:start + 200_000])  # and then the line breaks

        def log_message(self, *_a) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(fetch, "ADDRESS", f"http://127.0.0.1:{server.server_port}/{{}}")
    monkeypatch.setattr(fetch, "SHA256", {"amd64": hashlib.sha256(data).hexdigest()})
    monkeypatch.setattr(fetch.time, "sleep", lambda _s: None)
    try:
        fetch.main("amd64", str(tmp_path), str(tmp_path / "out.deb"))
        assert (tmp_path / "out.deb").read_bytes() == data and asked == [0, 200_000, 400_000]
        monkeypatch.setattr(fetch, "SHA256", {"amd64": "0" * 64})
        with pytest.raises(SystemExit):
            fetch.main("amd64", str(tmp_path), str(tmp_path / "wrong.deb"))
        assert not (tmp_path / "wrong.deb").exists()
    finally:
        server.shutdown()


# --- The environment ---

@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A computer whose tools are missing until they are set up."""
    state = {"packages": ["numpy"], "ffmpeg": ("", "not installed"), "done": []}

    def set_up(packages: list[str], ffmpeg: bool) -> None:
        state["done"].append((packages, ffmpeg))
        state.update(packages=[], ffmpeg=("9.1", ""))

    monkeypatch.setattr(bootstrap, "missing_packages", lambda: list(state["packages"]))
    monkeypatch.setattr(bootstrap, "ffmpeg_state", lambda: state["ffmpeg"])
    monkeypatch.setattr(bootstrap, "set_up_missing", set_up)
    monkeypatch.setattr(bootstrap, "VENV_DIR", Path(bootstrap.sys.prefix))
    monkeypatch.setattr(bootstrap, "_verdict", "")
    monkeypatch.setattr(bootstrap, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(bootstrap.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("MANIFEST_PRESSURE_CONTAINER", raising=False)
    return state


def test_the_first_use_sets_everything_up_and_says_so(environment: dict, capsys: pytest.CaptureFixture[str]) -> None:
    assert bootstrap.ready(video=False) and environment["done"] == [(["numpy"], True)]
    assert "set up now" in capsys.readouterr().out
    bootstrap._verdict = ""
    assert bootstrap.ready(video=False) and len(environment["done"]) == 1  # the next time nothing is downloaded
    out = capsys.readouterr().out
    assert "set up now" not in out and "version 9.1" in out and bootstrap.verdict().startswith("checked")


def test_work_does_not_begin_without_its_tools(environment: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(bootstrap, "set_up_missing", lambda *_a: None)  # no internet
    assert not bootstrap.ready(video=False)
    out = capsys.readouterr()
    assert "The work cannot begin" in out.out and "start.bat" in out.err
    monkeypatch.setenv("MANIFEST_PRESSURE_CONTAINER", "1")
    monkeypatch.setattr(bootstrap, "set_up_missing", lambda *_a: pytest.fail("nothing is installed inside the container"))
    assert not bootstrap.ready(video=False)


def test_an_ffmpeg_that_cannot_write_av1_is_found_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: name)
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(
        cmd, 0, "ffmpeg version 4.2-old Copyright" if "-version" in cmd else " A..... aac   AAC\n A..... libopus  Opus\n", ""))
    assert bootstrap.ffmpeg_state() == ("4.2", "cannot write libsvtav1")
