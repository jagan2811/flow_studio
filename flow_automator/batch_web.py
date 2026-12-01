"""Veo Mark Remover window: a local web interface shown in an Edge (or Chrome) app window.

The page talks to this process over http://127.0.0.1 with a per-launch secret token, so
other websites can't drive it. File and folder pickers are the native Windows dialogs.

Usage: "Veo Mark Remover.exe" [videos or folders...] [--out FOLDER] [--4k] [--auto] [--no-window]
  --4k         turn on "Upscale to 4K"
  --auto       start straight away; quit when the batch is done
  --no-window  serve only (prints the address), for testing
"""
from __future__ import annotations

import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .batch_core import VIDEO_EXTS, Engine, log, setup_logging
from .config import APP_DIR

WEB_DIR = Path(__file__).resolve().parent / "web"


# ---------------------------------------------------------------------- native dialogs
class Dialogs:
    """Runs Tk file dialogs on one dedicated thread (Tk must stay on a single thread)."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)

        def poll():
            try:
                while True:
                    fn, args, box = self.q.get_nowait()
                    try:
                        root.lift()
                        box.put(getattr(filedialog, fn)(parent=root, **args))
                    except Exception as e:
                        box.put(e)
            except queue.Empty:
                pass
            root.after(100, poll)
        root.after(100, poll)
        root.mainloop()

    def ask(self, fn: str, **args):
        box: queue.Queue = queue.Queue()
        self.q.put((fn, args, box))
        res = box.get()
        if isinstance(res, Exception):
            raise res
        return res


# ---------------------------------------------------------------------- HTTP
class App:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.dialogs = Dialogs()
        self.token = secrets.token_hex(16)
        self.last_seen = time.time()
        self.bye_at = 0.0

    def api(self, name: str, body: dict):
        e = self.engine
        s = e.settings
        if name == "state":
            return e.snapshot()
        if name == "bye":                           # a window is closing
            self.bye_at = time.time()
            return {}
        if name == "add_files":
            files = self.dialogs.ask("askopenfilenames", title="Choose videos (up to 100)",
                                     initialdir=s.get("last_dir"),
                                     filetypes=[("Videos", " ".join(f"*{x}" for x in sorted(VIDEO_EXTS))),
                                                ("All files", "*.*")])
            return {"added": e.add_paths(files) if files else 0}
        if name == "add_paths":                     # from a second launch (e.g. videos dropped on the icon)
            return {"added": e.add_paths([p for p in body.get("paths", []) if Path(p).exists()])}
        if name == "add_folder":
            d = self.dialogs.ask("askdirectory", title="Folder with videos", initialdir=s.get("last_dir"))
            if not d:
                return {"added": 0}
            n = e.add_paths([d])
            if not n:
                e.notice("No new videos (.mp4 .mov .m4v .webm .mkv) in that folder.", "warn")
            return {"added": n}
        if name == "choose_output":
            d = self.dialogs.ask("askdirectory", title="Save cleaned videos to",
                                 initialdir=s.get("output_dir") or s.get("last_dir"))
            if d:
                e.update_settings({"output_dir": d, "same_folder": False})
            return {}
        if name == "settings":
            e.update_settings(body)
            return {}
        if name == "remove":
            e.remove(body.get("ids", []))
            return {}
        if name == "clear":
            e.clear()
            return {}
        if name in ("start", "retry"):
            err = e.start(only_failed=(name == "retry"))
            if err:
                e.notice(err, "warn")
            return {"error": err}
        if name == "stop":
            e.stop()
            return {}
        if name == "open":
            iid = body.get("id")
            if iid is not None:
                it = e.items.get(str(iid))
                target = it.out if it and it.out and it.out.exists() and it.state == "done" else (it.path if it else None)
            else:
                target = e.output_folder()
                if target:
                    target.mkdir(parents=True, exist_ok=True)
            if target:
                os.startfile(target)
            return {}
        raise KeyError(name)


def make_handler(app: App):
    html = (WEB_DIR / "batch.html").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str, cache: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, OSError):
                pass                                # window closed mid-request

        def _authed(self, qs) -> bool:
            tok = self.headers.get("X-Token") or (qs.get("t") or [""])[0]
            return secrets.compare_digest(tok, app.token)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if not self._authed(qs):
                return self._send(403, b"forbidden", "text/plain")
            app.last_seen = time.time()
            if u.path == "/":
                page = html.replace("__TOKEN__", app.token)
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if u.path.startswith("/thumb/"):
                p = app.engine.thumb_path(u.path.rsplit("/", 1)[-1])
                if not p:
                    return self._send(404, b"", "text/plain")
                return self._send(200, p.read_bytes(), "image/jpeg", cache=True)
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            u = urlparse(self.path)
            if not self._authed(parse_qs(u.query)) or not u.path.startswith("/api/"):
                return self._send(403, b"forbidden", "text/plain")
            app.last_seen = time.time()
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                res = app.api(u.path[5:], body)
                return self._send(200, json.dumps(res).encode(), "application/json")
            except KeyError:
                return self._send(404, b"{}", "application/json")
            except Exception as e:
                log.exception("api %s failed", u.path)
                return self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    return Handler


# ---------------------------------------------------------------------- window
def find_browser() -> str | None:
    pf = [os.environ.get(k) for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
    for base in filter(None, pf):
        for rel in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            p = Path(base) / rel
            if p.exists():
                return str(p)
    return None


WINDOW_PROFILE = APP_DIR / "window_profile"     # own browser profile: separate process, own window size
RUNNING_FILE = APP_DIR / "running.json"           # address of the copy that is running now
NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def open_window(url: str, profile: Path = WINDOW_PROFILE) -> subprocess.Popen | None:
    exe = find_browser()
    if not exe:
        webbrowser.open(url)
        return None
    # opens maximized (fills the screen, keeps the title bar and close button)
    return subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--start-maximized",
                             "--no-first-run", "--no-default-browser-check", "--disable-sync",
                             "--disable-features=Translate,msEdgeSidebarV2"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def maximize_window(title: str, timeout: float = 15.0):
    """Maximize the app window once it shows (Edge may restore a remembered size instead).
    Runs in a background thread; matches the page title exactly."""
    def work():
        try:
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32
            end = time.time() + timeout
            while time.time() < end:
                found = []

                @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
                def cb(h, _):
                    n = u.GetWindowTextLengthW(h)
                    if n and u.IsWindowVisible(h):
                        b = ctypes.create_unicode_buffer(n + 1)
                        u.GetWindowTextW(h, b, n + 1)
                        if b.value == title:
                            found.append(h)
                    return True
                u.EnumWindows(cb, 0)
                if found:
                    time.sleep(0.4)                 # let the window finish its own placement first
                    for h in found:
                        u.ShowWindow(h, 3)          # SW_MAXIMIZE
                    return
                time.sleep(0.3)
        except Exception as e:
            log.debug("maximize failed: %s", e)
    threading.Thread(target=work, daemon=True).start()


def close_leftover_windows(profile: Path = WINDOW_PROFILE):
    """Close app windows left by an earlier run that ended abnormally (they can't reach anything)."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
          "Where-Object { $_.CommandLine -like ('*' + $env:VMR_PROFILE + '*') } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=dict(os.environ, VMR_PROFILE=str(profile)),
                       capture_output=True, timeout=20, creationflags=NO_WINDOW_FLAG)
    except Exception as e:
        log.debug("could not close leftover windows: %s", e)


