"""The modern desktop window: a Flutter app in its own window, over a small local API.

The Python side stays the same tool: every button calls `compress_input`,
`run_device_scan_command` or the settings menu, exactly like the terminal. The page is
the Flutter app kept in `web_app.zip`; it is unpacked once and served from 127.0.0.1
on a free port, and opened in Chrome/Edge in app mode (a window without browser bars).

When the page is not built (a source checkout without `web_app.zip`), the older
Tk window is opened instead, so `mfpc-gui` always works.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from manifest_pressure import __version__, settings, video

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
WEB_APP_ZIP = Path(__file__).with_name("web_app.zip")
WEB_APP_DIR = Path.home() / ".manifest_pressure" / "web_app"


# --- What the page shows ---

class State:
    """Everything the window may show, and the last lines of activity."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.data: dict = {"title": "", "step": "", "pct": 0.0}
        self.log: deque[str] = deque(maxlen=400)
        self.busy = False

    def update(self, **values: object) -> None:
        shown: dict = {}
        with self.lock:
            for key, value in values.items():
                if isinstance(value, str):
                    value = ANSI.sub("", value)
                if value is None or isinstance(value, (str, int, float, bool)):
                    self.data[key] = value
                    shown[key] = value
        step = str(shown.get("step") or "")
        if step:
            pct = shown.get("pct")
            self.add(f"{step}" + (f" | {float(pct):.0f}%" if isinstance(pct, (int, float)) else ""))

    def add(self, line: object) -> None:
        clean = ANSI.sub("", str(line)).rstrip()
        if not clean:
            return
        with self.lock:
            if self.log and self.log[-1] == clean:
                return
            self.log.append(clean)

    def snapshot(self) -> dict:
        with self.lock:
            return {"busy": self.busy, "version": __version__, "log": list(self.log)[-250:], **self.data}


class WebDashboard:
    """The live screen, sent to the window instead of drawn in a terminal."""

    use_ansi = False

    def __init__(self, state: State) -> None:
        self.state = state

    def update(self, **values: object) -> None:
        self.state.update(**values)

    def close(self) -> None:
        pass

    def clear_screen(self) -> None:
        pass


class Tee:
    """Keeps the console output and also puts it in the window's activity list."""

    def __init__(self, stream: object, state: State) -> None:
        self.stream, self.state = stream, state

    def write(self, text: str) -> int:
        try:
            self.stream.write(text)  # type: ignore[attr-defined]
        except Exception:
            pass
        for line in str(text).splitlines():
            self.state.add(line)
        return len(text)

    def flush(self) -> None:
        try:
            self.stream.flush()  # type: ignore[attr-defined]
        except Exception:
            pass

    def isatty(self) -> bool:
        return False

    def __getattr__(self, name: str) -> object:
        return getattr(self.stream, name)


# --- The work behind the buttons ---

class Tool:
    def __init__(self, state: State) -> None:
        self.state = state
        self.dash = WebDashboard(state)
        self.res_mon = video.ResourceMonitor()

    def _start(self, name: str, work) -> tuple[bool, str]:
        with self.state.lock:
            if self.state.busy:
                return False, "Something is already running; wait for it to finish."
            self.state.busy = True
        self.state.add(f"--- {name} ---")

        def run() -> None:
            try:
                work()
            except BaseException as exc:  # SystemExit of the backend too
                self.state.add(f"[ERROR] {type(exc).__name__}: {exc}" if str(exc) else f"[ERROR] {type(exc).__name__}")
            finally:
                with self.state.lock:
                    self.state.busy = False
                self.state.add("--- finished ---")

        threading.Thread(target=run, daemon=True).start()
        return True, ""

    @staticmethod
    def _args(argv: list[str]):
        return video.build_parser().parse_args(argv)

    def scan(self) -> tuple[bool, str]:
        def work() -> None:
            video.run_device_scan_command(self._args(["scan"]), self.res_mon, False, dash=self.dash)
        return self._start("Scan of the folder of originals", work)

    def links(self, urls: list[str]) -> tuple[bool, str]:
        good = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))]
        if not good:
            return False, "No link was given."

        def work() -> None:
            for i, url in enumerate(good, start=1):
                self.dash.update(step=f"Link {i}/{len(good)}: {url}", pct=0.0, title=url)
                try:
                    args = self._args([url])
                    video.compress_input(url, args, video.plan_for(args), self.dash, self.res_mon)
                except SystemExit as exc:
                    if exc.code not in (None, 0):
                        self.state.add(f"[ERROR] Link {i}/{len(good)} stopped ({exc}).")
                except Exception as exc:
                    self.state.add(f"[ERROR] Link {i}/{len(good)}: {exc}")

        return self._start(f"{len(good)} link(s)", work)

    def compress(self, path: str, cleanup: Path | None = None) -> tuple[bool, str]:
        target = Path(str(path)).expanduser()
        if not target.exists():
            return False, f"Not found: {target}"

        def work() -> None:
            try:
                args = self._args([str(target)])
                video.compress_input(str(target), args, video.plan_for(args), self.dash, self.res_mon)
            finally:
                if cleanup is not None:
                    import shutil
                    shutil.rmtree(cleanup, ignore_errors=True)

        return self._start(f"Compress {target.name}", work)

    def open_folder(self, key: str) -> tuple[bool, str]:
        if key not in ("inputs_folder", "results_folder"):
            return False, "Unknown folder."
        path = settings.folder_path(key, settings.load())
        try:
            path.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            return False, str(exc)
        return True, ""

    def open_settings(self) -> tuple[bool, str]:
        command = [sys.executable, "-c", "from manifest_pressure import video; video.main()"]
        try:
            if os.name == "nt":
                subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_CONSOLE)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-a", "Terminal"] + command)
            else:
                for terminal in (["x-terminal-emulator", "-e"], ["gnome-terminal", "--"], ["konsole", "-e"], ["xterm", "-e"]):
                    try:
                        subprocess.Popen(terminal + command)
                        break
                    except OSError:
                        continue
        except OSError as exc:
            return False, str(exc)
        return True, ""


