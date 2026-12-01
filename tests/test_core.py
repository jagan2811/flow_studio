"""Offline tests: prompt parsing, status store, MP4 size reader, Downloads watcher.

Run:  python -m unittest discover -s tests -v
"""
import asyncio
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flow_automator import state as st                      # noqa: E402
from flow_automator.downloads import DownloadRouter          # noqa: E402
from flow_automator.prompts import parse_markdown            # noqa: E402
from flow_automator.util import video_size                   # noqa: E402

SAMPLE = """# Title
## The Spark
### Line 01 (00:00 - 00:08)
*Narration:* First line.

```text
Prompt one, wide shot.
```

### Line 02 (00:08 - 00:16)
*Narration:* A card.

**Explainer card, not a Flow clip:** a chart.

## Next Part
### Line 3
**Prompt:** Prompt three inline.

### Line 04
Nothing here.
"""


def tiny_mp4(w=1920, h=1080) -> bytes:
    def box(t, payload):
        return struct.pack(">I4s", 8 + len(payload), t) + payload
    tkhd = box(b"tkhd", b"\x00" * 76 + struct.pack(">II", w << 16, h << 16))
    return box(b"ftyp", b"isom\x00\x00\x02\x00isom") + box(b"moov", box(b"mvhd", b"\x00" * 100) + box(b"trak", tkhd))


class ParseTests(unittest.TestCase):
    def test_sample(self):
        items, warnings = parse_markdown(SAMPLE)
        self.assertEqual([p.id for p in items], ["line_001", "line_002", "line_003", "line_004"])
        self.assertEqual([p.kind for p in items], ["video", "card", "video", "missing"])
        self.assertEqual(items[0].prompt, "Prompt one, wide shot.")
        self.assertEqual(items[0].narration, "First line.")
        self.assertEqual(items[0].section, "The Spark")
        self.assertEqual(items[2].prompt, "Prompt three inline.")
        self.assertEqual(items[2].section, "Next Part")
        self.assertTrue(any("Line 04" in w for w in warnings))

    def test_real_file_if_present(self):
        f = Path(r"D:\Youtube_v2\media\0005\main_video_google_flow_prompts_v4.md")
        if not f.exists():
            self.skipTest("v4 prompts file not on this machine")
        items, _ = parse_markdown(f.read_text(encoding="utf-8"))
        self.assertEqual(len(items), 70)
        self.assertEqual([p.number for p in items if p.kind == "card"], [34, 38, 41, 45])
        self.assertTrue(all(p.prompt.endswith("on-screen interfaces.") for p in items if p.kind == "video"))


class StateTests(unittest.TestCase):
    def test_sync_resume_and_retry(self):
        items, _ = parse_markdown(SAMPLE)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            s = st.StateStore(out / st.STATE_FILENAME)
            s.sync(items, out)
            self.assertEqual(s.get("line_002")["status"], st.SKIPPED)
            # interrupted mid-generation -> back to pending
            s.update("line_001", status=st.GENERATING)
            s = st.StateStore(out / st.STATE_FILENAME)
            s.sync(items, out)
            self.assertEqual(s.get("line_001")["status"], st.PENDING)
            # raw on disk + interrupted cleanup -> raw_ready
            raw = out / "_raw" / "line_001_raw.mp4"
            raw.parent.mkdir()
            raw.write_bytes(b"x")
            s.update("line_001", status=st.CLEANING, raw_path=str(raw))
            s.sync(items, out)
            self.assertEqual(s.get("line_001")["status"], st.RAW_READY)
            # failed at cleanup -> retry resumes at cleanup, not generation
            s.update("line_001", status=st.FAILED, failed_stage="watermark", error="boom", attempts=2)
            self.assertEqual(s.reset_failed(), ["line_001"])
            self.assertEqual(s.get("line_001")["status"], st.RAW_READY)
            # an existing output file counts as done
            (out / "line_003.mp4").write_bytes(b"x")
            s.sync(items, out)
            self.assertEqual(s.get("line_003")["status"], st.DONE)
            # ...unless the user asked to regenerate it
            s.reset(["line_003"], keep_raw=False)
            s.sync(items, out)
            self.assertEqual(s.get("line_003")["status"], st.PENDING)

    def test_old_not_ready_failures_go_back_to_ready(self):
        items, _ = parse_markdown(SAMPLE)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            s = st.StateStore(out / st.STATE_FILENAME)
            s.sync(items, out)
            s.update("line_001", status=st.FAILED, failed_stage="generate", error="manual step skipped", attempts=1)
            s.update("line_003", status=st.FAILED, failed_stage="generate", error="Flow reported a failure", attempts=2)
            s = st.StateStore(out / st.STATE_FILENAME)
            s.sync(items, out)
            self.assertEqual((s.get("line_001")["status"], s.get("line_001")["attempts"]), (st.PENDING, 0))
            self.assertEqual(s.get("line_003")["status"], st.FAILED)       # a real failure stays failed
            # a clip saved by hand as "Line 01.mp4" counts as made
            (out / "Line 01.mp4").write_bytes(b"x")
            s.sync(items, out)
            self.assertEqual(s.get("line_001")["status"], st.DONE)
            self.assertEqual(Path(s.get("line_001")["final_path"]).name, "Line 01.mp4")