def single_instance(name: str = "VeoMarkRemover"):
    """Hold a named mutex while running. Returns the handle, or None if another copy is running."""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.CreateMutexW(None, False, f"Local\\{name}.SingleInstance")
        if k.GetLastError() == 183:                 # ERROR_ALREADY_EXISTS
            k.CloseHandle(h)
            return None
        return h
    except Exception:
        return True


def hand_over(paths: list[str]) -> bool:
    """Another copy is running: give it our videos and open one more window on it."""
    try:
        info = json.loads(RUNNING_FILE.read_text(encoding="utf-8"))
        url, token = info["url"], info["token"]
        if paths:
            import urllib.request
            req = urllib.request.Request(url.split("?")[0] + f"api/add_paths?t={token}",
                                         data=json.dumps({"paths": paths}).encode(),
                                         headers={"Content-Type": "application/json", "X-Token": token})
            urllib.request.urlopen(req, timeout=10).read()
        open_window(url)
        return True
    except Exception as e:
        log.warning("could not reach the running copy: %s", e)
        return False


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    auto, headless = "--auto" in args, "--no-window" in args
    out = None
    if "--out" in args:
        i = args.index("--out")
        out = args[i + 1] if i + 1 < len(args) else None
        del args[i:i + 2]
    paths = [a for a in args if not a.startswith("--")]

    setup_logging()
    mutex = None
    if not headless:
        mutex = single_instance()
        log.info("starting (pid %s, %s)", os.getpid(), "first copy" if mutex is not None else "another copy is running")
        if mutex is None:
            if hand_over(paths):
                return
            log.warning("another copy seems stuck; starting anyway")
        close_leftover_windows()
    engine = Engine()
    if out:
        engine.update_settings({"output_dir": out, "same_folder": False})
    if "--4k" in args:
        engine.update_settings({"upscale_4k": True})
    app = App(engine)
    class QuietServer(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            log.debug("request from %s failed", client_address, exc_info=True)

    server = QuietServer(("127.0.0.1", 0), make_handler(app))
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={app.token}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if paths:
        engine.add_paths(paths)

    win = None
    if headless:
        print(url, flush=True)
    else:
        try:
            RUNNING_FILE.write_text(json.dumps({"pid": os.getpid(), "url": url, "token": app.token}), encoding="utf-8")
        except OSError:
            pass
        win = open_window(url)
        maximize_window("Veo Mark Remover")
    launched = time.time()
    log.info("window opened at %s", url.split("?")[0])

    try:
        started = False
        while True:
            time.sleep(0.3)
            if win is not None and win.poll() is not None and time.time() - launched < 8:
                # the browser handed the window to an instance that was already open:
                # watch the page's own requests instead of the process
                log.info("browser handed the window to an existing instance")
                win = None
            if auto:
                if not started and engine.items and all(i.state != "new" for i in engine.items.values()):
                    err = engine.start()
                    started = True
                    if err:
                        log.error("auto start: %s", err)
                        break
                if started and not engine.running:
                    time.sleep(1.0)               # let the window show the final state
                    break
            if win is not None and win.poll() is not None:
                break                             # window closed: stop any batch and quit
            if win is None and not headless and not engine.running:
                quiet = time.time() - app.last_seen
                if (app.bye_at and quiet > 3) or quiet > 90:
                    break                         # last window said goodbye (or went silent): quit
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()
        server.shutdown()
        if win is not None and win.poll() is None:
            win.terminate()
        if not headless:
            try:
                RUNNING_FILE.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    main()
