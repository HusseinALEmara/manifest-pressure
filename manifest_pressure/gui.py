"""The desktop window: the same tool as the terminal, with buttons and a live screen.

The window is only a front end. Every job goes through the same functions as the
terminal (`compress_input`, `run_device_scan_command`, `process_links_file`), and a
`GuiDashboard` sends what the terminal would draw to the window instead of the console.
The terminal version stays as it is, and both are installed together.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from manifest_pressure import __version__, settings, video
from manifest_pressure.ui import LiveDashboard

MEDIA_TYPES = [
    ("Pictures, sound and video", "*.mp4 *.mkv *.webm *.mov *.avi *.m4v *.wmv *.flv *.ts "
     "*.mp3 *.m4a *.aac *.wav *.flac *.ogg *.opus *.wma "
     "*.avif *.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff"),
    ("All files", "*.*"),
]


class GuiDashboard(LiveDashboard):
    """The live screen of the window: every value the terminal would draw is sent to it."""

    def __init__(self, messages: "queue.Queue[tuple[str, object]]") -> None:
        super().__init__(use_ansi=False)
        self.messages = messages

    def clear_screen(self) -> None:  # there is nothing to clear in a window
        pass

    def update(self, **values: object) -> None:
        with self.lock:
            self.data.update(values)
            snapshot = dict(self.data)
        self.messages.put(("update", snapshot))

    def close(self) -> None:  # the window stays open between jobs
        pass


class App:
    """The window and its buttons. `tk` and `ttk` are handed in, so this file needs no display to be read."""

    def __init__(self, root: object, tk: object, ttk: object) -> None:
        self.root, self.tk, self.ttk = root, tk, ttk
        self.messages: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.dash = GuiDashboard(self.messages)
        self.res_mon = video.ResourceMonitor()
        self.busy = False
        self.buttons: list[object] = []
        self._last_line = ""
        self._log_lines = 0
        root.title(f"Manifest Pressure {__version__}")
        root.geometry("900x660")
        root.minsize(700, 520)
        self._build()
        root.after(150, self._drain)
        root.after(2000, self._refresh_counts)

    # --- the widgets ---

    def _build(self) -> None:
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text=f"Manifest Pressure {__version__}", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(outer, text="small films that play everywhere - the same tool as the terminal",
                  foreground="#555").pack(anchor="w", pady=(0, 8))

        counts = ttk.Frame(outer)
        counts.pack(fill="x", pady=(0, 8))
        self.count_total = ttk.Label(counts, text="Compressed by the tool on this computer: 0", font=("Segoe UI", 10, "bold"))
        self.count_total.pack(side="left")
        self.count_run = ttk.Label(counts, text="   In this run: 0")
        self.count_run.pack(side="left")

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(0, 8))
        for text, command in (("Choose a file", self.choose_file), ("Paste links", self.paste_links),
                              ("Scan now", self.scan_now), ("Check results", self.check_results),
                              ("Settings (terminal)", self.open_settings), ("Inputs folder", lambda: self.open_folder("inputs_folder")),
                              ("Results folder", lambda: self.open_folder("results_folder"))):
            button = ttk.Button(buttons, text=text, command=command)
            button.pack(side="left", padx=(0, 6))
            self.buttons.append(button)

        self.title_label = ttk.Label(outer, text="Nothing is running.", font=("Segoe UI", 12, "bold"), wraplength=840)
        self.title_label.pack(anchor="w", pady=(4, 2))
        self.step_label = ttk.Label(outer, text="", foreground="#333", wraplength=840)
        self.step_label.pack(anchor="w")
        progress = ttk.Frame(outer)
        progress.pack(fill="x", pady=(4, 8))
        self.bar = ttk.Progressbar(progress, maximum=100.0)
        self.bar.pack(side="left", fill="x", expand=True)
        self.pct_label = ttk.Label(progress, text="  0%", width=8)
        self.pct_label.pack(side="left")

        log_frame = ttk.Frame(outer)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(log_frame, height=16, wrap="word", state="disabled", font=("Consolas", 9))
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")

        self.footer = ttk.Label(outer, text="", foreground="#555")
        self.footer.pack(anchor="w", pady=(6, 0))

    # --- small helpers ---

    def write_log(self, line: str) -> None:
        if not line or line == self._last_line:
            return
        self._last_line = line
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n")
        self._log_lines += 1
        if self._log_lines > 500:
            self.log.delete("1.0", "50.0")
            self._log_lines -= 49
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for button in self.buttons:
            button.configure(state=state)

    def start(self, action, *args: object) -> None:
        if self.busy:
            self.footer.configure(text="Please wait for the running work to finish.")
            return
        self.set_busy(True)
        self.footer.configure(text="Working...")
        thread = threading.Thread(target=self._worker, args=(action, *args), daemon=True)
        thread.start()

    def _worker(self, action, *args: object) -> None:
        try:
            action(*args)
            self.messages.put(("done", ""))
        except BaseException as exc:  # SystemExit of the backend, a pause, everything
            self.messages.put(("error", f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__))

    def _drain(self) -> None:
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if kind == "update":
                    self._show(value)  # type: ignore[arg-type]
                elif kind == "done":
                    self.set_busy(False)
                    self.footer.configure(text="Finished.")
                    self._refresh_counts()
                elif kind == "error":
                    self.set_busy(False)
                    self.write_log(f"Stopped: {value}")
                    self.footer.configure(text="Stopped. See the line above.")
                    self._refresh_counts()
        except queue.Empty:
            pass
        self.root.after(150, self._drain)

    def _show(self, data: dict) -> None:
        step = str(data.get("step") or "")
        pct = float(data.get("pct") or 0.0)
        title = str(data.get("title") or "")
        if not title and data.get("film"):
            title = str(data["film"][0])
        if title:
            self.title_label.configure(text=title)
        if step:
            self.step_label.configure(text=step)
        self.bar["value"] = max(0.0, min(100.0, pct))
        self.pct_label.configure(text=f"{pct:3.0f}%")
        self.root.title(f"{pct:.0f}% - Manifest Pressure {__version__}")
        self.write_log(f"{step} | {pct:.0f}%")
        if data.get("compressed_total") is not None:
            self.count_total.configure(text=f"Compressed by the tool on this computer: {data['compressed_total']}")
            self.count_run.configure(text=f"   In this run: {data.get('compressed_now', 0)}")

    def _refresh_counts(self) -> None:
        try:
            from manifest_pressure import device_scan as ds
            self.count_total.configure(text=f"Compressed by the tool on this computer: {ds.count_compressed_files()}")
        except Exception:
            pass
        self.root.after(2000, self._refresh_counts)

    def _args(self, argv: list[str]):
        return video.build_parser().parse_args(argv)

    # --- the buttons ---

    def choose_file(self) -> None:
        from tkinter import filedialog
        chosen = filedialog.askopenfilename(title="Choose a picture, sound or video file", filetypes=MEDIA_TYPES)
        if not chosen:
            return
        args = self._args([chosen])
        plan = video.plan_for(args)
        self.start(video.compress_input, chosen, args, plan, self.dash, self.res_mon)

    def paste_links(self) -> None:
        tk, ttk = self.tk, self.ttk
        window = tk.Toplevel(self.root)
        window.title("Paste links")
        window.geometry("620x320")
        ttk.Label(window, text="One link per line (http:// or https://):").pack(anchor="w", padx=10, pady=(10, 4))
        text = tk.Text(window, height=12, wrap="word")
        text.pack(fill="both", expand=True, padx=10)

        def take() -> None:
            urls = [line.strip() for line in text.get("1.0", "end").splitlines() if line.strip().startswith(("http://", "https://"))]
            window.destroy()
            if urls:
                self.start(self._compress_links, urls)

        ttk.Button(window, text="Compress these links", command=take).pack(pady=8)

    def _compress_links(self, urls: list[str]) -> None:
        for i, url in enumerate(urls, start=1):
            self.dash.update(step=f"Link {i}/{len(urls)}", pct=0.0, title=url)
            args = self._args([url])
            plan = video.plan_for(args)
            try:
                video.compress_input(url, args, plan, self.dash, self.res_mon)
            except (SystemExit, Exception) as exc:
                if isinstance(exc, SystemExit) and exc.code in (None, 0):
                    continue
                self.messages.put(("update", {**self.dash.data, "step": f"Link {i}/{len(urls)} failed: {exc}", "pct": 0.0}))

    def scan_now(self) -> None:
        args = self._args(["scan"])
        self.start(video.run_device_scan_command, args, self.res_mon, False, dash=self.dash)

    def check_results(self) -> None:
        from tkinter import messagebox
        from manifest_pressure import device_scan as ds
        total = ds.count_compressed_files()
        folder = settings.folder_path("results_folder", settings.load())
        messagebox.showinfo("Compressed files", f"On this computer, made by the tool: {total}\n\nResults folder:\n{folder}")

    def open_settings(self) -> None:
        """The whole settings menu is the terminal one: it is opened in its own console."""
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
            self.footer.configure(text=f"The terminal menu could not be opened ({exc}). Run `mfpc` yourself.")

    def open_folder(self, key: str) -> None:
        path = settings.folder_path(key, settings.load())
        path.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            self.footer.configure(text=f"Cannot open {path} ({exc})")


def main() -> None:
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    App(root, tk, ttk)
    root.mainloop()
