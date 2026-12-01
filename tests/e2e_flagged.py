"""When Flow refuses a clip for "unusual activity", the run must stop at once: no retries,
no more prompts sent, nothing marked failed, and clips that already finished are kept.

Run:  python tests/e2e_flagged.py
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
sys.stdout.reconfigure(encoding="utf-8")
from playwright.async_api import async_playwright  # noqa: E402
from flow_automator import state as st             # noqa: E402
from flow_automator.config import Config            # noqa: E402
from flow_automator.pipeline import Pipeline        # noqa: E402
from flow_automator.prompts import parse_markdown   # noqa: E402
sys.path.insert(0, str(ROOT / "tests"))
from test_core import tiny_mp4                      # noqa: E402

PROMPTS = "## Part\n" + "".join(f"### Line {i:02d}\n```text\n{t}\n```\n" for i, t in enumerate(
    ["A submarine.", "FLAGME waves on rocks.", "A sextant.", "A radio mast.", "A lighthouse."], 1))


def kill_chrome(profile: Path):
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile.name}*' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


async def submitted(port: int) -> int:
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        page = next(p for c in b.contexts for p in c.pages if "/project/" in p.url)
        return await page.evaluate("n")


def main():
    work = Path(tempfile.mkdtemp(prefix="flagged_"))
    site = work / "site"
    (site / "project").mkdir(parents=True)
    acct = '<button aria-label="Google Account: Test User (test@example.com)">TU</button>'
    html = (ROOT / "tests" / "mock_site" / "flow.html").read_text(encoding="utf-8").replace("<body>", "<body>" + acct)
    (site / "project" / "demo.html").write_text(html, encoding="utf-8")
    (site / "sample.mp4").write_bytes(tiny_mp4())
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 8768), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    items, _ = parse_markdown(PROMPTS)
    ok = True
    profile = work / "chrome_flagged"
    try:
        for parallel in (1, 2):
            cfg = Config()
            cfg.output_dir, cfg.downloads_dir = str(work / f"out_{parallel}"), str(work / "Downloads")
            cfg.flow_url = f"http://localhost:8768/project/demo.html?flag=FLAGME&run={parallel}"
            cfg.chrome_profile_dir, cfg.debug_port = str(profile), 9336
            cfg.remove_watermark, cfg.manual_assist, cfg.max_attempts = False, False, 3
            cfg.flow_parallel, cfg.pause_between_prompts_s = parallel, 0.3
            cfg.generation_timeout_s = cfg.upscale_timeout_s = 60
            out = Path(cfg.output_dir)
            store = st.StateStore(out / st.STATE_FILENAME)
            store.sync(items, out)
            notices = []
            t = time.time()
            asyncio.run(Pipeline(cfg, items, store, emit=lambda k, v=None: notices.append(v) if k == "notice" else None).run())
            secs = time.time() - t
            recs = {p.id: store.get(p.id) for p in items}
            sent = asyncio.run(submitted(cfg.debug_port))
            flagged = recs["line_002"]
            good = (flagged["status"] == st.PENDING and flagged.get("attempts", 0) == 0
                    and not any(r["status"] == st.FAILED for r in recs.values())
                    and all(recs[i]["status"] == st.PENDING and recs[i].get("attempts", 0) == 0
                            for i in ("line_003", "line_004", "line_005"))
                    and sent == 2                                   # line 1 and line 2 only: nothing after the flag
                    and any("unusual activity" in (n or "") for n in notices))
            if parallel == 1:                                       # line 1 finished before line 2 was sent: kept
                good &= recs["line_001"]["status"] == st.DONE and (out / "line_001.mp4").exists()
            ok &= good
            print(f"{'OK ' if good else 'BAD'} {parallel} at once: stopped in {secs:.0f} s, prompts sent to Flow: {sent}")
            print("    lines:", [(i, r["status"], r.get("attempts", 0)) for i, r in recs.items()])
            print("    message:", (notices[-1] if notices else None))
            kill_chrome(profile)
            time.sleep(1)
    finally:
        srv.shutdown()
        kill_chrome(profile)
    print("FLAGGED TEST PASSED" if ok else "FLAGGED TEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
