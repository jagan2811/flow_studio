"""Flow Studio end to end against the mock Flow site (throwaway Chrome profile, no credits used).

Run:  python tests/e2e_studio.py      (screenshots go to tests/out/)
"""
import asyncio
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from playwright.async_api import async_playwright          # noqa: E402
from test_core import tiny_mp4                              # noqa: E402
from flow_automator.config import Config                    # noqa: E402
from flow_automator.util import video_size                  # noqa: E402

PROMPTS = """## The Spark
### Line 01
*Narration:* First.
```text
A submarine glides through dark water.
```
### Line 02
**Explainer card, not a Flow clip:** chart.
### Line 03
```text
Waves breaking on dark rocks at dusk.
```
### Line 04
```text
A brass sextant on a chart table.
```
### Line 05
```text
A navigation satellite above the curved horizon.
```
### Line 06
```text
Tall radio masts on a coastline at dusk.
```
### Line 07
```text
A periscope cutting through grey waves.
```
"""
EXPECTED = ["line_001.mp4", "line_003.mp4", "line_004.mp4", "line_005.mp4", "line_006.mp4", "line_007.mp4"]
ACCOUNT = ('<button aria-label="Google Account: Test User (test@example.com)" style="position:fixed;top:4px;right:4px">TU</button>'
           '<div role="button" aria-label="Account details" style="position:fixed;top:4px;right:50px" '
           'onclick="document.getElementById(&quot;acctp&quot;).hidden=false">PRO</div>'
           '<span class="header-title" style="position:fixed;top:4px;left:4px">Demo project</span>'
           # like Flow's account panel: it stays open until its own close button is pressed
           '<div id="acctp" hidden style="position:fixed;top:40px;right:4px;background:#fff;padding:8px">'
           '<button aria-label="Close account panel" onclick="this.parentNode.hidden=true">close</button>'
           '<div aria-label="Credits display">movie_filter_auto <a>1,240 Google Flow credits</a> Resets on 28 Nov at 21:29</div>'
           '<div aria-label="AI credits display"><a>50 AI credits</a> Used when you are out of Google Flow credits</div></div>')


def kill_chrome(profile: Path):
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile.name}*' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