# --- The page ---

def ensure_web_app() -> Path | None:
    """Unpack the Flutter page once (again when a new build comes with an update)."""
    try:
        info = WEB_APP_ZIP.stat()
    except OSError:
        return None
    stamp = f"{info.st_size}-{int(info.st_mtime)}"
    marker = WEB_APP_DIR / ".stamp"
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == stamp and (WEB_APP_DIR / "index.html").is_file():
            return WEB_APP_DIR
        if WEB_APP_DIR.exists():
            import shutil
            shutil.rmtree(WEB_APP_DIR, ignore_errors=True)
        WEB_APP_DIR.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(WEB_APP_ZIP) as bundle:
            bundle.extractall(WEB_APP_DIR)
        marker.write_text(stamp, encoding="utf-8")
    except (OSError, zipfile.BadZipFile):
        return None
    return WEB_APP_DIR


class Handler(BaseHTTPRequestHandler):
    tool: Tool
    web_dir: Path

    def log_message(self, fmt: str, *args: object) -> None:  # the window has its own log
        pass

    def _json(self, cargo: object, code: int = 200) -> None:
        body = json.dumps(cargo, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _answer(self, result: tuple[bool, str]) -> None:
        ok, message = result
        self._json({"ok": ok, "error": "" if ok else message})

    def do_GET(self) -> None:  # noqa: N802 (the name http.server wants)
        path = urlparse(self.path).path
        if path == "/api/state":
            self._json(self.tool.state.snapshot())
            return
        self._static(path)

    def _static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        try:
            target = (self.web_dir / rel).resolve()
            target.relative_to(self.web_dir.resolve())
        except (OSError, ValueError):
            self.send_error(404)
            return
        if not target.is_file():
            target = self.web_dir / "index.html"
        try:
            data = target.read_bytes()
        except OSError:
            self.send_error(404)
            return
        kind = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if parsed.path == "/api/upload":
            name = Path(parse_qs(parsed.query).get("name", ["upload"])[0]).name or "upload"
            folder = Path(tempfile.mkdtemp(prefix="mp_upload_"))
            target = folder / re.sub(r'[<>:"/\\|?*]+', "_", name)
            remaining = length
            try:
                with target.open("wb") as out:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        out.write(chunk)
                        remaining -= len(chunk)
            except OSError as exc:
                self._json({"ok": False, "error": str(exc)})
                return
            self._answer(self.tool.compress(str(target), cleanup=folder))
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if parsed.path == "/api/scan":
            self._answer(self.tool.scan())
        elif parsed.path == "/api/links":
            self._answer(self.tool.links(data.get("urls") or []))
        elif parsed.path == "/api/compress":
            self._answer(self.tool.compress(str(data.get("path") or "")))
        elif parsed.path == "/api/open":
            self._answer(self.tool.open_folder(str(data.get("folder") or "")))
        elif parsed.path == "/api/settings":
            self._answer(self.tool.open_settings())
        else:
            self._json({"ok": False, "error": "Unknown command."}, 404)


# --- Opening the window ---

def _browser_app() -> list[str] | None:
    """Chrome or Edge, which can open the page as a window without browser bars."""
    if os.name == "nt":
        roots = [os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("LOCALAPPDATA", "")]
        names = [("Google/Chrome/Application/chrome.exe",), ("Microsoft/Edge/Application/msedge.exe",)]
        for root in roots:
            if not root:
                continue
            for (name,) in names:
                candidate = Path(root) / name
                if candidate.is_file():
                    return [str(candidate)]
    for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        import shutil
        found = shutil.which(name)
        if found:
            return [found]
    return None


def open_window(url: str) -> None:
    browser = _browser_app()
    if browser:
        try:
            subprocess.Popen([*browser, f"--app={url}", "--window-size=1200,820"])
            return
        except OSError:
            pass
    webbrowser.open(url)


def serve(open_window_first: bool = True, simple: bool = False) -> None:
    if simple:
        from manifest_pressure import gui
        gui.main()
        return
    web_dir = ensure_web_app()
    if web_dir is None:
        from manifest_pressure import gui
        gui.main()
        return
    state = State()
    tool = Tool(state)
    Handler.tool, Handler.web_dir = tool, web_dir
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    sys.stdout = Tee(sys.stdout, state)
    sys.stderr = Tee(sys.stderr, state)
    print(f"Manifest Pressure window at {url}  (close this window to stop)", flush=True)
    if open_window_first:
        open_window(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()


def main() -> None:
    serve(simple="--simple" in sys.argv)
