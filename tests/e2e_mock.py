"""End-to-end run against local mock copies of Flow and the remover, in real Chrome.

Uses a throwaway Chrome profile and port 9333, spends no Flow credits.
Run:  python tests/e2e_mock.py
"""
import asyncio
import functools
import http.server
import logging
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flow_automator import state as st           # noqa: E402
from flow_automator.config import Config          # noqa: E402
from flow_automator.pipeline import Pipeline      # noqa: E402
from flow_automator.prompts import load_prompts   # noqa: E402
from flow_automator.util import video_size        # noqa: E402
from test_core import tiny_mp4                     # noqa: E402

PROMPTS = """## Part one
### Line 01
```text
A submarine in dark water.
```
### Line 02
**Explainer card, not a Flow clip:** chart.
### Line 03
```text
FAILME this one is refused by the mock.
```
### Line 04
```text
A periscope cutting through waves.
```
"""


def serve(folder: Path, port: int):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def kill_chrome(profile: Path):
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' or Name='msedge.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile.name}*' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    work = Path(tempfile.mkdtemp(prefix="flowauto_e2e_"))
    site = work / "site"
    shutil.copytree(ROOT / "tests" / "mock_site", site)
    (site / "sample.mp4").write_bytes(tiny_mp4())
    srv = serve(site, 8765)
    md = work / "prompts.md"
    md.write_text(PROMPTS, encoding="utf-8")

    cfg = Config()
    cfg.prompts_file = str(md)
    cfg.output_dir = str(work / "out")
    cfg.downloads_dir = str(work / "Downloads")
    cfg.flow_url = "http://localhost:8765/flow.html?fail=FAILME"
    cfg.remover_url = "http://127.0.0.1:8765/remover.html"
    cfg.watermark_method = "website"      # the mock clips aren't decodable, so test the browser path here
    cfg.chrome_profile_dir = str(work / "chrome_profile_e2e")
    cfg.debug_port = 9333
    cfg.manual_assist = False
    cfg.max_attempts = 1
    cfg.pause_between_prompts_s = 0.5
    cfg.generation_timeout_s = 60
    cfg.upscale_timeout_s = 60
    cfg.cleanup_timeout_s = 60

    items, _ = load_prompts(md)
    out = Path(cfg.output_dir)
    store = st.StateStore(out / st.STATE_FILENAME)
    store.sync(items, out, str(md))
    ok = True
    try:
        asyncio.run(Pipeline(cfg, items, store).run())
        expect = {"line_001": st.DONE, "line_002": st.SKIPPED, "line_003": st.FAILED, "line_004": st.DONE}
        for k, want in expect.items():
            got = store.get(k)
            flag = "OK " if got["status"] == want else "BAD"
            ok &= got["status"] == want
            print(f"{flag} {k}: {got['status']} (want {want}) {got.get('error', '')}")
        for k in ("line_001", "line_004"):
            f = out / f"{k}.mp4"
            print(f"   {f.name}: exists={f.exists()} size={video_size(f) if f.exists() else None}")
            ok &= f.exists() and video_size(f) == (1920, 1080)
        left = list(Path(cfg.downloads_dir).glob("*.mp4"))
        print("   left in Downloads:", [p.name for p in left])
        ok &= not left

        # second run: nothing is repeated, the failed line stays failed until retried
        print("--- second run (should do nothing) ---")
        store.sync(items, out, str(md))
        asyncio.run(Pipeline(cfg, items, store).run())
        print("--- retry failed line 3 (the mock refuses a prompt only once) ---")
        store.reset_failed()
        asyncio.run(Pipeline(cfg, items, store).run())
        got = store.get("line_003")["status"]
        print(("OK " if got == st.DONE else "BAD") + f" line_003 after retry: {got}")
        ok &= got == st.DONE

        print("--- out of credits: the run must stop and leave the line pending ---")
        (site / "project").mkdir()
        shutil.copy(site / "flow.html", site / "project" / "nocredits.html")
        cfg.flow_url = "http://localhost:8765/project/nocredits.html"
        store.reset(["line_004"], keep_raw=False)
        store.reset(["line_001"], keep_raw=False)
        asyncio.run(Pipeline(cfg, items, store).run())
        r4, r1 = store.get("line_004"), store.get("line_001")
        good = (r1["status"] == st.PENDING and "Insufficient credits" in r1.get("note", "")
                and r4["status"] == st.PENDING and (out / "line_004.mp4").exists())
        print(("OK " if good else "BAD") + f" line_001: {r1['status']} ({r1.get('note')}); "
              f"line_004 untouched: {r4['status']}, old file kept: {(out / 'line_004.mp4').exists()}")
        ok &= good
    finally:
        srv.shutdown()
        kill_chrome(Path(cfg.chrome_profile_dir))
    print("E2E PASSED" if ok else "E2E FAILED", "-", work)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
