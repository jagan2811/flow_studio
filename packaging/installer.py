"""Setup wizard for Veo Mark Remover (per-user install, no admin rights needed).

Built by build_installer.bat into dist\\VeoMarkRemover-Setup.exe with the app exe inside.

  VeoMarkRemover-Setup.exe                 install wizard
  VeoMarkRemover-Setup.exe --silent        install with defaults, no window
  <install dir>\\uninstall.exe --uninstall  remove (Settings > Apps runs this)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import winreg
from pathlib import Path
from tkinter import filedialog, messagebox

APP = "Veo Mark Remover"
VERSION = "1.5.1"
EXE = f"{APP}.exe"
REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\VeoMarkRemover"
DEFAULT_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Programs" / APP
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP
START_MENU = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

COLORS = {"bg": "#6b7078", "card": "#c6cacf", "ink": "#232529", "muted": "#e4e6e9", "yellow": "#f1f10c", "dark": "#2b2e34"}


def bundled(name: str) -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / name


def desktop_dir() -> Path:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                             capture_output=True, text=True, creationflags=NO_WINDOW, timeout=20).stdout.strip()
        if out:
            return Path(out)
    except Exception:
        pass
    return Path.home() / "Desktop"


def make_shortcut(lnk: Path, target: Path, workdir: Path):
    ps = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); $s.TargetPath = $env:TGT; "
          "$s.WorkingDirectory = $env:WD; $s.IconLocation = $env:TGT + ',0'; "
          "$s.Description = 'Remove Veo and Gemini marks from videos'; $s.Save()")
    env = dict(os.environ, LNK=str(lnk), TGT=str(target), WD=str(workdir))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, creationflags=NO_WINDOW,
                   capture_output=True, timeout=30, check=True)


def ffmpeg_installed() -> bool:
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return True
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    return winget.exists() and any(winget.glob("*FFmpeg*/**/bin/ffmpeg.exe"))


def launch_detached(exe: Path):
    """Start the app outside this setup process.

    A packaged exe runs its children inside a job that Windows closes, killing them, when the
    setup exits. Explorer starts the app as its own process, so it keeps running."""
    try:
        subprocess.Popen(["explorer.exe", str(exe)], close_fds=True)
    except OSError:
        os.startfile(exe)


def app_running(target_dir: Path) -> bool:
    exe = (target_dir / EXE).resolve()
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, creationflags=NO_WINDOW).stdout
    return EXE.lower() in out.lower() and exe.exists()


# ---------------------------------------------------------------------- install / uninstall
def install(target: Path, desktop: bool, install_ffmpeg: bool, log=print) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    log("Copying the app...")
    shutil.copy2(bundled(EXE), target / EXE)
    shutil.copy2(sys.executable if getattr(sys, "frozen", False) else __file__, target / "uninstall.exe")
    log("Adding shortcuts...")
    START_MENU.mkdir(parents=True, exist_ok=True)
    make_shortcut(START_MENU / f"{APP}.lnk", target / EXE, target)
    if desktop:
        make_shortcut(desktop_dir() / f"{APP}.lnk", target / EXE, target)
    log("Registering in Settings > Apps...")
    size_kb = sum(p.stat().st_size for p in target.iterdir() if p.is_file()) // 1024
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
        for name, val in (("DisplayName", APP), ("DisplayVersion", VERSION), ("Publisher", APP),
                          ("DisplayIcon", f'"{target / EXE}",0'), ("InstallLocation", str(target)),
                          ("UninstallString", f'"{target / "uninstall.exe"}" --uninstall'),
                          ("QuietUninstallString", f'"{target / "uninstall.exe"}" --uninstall --silent')):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
        for name, val in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", size_kb)):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, val)
    if install_ffmpeg and not ffmpeg_installed():
        log("Installing FFmpeg with winget (this can take a few minutes)...")
        r = subprocess.run(["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--accept-source-agreements",
                            "--accept-package-agreements", "--silent"], capture_output=True, text=True,
                           creationflags=NO_WINDOW)
        if r.returncode != 0:
            log("FFmpeg could not be installed automatically. Run: winget install Gyan.FFmpeg")
    log("Done.")
    return target / EXE


def installed_dir() -> Path | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
            return Path(winreg.QueryValueEx(k, "InstallLocation")[0])
    except OSError:
        return None


def uninstall(remove_settings: bool):
    target = installed_dir() or Path(sys.executable).parent
    for lnk in (START_MENU / f"{APP}.lnk", desktop_dir() / f"{APP}.lnk"):
        lnk.unlink(missing_ok=True)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_KEY)
    except OSError:
        pass
    (target / EXE).unlink(missing_ok=True)
    if remove_settings:
        shutil.rmtree(DATA_DIR, ignore_errors=True)
    # the running uninstaller can't delete itself: a short-lived cmd removes the folder after we exit
    subprocess.Popen(f'cmd /c ping 127.0.0.1 -n 3 >nul & rmdir /s /q "{target}"',
                     creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0), close_fds=True)


# ---------------------------------------------------------------------- wizard window
class Wizard(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP} Setup")
        self.geometry("560x430")
        self.resizable(False, False)
        self.configure(bg=COLORS["bg"])
        try:
            self.iconbitmap(str(bundled("veo.ico")))
        except Exception:
            pass
        self.v_dir = tk.StringVar(value=str(installed_dir() or DEFAULT_DIR))
        self.v_desktop = tk.BooleanVar(value=True)
        self.v_ffmpeg = tk.BooleanVar(value=not ffmpeg_installed())
        self.v_launch = tk.BooleanVar(value=True)
        self._page_welcome()

    def _clear(self):
        for w in self.winfo_children():
            w.destroy()

    def _title(self, big, small):
        tk.Label(self, text=big, bg=COLORS["bg"], fg="white", font=("Segoe UI Light", 26), anchor="w").pack(fill="x", padx=28, pady=(26, 0))
        tk.Label(self, text=small, bg=COLORS["bg"], fg=COLORS["muted"], font=("Segoe UI", 10), anchor="w",
                 justify="left", wraplength=500).pack(fill="x", padx=30, pady=(2, 14))

    def _button(self, parent, text, cmd, kind="yellow"):
        bg = {"yellow": COLORS["yellow"], "light": COLORS["card"], "dark": COLORS["dark"]}[kind]
        fg = "white" if kind == "dark" else COLORS["ink"]
        return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg, activebackground=bg, relief="flat",
                         font=("Segoe UI Semibold", 10), padx=22, pady=7, cursor="hand2", bd=0)

    def _check(self, parent, text, var):
        return tk.Checkbutton(parent, text=text, variable=var, bg=COLORS["card"], fg=COLORS["ink"],
                              activebackground=COLORS["card"], selectcolor="white", font=("Segoe UI", 10), anchor="w")

    def _page_welcome(self):
        self._clear()
        upgrading = installed_dir() is not None
        self._title(f"{APP} {VERSION}", "Removes Flow's \"Veo\" text and Gemini's sparkle from up to 100 videos at once, "
                    "on this PC. " + ("An earlier version is installed and will be updated." if upgrading else ""))
        card = tk.Frame(self, bg=COLORS["card"])
        card.pack(fill="x", padx=26)
        tk.Label(card, text="Install to", bg=COLORS["card"], fg=COLORS["ink"], font=("Segoe UI", 10)).pack(anchor="w", padx=16, pady=(14, 4))
        row = tk.Frame(card, bg=COLORS["card"])
        row.pack(fill="x", padx=16)
        tk.Entry(row, textvariable=self.v_dir, font=("Segoe UI", 10), relief="flat").pack(side="left", fill="x", expand=True, ipady=5)
        self._button(row, "Browse...", self._browse, "light").pack(side="left", padx=(8, 0))
        opts = tk.Frame(card, bg=COLORS["card"])
        opts.pack(fill="x", padx=12, pady=(10, 14))
        self._check(opts, "Create a desktop shortcut", self.v_desktop).pack(anchor="w")
        if ffmpeg_installed():
            tk.Label(opts, text="FFmpeg is already installed on this PC.", bg=COLORS["card"], fg="#4d6a17",
                     font=("Segoe UI", 9)).pack(anchor="w", padx=4, pady=(4, 0))
        else:
            self._check(opts, "Install FFmpeg with winget (required to process videos)", self.v_ffmpeg).pack(anchor="w")
        tk.Label(self, text="Installs for your user account only; no administrator rights needed.", bg=COLORS["bg"],
                 fg=COLORS["muted"], font=("Segoe UI", 9)).pack(anchor="w", padx=30, pady=(12, 0))
        bar = tk.Frame(self, bg=COLORS["bg"])
        bar.pack(side="bottom", fill="x", padx=26, pady=22)
        self._button(bar, "Install", self._do_install).pack(side="right")
        self._button(bar, "Cancel", self.destroy, "light").pack(side="right", padx=8)

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.v_dir.get())
        if d:
            self.v_dir.set(str(Path(d) / APP) if Path(d).name != APP else d)

    def _do_install(self):
        target = Path(self.v_dir.get().strip().strip('"'))
        if app_running(target):
            messagebox.showwarning(APP, f"{APP} is running. Close it, then press Install again.")
            return
        self._clear()
        self._title("Installing...", "")
        self.v_status = tk.StringVar(value="Starting...")
        tk.Label(self, textvariable=self.v_status, bg=COLORS["bg"], fg="white", font=("Segoe UI", 11)).pack(anchor="w", padx=30)

        def work():
            try:
                exe = install(target, self.v_desktop.get(), self.v_ffmpeg.get(),
                              log=lambda m: self.after(0, self.v_status.set, m))
                self.after(0, self._page_done, exe, None)
            except Exception as e:
                self.after(0, self._page_done, None, e)
        threading.Thread(target=work, daemon=True).start()

    def _page_done(self, exe, err):
        self._clear()
        if err:
            self._title("Setup failed", str(err))
            bar = tk.Frame(self, bg=COLORS["bg"])
            bar.pack(side="bottom", fill="x", padx=26, pady=22)
            self._button(bar, "Close", self.destroy).pack(side="right")
            return
        self._title("All set", f"{APP} is installed. Find it in the Start menu"
                    + (" or on your desktop." if self.v_desktop.get() else ".")
                    + " To remove it later: Settings > Apps > Installed apps.")
        card = tk.Frame(self, bg=COLORS["card"])
        card.pack(fill="x", padx=26)
        self._check(card, f"Open {APP} now", self.v_launch).pack(anchor="w", padx=12, pady=12)
        bar = tk.Frame(self, bg=COLORS["bg"])
        bar.pack(side="bottom", fill="x", padx=26, pady=22)

        def finish():
            if self.v_launch.get():
                launch_detached(exe)
            self.destroy()
        self._button(bar, "Finish", finish).pack(side="right")


def run_uninstall_ui(silent: bool):
    if silent:
        uninstall(remove_settings=False)
        return
    root = tk.Tk()
    root.withdraw()
    if not messagebox.askyesno(f"Uninstall {APP}", f"Remove {APP} from this PC?"):
        return
    target = installed_dir()
    if target and app_running(target):
        messagebox.showwarning(APP, f"{APP} is running. Close it, then try again.")
        return
    keep = messagebox.askyesno(f"Uninstall {APP}", "Keep your settings and log files?\n(Your videos are never touched.)")
    uninstall(remove_settings=not keep)
    messagebox.showinfo(f"Uninstall {APP}", f"{APP} has been removed.")


def main():
    args = sys.argv[1:]
    silent = "--silent" in args
    if "--uninstall" in args:
        run_uninstall_ui(silent)
        return
    if silent:
        # no window in silent mode: errors go to %TEMP%\VeoMarkRemover-Setup.log and the exit code
        logfile = Path(os.environ.get("TEMP", Path.home())) / "VeoMarkRemover-Setup.log"
        dir_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--dir=")), None)
        target = Path(dir_arg) if dir_arg else DEFAULT_DIR
        try:
            for _ in range(10):                     # a just-closed app may hold its file a moment
                if not app_running(target):
                    break
                time.sleep(1)
            else:
                raise RuntimeError(f"{APP} is running; close it and run setup again")
            exe = install(target, desktop="--no-desktop" not in args,
                          install_ffmpeg="--ffmpeg" in args, log=lambda m: None)
        except Exception as e:
            logfile.write_text(f"{time.ctime()}  install failed: {e}\n", encoding="utf-8")
            sys.exit(1)
        logfile.write_text(f"{time.ctime()}  installed {APP} {VERSION} to {target}\n", encoding="utf-8")
        if "--launch" in args:                      # same path as ticking "Open ... now" and Finish
            launch_detached(exe)
        return
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    Wizard().mainloop()


if __name__ == "__main__":
    main()