class SettingsCheckTests(unittest.TestCase):
    def test_chip_text(self):
        from flow_automator.config import Config
        from flow_automator.flow import FlowBot
        bot = FlowBot(None, Config(), None, None)
        self.assertTrue(bot._settings_ok("Video · 720p · 8s crop_16_9 x1"))
        self.assertFalse(bot._settings_ok("Video · 720p · 8s crop_16_9 x2"))
        self.assertFalse(bot._settings_ok("Video · 720p · 8s crop_9_16 x1"))
        self.assertFalse(bot._settings_ok("\U0001F34C Nano Banana 2.1 crop_16_9 x2"))


class LocalMarkTests(unittest.TestCase):
    def test_box_scaling(self):
        from flow_automator.delogo import mark_box
        self.assertEqual(mark_box(1920, 1080, [1858, 1037, 44, 25]), (1858, 1037, 44, 25))
        self.assertEqual(mark_box(1280, 720, [1858, 1037, 44, 25]), (1239, 691, 29, 17))
        x, y, w, h = mark_box(1920, 1080, [1900, 1070, 44, 25])     # clipped 1 px inside the frame
        self.assertTrue(x + w <= 1919 and y + h <= 1079)

    def test_removes_a_white_mark(self):
        import subprocess
        from flow_automator.config import Config
        from flow_automator.delogo import find_tool, remove_mark
        try:
            ffmpeg = find_tool("ffmpeg")
        except Exception:
            self.skipTest("ffmpeg not installed")
        cfg = Config()
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "line_009_raw.mp4", Path(d) / "line_009_clean.mp4"
            # dark 2 s clip with a white block where Flow puts "Veo"
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=0x101830:s=1920x1080:d=2:r=24",
                            "-vf", "drawbox=x=1866:y=1043:w=30:h=13:color=white:t=fill",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)], check=True)
            remove_mark(src, dst, cfg)

            def corner_mean(path):
                raw = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-vf", "crop=30:13:1866:1043,format=gray",
                                      "-frames:v", "1", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
                return sum(raw) / len(raw)
            self.assertGreater(corner_mean(src), 200)       # white mark present
            self.assertLess(corner_mean(dst), 60)           # filled with the dark background
            self.assertEqual(video_size(dst), (1920, 1080))


class VeoShapeTests(unittest.TestCase):
    """720p downloads carry a half-transparent "Veo", 1080p ones a solid white one."""

    def test_faint_and_solid_marks_and_no_mark(self):
        import subprocess
        from concurrent.futures import ThreadPoolExecutor
        from flow_automator import delogo
        from flow_automator.config import Config
        try:
            ffmpeg = delogo.find_tool("ffmpeg")
        except Exception:
            self.skipTest("ffmpeg not installed")
        cfg = Config()
        with tempfile.TemporaryDirectory() as d:
            def clip(name, w, h, opacity, colour, extra=""):
                dst = Path(d) / name
                pw, ph = round(66 * w / 1920), round(48 * w / 1920)
                x, y = round(1848 * w / 1920), round(1026 * w / 1920)
                graph = (f"[1:v]scale={pw}:{ph},lut=y=val*{opacity}[a];color=white:s={pw}x{ph}:r=24:d=1[c];"
                         f"[c][a]alphamerge[m];[0:v][m]overlay={x}:{y}:shortest=1{extra}[v]")
                subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={colour}:s={w}x{h}:d=1:r=24",
                                "-loop", "1", "-t", "1", "-i", str(delogo.VEO_SHAPE), "-filter_complex", graph,
                                "-map", "[v]", "-pix_fmt", "yuv420p", str(dst)], check=True)
                return dst
            cases = [(clip("a.mp4", 1280, 720, 0.5, "0x0a1018"), ["veo"]),
                     (clip("b.mp4", 1280, 720, 0.5, "0xa0a0a0"), ["veo"]),
                     (clip("c.mp4", 1920, 1080, 1.0, "0x0a1018"), ["veo"]),
                     (clip("d.mp4", 3840, 2160, 0.5, "0x0a1018"), ["veo"]),
                     (clip("e.mp4", 1280, 720, 0.0, "0x0a1018"), []),
                     (clip("f.mp4", 1280, 720, 0.0, "white"), [])]        # a bright corner is not a mark
            delogo._veo_cache.clear()
            with ThreadPoolExecutor(6) as ex:                             # the app checks videos in parallel
                got = list(ex.map(lambda c: delogo.detect_marks(c[0], cfg), cases))
            self.assertEqual(got, [want for _, want in cases])