async def main():
    work = Path(tempfile.mkdtemp(prefix="studio_e2e_"))
    shots = ROOT / "tests" / "out"
    shots.mkdir(exist_ok=True)
    site = work / "site"
    (site / "project").mkdir(parents=True)
    html = (ROOT / "tests" / "mock_site" / "flow.html").read_text(encoding="utf-8").replace("<body>", "<body>" + ACCOUNT)
    (site / "project" / "demo.html").write_text(html, encoding="utf-8")
    (site / "sample.mp4").write_bytes(tiny_mp4())
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 8766), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    md = work / "prompts.md"
    md.write_text(PROMPTS, encoding="utf-8")
    cfg = Config()
    cfg.prompts_file, cfg.output_dir, cfg.downloads_dir = str(md), str(work / "clips"), str(work / "Downloads")
    cfg.flow_url = "http://localhost:8766/project/demo.html"
    cfg.chrome_profile_dir, cfg.debug_port = str(work / "chrome_studio_e2e"), 9334
    cfg.remove_watermark, cfg.manual_assist, cfg.max_attempts = False, False, 1
    cfg.generation_timeout_s = cfg.upscale_timeout_s = 60
    cfg.pause_between_prompts_s = 0.3
    cfg.flow_parallel = 3                     # 6 clips -> two batches of 3, finishing in random order
    cfg_path = work / "config.json"
    cfg.save(cfg_path)

    code = ("import sys; import flow_automator.config as c; from pathlib import Path; "
            f"c.CONFIG_PATH = Path(r'{cfg_path}'); import flow_automator.flow_studio as fs; fs.main(sys.argv[1:])")
    proc = subprocess.Popen([sys.executable, "-c", code, "--no-window"], cwd=str(ROOT), stdout=subprocess.PIPE,
                            text=True, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    url = proc.stdout.readline().strip()
    ok = True
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel="chrome", headless=True)
            page = await b.new_page(viewport={"width": 1360, "height": 880})
            page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
            await page.goto(url)
            await page.wait_for_function("S && S.items.length === 7", timeout=15000)
            await page.screenshot(path=str(shots / "studio_1_loaded.png"))
            print("cards:", await page.evaluate("S.items.map(i => i.label + ':' + i.kind + ':' + i.status)"))

            await page.click("#b-connect")
            await page.wait_for_function("S.conn && S.conn.state === 'connected'", timeout=40000)
            conn = await page.evaluate("S.conn")
            print("account:", {k: conn.get(k) for k in ("name", "plan", "in_project", "chip", "chip_ok", "model", "credits")})
            ok &= conn["name"] == "Test User" and conn["plan"] == "PRO" and conn["in_project"] and conn["chip_ok"]
            ok &= conn.get("model") == "Veo 3.1 - Lite" and conn.get("credits") == 10
            print("project/balance:", {k: conn.get(k) for k in ("project", "balance", "resets", "ai_balance")})
            ok &= conn.get("project") == "Demo project" and conn.get("balance") == 1240 and conn.get("ai_balance") == 50
            ok &= conn.get("resets") == "28 Nov at 21:29"
            bal = await page.evaluate("[$('bal').hidden, $('bal-n').textContent, $('bal-clips').textContent, $('checks').innerText]")
            print("card:", bal)
            ok &= (not bal[0]) and bal[2] == "Enough for 124 clips" and '"Demo project"' in bal[3]
            await page.screenshot(path=str(shots / "studio_2_connected.png"))

            # Check again: the skeleton shows at once and goes away when Flow has been read
            await page.click("#b-check")
            await asyncio.sleep(0.15)
            sk = await page.evaluate("[!$('skel').hidden, $('checks').hidden, $('b-check').disabled]")
            await page.screenshot(path=str(shots / "studio_2b_checking.png"))
            await page.wait_for_function("!S.checking && $('skel').hidden && !$('bal').hidden", timeout=30000)
            print("check again: skeleton shown", sk[0], "| checks hidden", sk[1], "| button disabled", sk[2])
            ok &= sk == [True, True, True]
            await page.hover("#b-check")
            await asyncio.sleep(0.6)
            tipinfo = await page.evaluate("(() => { const t = document.querySelector('.tip'); return [t.classList.contains('show'), t.innerText]; })()")
            print("tooltip:", tipinfo)
            ok &= tipinfo[0] and "Check again" in tipinfo[1]
            await page.screenshot(path=str(shots / "studio_2c_tooltip.png"))
            await page.mouse.move(5, 5)

            await page.click("#b-start")
            await page.wait_for_function("S.running", timeout=15000)
            shot = False
            for _ in range(240):
                await asyncio.sleep(0.5)
                st = await page.evaluate("({run: S.running, gen: S.items.filter(i => i.status === 'generating').length, done: S.counts.done || 0})")
                if not shot and st["done"] >= 1 and st["run"]:
                    await page.screenshot(path=str(shots / "studio_3_running.png"))
                    shot = True
                if not st["run"]:
                    break
            await asyncio.sleep(1.5)
            await page.screenshot(path=str(shots / "studio_4_done.png"))
            final = await page.evaluate("S.items.map(i => [i.id, i.status, i.file])")
            print("final:", final)
            print("timing:", await page.evaluate("S.timing"))
            await page.click("#b-clear")
            await page.wait_for_selector("#modal:not([hidden])", timeout=5000)
            await asyncio.sleep(0.6)                     # let the dialog's pop-in animation finish
            await page.screenshot(path=str(shots / "studio_6_clear_dialog.png"))
            await page.click("#modal-yes")               # the app's own themed confirmation
            await page.wait_for_function("S.items.length === 0", timeout=10000)
            await asyncio.sleep(0.8)
            cleared = await page.evaluate("({items: S.items.length, file: S.file, empty: !$('empty').hidden})")
            print("after Clear:", cleared)
            ok &= cleared == {"items": 0, "file": "", "empty": True}
            await page.screenshot(path=str(shots / "studio_5_cleared.png"))
            await b.close()
    finally:
        proc.terminate()
        srv.shutdown()
        kill_chrome(Path(cfg.chrome_profile_dir))
    out = Path(cfg.output_dir)
    files = sorted(p.name for p in out.glob("*.mp4"))
    print("saved files:", files)
    ok &= files == EXPECTED
    ok &= all(video_size(out / f) == (1920, 1080) for f in files)
    # each clip must hold its own line's prompt (the mock appends it to the download)
    from flow_automator.prompts import parse_markdown
    prompts = {p.id: p.prompt for p in parse_markdown(PROMPTS)[0]}
    for f in files:
        tail = (out / f).read_bytes().split(b"PROMPT:")[-1].decode("utf-8", "replace")
        right = tail == prompts[f[:-4]]
        ok &= right
        print(f"   {f}: {'right clip' if right else 'WRONG CLIP: ' + tail[:50]}")
    print("STUDIO E2E PASSED" if ok else "STUDIO E2E FAILED", "-", work)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
