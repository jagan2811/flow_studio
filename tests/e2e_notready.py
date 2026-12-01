"""When Flow isn't ready (no prompt box / wrong settings), lines must stay pending with no tries used.

Run:  python tests/e2e_notready.py
"""
import asyncio
import functools
import http.server
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from flow_automator import state as st           # noqa: E402
from flow_automator.config import Config          # noqa: E402
from flow_automator.pipeline import Pipeline      # noqa: E402
from flow_automator.prompts import parse_markdown  # noqa: E402

PROMPTS = "## Part\n### Line 01\n```text\nA submarine.\n```\n### Line 02\n```text\nWaves on rocks.\n```\n### Line 03\n```text\nA sextant.\n```\n"


def kill_chrome(profile: Path):
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile.name}*' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


def main():
    work = Path(tempfile.mkdtemp(prefix="notready_"))
    site = work / "site" / "project"
    site.mkdir(parents=True)
    mock = (ROOT / "tests" / "mock_site" / "flow.html").read_text(encoding="utf-8")
    (site / "noprompt.html").write_text("<html><body><h1>Sign in to continue</h1></body></html>", encoding="utf-8")
    (site / "badchip.html").write_text(mock.replace("Video · 720p · 8s crop_16_9 x1", "Nano Banana 2.1 crop_16_9 x2"), encoding="utf-8")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(work / "site"))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 8767), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    items, _ = parse_markdown(PROMPTS)
    ok = True
    try:
        for name, page, parallel, expect in (("not signed in / no project", "noprompt", 1, "isn't ready"),
                                             ("wrong settings chip", "badchip", 2, "settings aren't right")):
            cfg = Config()
            cfg.output_dir, cfg.downloads_dir = str(work / f"out_{page}"), str(work / "Downloads")
            cfg.flow_url = f"http://localhost:8767/project/{page}.html"
            cfg.chrome_profile_dir, cfg.debug_port = str(work / "chrome_notready"), 9335
            cfg.remove_watermark, cfg.manual_assist, cfg.max_attempts = False, False, 2
            cfg.flow_parallel = parallel
            out = Path(cfg.output_dir)
            store = st.StateStore(out / st.STATE_FILENAME)
            store.sync(items, out)
            notices = []
            t = time.time()
            asyncio.run(Pipeline(cfg, items, store, emit=lambda k, v=None: notices.append(v) if k == "notice" else None).run())
            recs = [store.get(p.id) for p in items]
            good = all(r["status"] == st.PENDING and r.get("attempts", 0) == 0 for r in recs) \
                and any(expect in (n or "") for n in notices)
            ok &= good
            print(f"{'OK ' if good else 'BAD'} {name} ({parallel} at once): stopped in {time.time() - t:.0f} s")
            print("    lines:", [(p.id, r["status"], r.get("attempts", 0)) for p, r in zip(items, recs)])
            print("    message:", notices[-1] if notices else None)
    finally:
        srv.shutdown()
        kill_chrome(work / "chrome_notready")
    print("NOT-READY TEST PASSED" if ok else "NOT-READY TEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