class SparkleTests(unittest.TestCase):
    def test_patch_geometry(self):
        from flow_automator.delogo import sparkle_patch
        self.assertEqual(sparkle_patch(1920, 1080, [1688, 848, 104]), (1688, 848, 104))
        x, y, size = sparkle_patch(1280, 720, [1688, 848, 104])
        self.assertEqual((x % 2, y % 2, size % 2), (0, 0, 0))            # even, for 4:2:0 video
        self.assertTrue(x + size <= 1280 and y + size <= 720)

    def test_detects_and_removes_a_synthetic_sparkle(self):
        """Blend the measured sparkle onto a plain clip at 29 %, then check detection and removal."""
        import subprocess
        from flow_automator.config import Config
        from flow_automator.delogo import SPARKLE_ALPHA, detect_marks, find_tool, remove_mark
        try:
            ffmpeg = find_tool("ffmpeg")
        except Exception:
            self.skipTest("ffmpeg not installed")
        cfg = Config()
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "gemini.mp4", Path(d) / "gemini_clean.mp4"
            # white layer whose opacity is the measured alpha, overlaid at the sparkle position
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:d=2:r=24",
                            "-f", "lavfi", "-i", "color=c=white:s=104x104", "-i", str(SPARKLE_ALPHA),
                            "-filter_complex", "[2]format=gray[a];[1][a]alphamerge[w];[0][w]overlay=1688:848:shortest=1,format=yuv420p",
                            "-t", "2", "-c:v", "libx264", "-crf", "12", str(src)], check=True)
            self.assertEqual(detect_marks(src, cfg), ["sparkle"])
            remove_mark(src, dst, cfg)

            def star_lift(path):
                raw = subprocess.run([ffmpeg, "-v", "error", "-ss", "1", "-i", str(path), "-vf",
                                      "crop=104:104:1688:848,format=gray", "-frames:v", "1", "-f", "rawvideo", "-"],
                                     capture_output=True, check=True).stdout
                alpha = subprocess.run([ffmpeg, "-v", "error", "-i", str(SPARKLE_ALPHA), "-f", "rawvideo",
                                        "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout
                core = [p for p, a in zip(raw, alpha) if a > 60]
                return sum(core) / len(core)
            ref = Path(d) / "plain.mp4"
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:d=2:r=24",
                            "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", str(ref)], check=True)
            self.assertGreater(star_lift(src) - star_lift(ref), 12)          # mark visible before (bright test bg)
            self.assertLess(abs(star_lift(dst) - star_lift(ref)), 4)         # gone after
            self.assertEqual(detect_marks(dst, cfg), [])


class Mp4Tests(unittest.TestCase):
    def test_size(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(tiny_mp4(1920, 1080))
            self.assertEqual(video_size(p), (1920, 1080))
            p.write_bytes(b"not a video")
            self.assertIsNone(video_size(p))


class WatcherTests(unittest.TestCase):
    def test_new_file_in_downloads_is_picked_up(self):
        async def go(d):
            r = DownloadRouter(d)
            (Path(d) / "old.mp4").write_bytes(b"old")          # present before start: ignored
            r.start_watcher()
            await asyncio.sleep(0.3)
            (Path(d) / "partial.mp4.crdownload").write_bytes(b"x")
            (Path(d) / "new.mp4").write_bytes(b"new video")
            got = await r.wait(page="any", timeout=10)
            r.stop()
            return got
        with tempfile.TemporaryDirectory() as d:
            got = asyncio.run(go(d))
            self.assertEqual(got.name, "new.mp4")


if __name__ == "__main__":
    unittest.main()
