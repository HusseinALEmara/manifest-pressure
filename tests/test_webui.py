"""The local API behind the modern window: state, jobs, the served page, the unpacked build."""
from __future__ import annotations

import json
import threading
import time
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from manifest_pressure import settings, video, webui


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(webui, "WEB_APP_DIR", tmp_path / "web_app")
    monkeypatch.delenv("MANIFEST_PRESSURE_CONTAINER", raising=False)


# --- The state the page polls ---

def test_state_keeps_scalars_strips_colours_and_drops_repeats() -> None:
    state = webui.State()
    state.update(step="\x1b[32m[OK]\x1b[0m Done", pct=42.0, film=("a film", "1080p"))
    state.update(step="\x1b[32m[OK]\x1b[0m Done", pct=42.0)
    snap = state.snapshot()
    assert snap["pct"] == 42.0 and snap["step"] == "[OK] Done"
    assert "film" not in snap  # a tuple is not shown
    assert sum("Done" in line for line in snap["log"]) == 1  # the same line is not repeated


def test_the_dashboard_sends_updates_to_the_state() -> None:
    state = webui.State()
    dash = webui.WebDashboard(state)
    dash.update(title="My Film", step="[2/4] Downloading", pct=10.0)
    dash.close()
    dash.clear_screen()
    snap = state.snapshot()
    assert snap["title"] == "My Film" and snap["pct"] == 10.0


# --- The work behind the buttons ---

def _tool(monkeypatch: pytest.MonkeyPatch) -> webui.Tool:
    monkeypatch.setattr(video, "ResourceMonitor", lambda: object())
    return webui.Tool(webui.State())


def _wait_idle(tool: webui.Tool, seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not tool.state.snapshot()["busy"]:
            return
        time.sleep(0.05)
    raise AssertionError("the job did not finish")


def test_scan_runs_in_a_thread_and_the_tool_is_busy_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = threading.Event()
    seen: dict = {}

    def fake_scan(*args, **kwargs):
        seen["dash"] = kwargs.get("dash")
        finished.set()

    monkeypatch.setattr(video, "run_device_scan_command", fake_scan)
    tool = _tool(monkeypatch)
    ok, message = tool.scan()
    assert ok and message == ""
    assert finished.wait(5)
    assert isinstance(seen["dash"], webui.WebDashboard)
    _wait_idle(tool)
    assert not tool.state.snapshot()["busy"]


def test_a_second_job_is_refused_while_one_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    hold = threading.Event()
    monkeypatch.setattr(video, "run_device_scan_command", lambda *a, **k: hold.wait(5))
    tool = _tool(monkeypatch)
    assert tool.scan()[0]
    ok, message = tool.scan()
    assert not ok and "already running" in message
    hold.set()


def test_links_and_files_go_through_the_same_compress_input(monkeypatch: pytest.MonkeyPatch) -> None:
    taken: list[str] = []
    monkeypatch.setattr(video, "compress_input", lambda path, *a, **k: taken.append(str(path)))
    monkeypatch.setattr(video, "plan_for", lambda args: object())
    tool = _tool(monkeypatch)
    assert tool.links(["https://a.example/1", "not a link", "https://b.example/2"])[0]
    _wait_idle(tool)
    assert taken == ["https://a.example/1", "https://b.example/2"]
    assert tool.links(["nonsense"]) == (False, "No link was given.")

    tmp_file = Path(settings.folder_path("inputs_folder", settings.load())) / "clip.mp4"
    tmp_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file.write_bytes(b"x" * 10)
    assert tool.compress(str(tmp_file))[0]
    _wait_idle(tool)
    assert str(tmp_file) in taken
    assert tool.compress("C:/no/such/file.mp4") == (False, "Not found: C:\\no\\such\\file.mp4")


# --- The page and its build ---

def test_the_page_and_the_state_are_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html>the page</html>", encoding="utf-8")
    tool = _tool(monkeypatch)
    tool.state.update(step="hello", pct=1.0)

    class TestHandler(webui.Handler):
        pass

    TestHandler.tool, TestHandler.web_dir = tool, web
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        state = json.loads(urllib.request.urlopen(f"{base}/api/state").read())
        assert state["step"] == "hello" and state["version"]
        assert b"the page" in urllib.request.urlopen(f"{base}/").read()
        assert b"the page" in urllib.request.urlopen(f"{base}/some/deep/place").read()  # the app's own routes
    finally:
        httpd.shutdown()


def test_the_page_is_unpacked_once_from_the_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = tmp_path / "web_app.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("index.html", "<html>hi</html>")
        archive.writestr("assets/thing.js", "1")
    monkeypatch.setattr(webui, "WEB_APP_ZIP", bundle)
    monkeypatch.setattr(webui, "WEB_APP_DIR", tmp_path / "cache")
    out = webui.ensure_web_app()
    assert out == tmp_path / "cache"
    assert (out / "index.html").is_file() and (out / "assets" / "thing.js").is_file()
    assert webui.ensure_web_app() == out  # the stamp makes the second time cheap
