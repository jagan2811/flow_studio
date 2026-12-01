"""Remove the corner marks on Google AI videos locally with ffmpeg.

Two marks are handled, alone or together:

* "veo"      - the small "Veo" text Flow puts in the bottom-right corner. It is opaque white,
               so ffmpeg's delogo filter fills that small box from the pixels around it.
* "sparkle"  - Gemini's 4-point star (72 px on 1080p, 144 px in from the right and bottom).
               It is white blended at about 29 % opacity, so it is removed exactly by undoing
               the blend:  original = (seen - a*255) / (1 - a),  with the per-pixel opacity `a`
               measured once from real clips (assets/sparkle_alpha.png). Only that small patch
               is touched; a 1-px blur on its anti-aliased rim hides any leftover outline.

Everything outside the marks is unchanged apart from one high-quality re-encode; the
source's colour tags and audio are kept.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .util import AutomationError

log = logging.getLogger("flowauto")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ASSETS = Path(__file__).resolve().parent / "assets"
SPARKLE_ALPHA = ASSETS / "sparkle_alpha.png"
SPARKLE_EDGE = ASSETS / "sparkle_edge.png"
VEO_SHAPE = ASSETS / "veo_shape.png"         # the "Veo" letters, 66x48 px of a 1920x1080 frame
VEO_PATCH = (66, 48)
VEO_PATCH_OFFSET = (10, 11)                  # the patch starts this far left of / above cfg.mark_box
MARK_NAMES = {"veo": "Veo text", "sparkle": "Gemini sparkle"}


def find_tool(name: str, configured: str = "") -> str:
    """ffmpeg / ffprobe: config path, next to the exe, PATH, then the usual winget folder."""
    if configured:
        cand = Path(configured)
        if cand.is_dir():
            cand = cand / f"{name}.exe"
        elif name != "ffmpeg":                      # ffprobe next to a configured ffmpeg.exe
            cand = cand.with_name(f"{name}.exe")
        if cand.exists():
            return str(cand)
    if getattr(sys, "frozen", False):              # packaged exe: an ffmpeg folder beside it wins
        exe_dir = Path(sys.executable).parent
        for cand in (exe_dir / f"{name}.exe", exe_dir / "ffmpeg" / f"{name}.exe",
                     exe_dir / "ffmpeg" / "bin" / f"{name}.exe"):
            if cand.exists():
                return str(cand)
    found = shutil.which(name)
    if found:
        return found
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if winget.exists():
        for p in winget.glob(f"*FFmpeg*/**/bin/{name}.exe"):
            return str(p)
    raise AutomationError(f"{name} not found. Install FFmpeg or set ffmpeg_path in config.json.")


def probe(path: Path, ffprobe: str | None = None, cfg=None) -> dict:
    """Video stream info plus 'duration' (s) and 'audio_codec' (or None)."""
    if ffprobe is None:
        ffprobe = find_tool("ffprobe", getattr(cfg, "ffmpeg_path", ""))
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,color_space,color_primaries,color_transfer,color_range,"
         "avg_frame_rate,r_frame_rate,nb_frames:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, creationflags=NO_WINDOW)
    if out.returncode != 0:
        raise AutomationError(f"ffprobe failed: {out.stderr.strip()[:300] or 'not a readable video'}")
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise AutomationError("no video stream found")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    info = dict(video)
    info["audio_codec"] = audio.get("codec_name") if audio else None
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        info["duration"] = 0.0
    info["frames"] = _frame_count(video, info["duration"])
    return info


def _frame_count(video: dict, duration: float) -> int:
    try:
        n = int(video.get("nb_frames") or 0)
        if n > 0:
            return n
    except ValueError:
        pass
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            num, den = (video.get(key) or "0/0").split("/")
            fps = float(num) / float(den)
            if fps > 0:
                return max(1, round(duration * fps))
        except (ValueError, ZeroDivisionError):
            continue
    return 0


# ------------------------------------------------------------------------- geometry
def mark_box(width: int, height: int, box_1080p: list[int]) -> tuple[int, int, int, int]:
    """Scale the 1920x1080 "Veo" box to this video, kept 1 px inside the frame (delogo needs that)."""
    sx, sy = width / 1920, height / 1080
    x, y, w, h = (round(box_1080p[0] * sx), round(box_1080p[1] * sy),
                  round(box_1080p[2] * sx), round(box_1080p[3] * sy))
    x, y = max(1, x), max(1, y)
    w, h = min(w, width - x - 1), min(h, height - y - 1)
    return x, y, w, h


def _even(v: float) -> int:
    return int(round(v / 2)) * 2


def sparkle_patch(width: int, height: int, box_1080p: list[int]) -> tuple[int, int, int]:
    """(x, y, size) of the sparkle patch, scaled from 1920x1080 and kept on even pixels (4:2:0)."""
    s = min(width / 1920, height / 1080)
    size = max(8, _even(box_1080p[2] * s))
    x = _even(width - (1920 - box_1080p[0]) * s)
    y = _even(height - (1080 - box_1080p[1]) * s)
    return min(x, width - size), min(y, height - size), size


# ------------------------------------------------------------------------- detection
_alpha_cache: dict[int, list[float]] = {}


def _gray(ffmpeg: str, args: list[str]) -> bytes:
    return subprocess.run([ffmpeg, "-v", "error", *args, "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                          capture_output=True, creationflags=NO_WINDOW).stdout


def _alpha_values(ffmpeg: str, size: int) -> list[float]:
    if size not in _alpha_cache:
        raw = _gray(ffmpeg, ["-i", str(SPARKLE_ALPHA), "-vf", f"scale={size}:{size}"])
        _alpha_cache[size] = [b / 255 for b in raw]
    return _alpha_cache[size]


def _sample_times(info: dict, n: int) -> list[float]:
    dur = info.get("duration") or 1.0
    return [dur * (i + 1) / (n + 1) for i in range(n)]


_veo_cache: dict[str, list[float]] = {}


def _has_veo(ffmpeg, src, info, cfg, samples=5) -> bool:
    """Match the shape of the letters, not their brightness: 1080p downloads carry a solid white
    "Veo", 720p ones a half-transparent one. Frames are averaged first, so moving picture content
    blurs out while the fixed letters stay.

    Measured on 63 marked clips (correlation 0.44 or more, lift 19 or more) and 189 unmarked
    patches of the same clips (correlation 0.30 or less, lift under 8)."""
    shape = _veo_cache.get("shape")
    if shape is None:                        # videos are checked on several threads: build, then store whole
        shape = _veo_cache["shape"] = [b / 255 for b in _gray(ffmpeg, ["-i", str(VEO_SHAPE)])]
    pw, ph = VEO_PATCH
    if len(shape) != pw * ph:
        log.warning("Veo shape template could not be read: %s", VEO_SHAPE)
        _veo_cache.pop("shape", None)
        return False
    width, height = int(info["width"]), int(info["height"])
    x, y, w, h = mark_box(width, height, [cfg.mark_box[0] - VEO_PATCH_OFFSET[0],
                                          cfg.mark_box[1] - VEO_PATCH_OFFSET[1], pw, ph])
    total, frames = [0.0] * (pw * ph), 0
    for t in _sample_times(info, samples):
        px = _gray(ffmpeg, ["-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                            "-vf", f"crop={w}:{h}:{x}:{y},scale={pw}:{ph}:flags=bicubic"])
        if len(px) == pw * ph:
            total = [a + b for a, b in zip(total, px)]
            frames += 1
    if not frames:
        return False
    # only the letters and 3 px around them
    ons = [k for k, a in enumerate(shape) if a > 0]
    x0, x1 = min(k % pw for k in ons) - 3, max(k % pw for k in ons) + 3
    y0, y1 = min(k // pw for k in ons) - 3, max(k // pw for k in ons) + 3
    area = [yy * pw + xx for yy in range(y0, y1 + 1) for xx in range(x0, x1 + 1)]
    al = [shape[k] for k in area]
    im = [total[k] / frames for k in area]
    am, pm = sum(al) / len(al), sum(im) / len(im)
    den = (sum((a - am) ** 2 for a in al) * sum((p - pm) ** 2 for p in im)) ** 0.5
    if den < 1e-6:
        return False
    corr = sum((a - am) * (p - pm) for a, p in zip(al, im)) / den
    core = [p for a, p in zip(al, im) if a > 0.6]
    rim = [p for a, p in zip(al, im) if a == 0]
    lift = sum(core) / len(core) - sum(rim) / len(rim)
    return corr > 0.36 and lift > 12


def _has_sparkle(ffmpeg, src, info, cfg, samples=5) -> bool:
    """The star must show its exact shape: high correlation with the measured opacity map
    and a clear brightness lift over the pixels around it, in most sampled frames."""
    x, y, size = sparkle_patch(int(info["width"]), int(info["height"]), cfg.sparkle_box)
    alpha = _alpha_values(ffmpeg, size)
    n = len(alpha)
    if not n:
        return False
    core = [i for i, a in enumerate(alpha) if a > 0.2]
    rim = [i for i, a in enumerate(alpha) if a == 0]
    am = sum(alpha) / n
    ad = [a - am for a in alpha]
    an = sum(d * d for d in ad) ** 0.5
    hits = 0
    for t in _sample_times(info, samples):
        px = _gray(ffmpeg, ["-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1", "-vf", f"crop={size}:{size}:{x}:{y}"])
        if len(px) != n:
            continue
        pm = sum(px) / n
        pd = [p - pm for p in px]
        pn = sum(d * d for d in pd) ** 0.5 or 1.0
        corr = sum(a * p for a, p in zip(ad, pd)) / (an * pn)
        lift = sum(px[i] for i in core) / len(core) - sum(px[i] for i in rim) / len(rim)
        if corr > 0.35 and lift > 12:
            hits += 1
    return hits >= (samples + 1) // 2


def detect_marks(src: Path, cfg, info: dict | None = None) -> list[str]:
    """Which marks the video carries: any of "veo", "sparkle"."""
    ffmpeg = find_tool("ffmpeg", cfg.ffmpeg_path)
    if info is None:
        info = probe(src, find_tool("ffprobe", cfg.ffmpeg_path))
    found = []
    if _has_veo(ffmpeg, src, info, cfg):
        found.append("veo")              # Flow's text or Gemini's star, never both: don't look for a star too
    elif SPARKLE_ALPHA.exists() and _has_sparkle(ffmpeg, src, info, cfg):
        found.append("sparkle")
    return found


def detect_mark(src: Path, cfg, info: dict | None = None) -> bool:
    return bool(detect_marks(src, cfg, info))


def marks_label(marks) -> str:
    if marks is None:
        return ""
    return " + ".join(MARK_NAMES[m] for m in marks) if marks else "None"


# ------------------------------------------------------------------------- removal
class Cancelled(Exception):
    pass


# ------------------------------------------------------------------------- encoders (CPU / GPU)
ENCODER_NAMES = {"nvidia": "NVIDIA NVENC", "intel": "Intel Quick Sync", "cpu": "CPU (x264)"}
AUTO_ORDER = ("nvidia", "intel", "cpu")
# Quality levels matched by measurement against x264 (PSNR within ~0.2 dB): the CPU crf value
# picks the GPU setting. Intel Quick Sync was measured on Iris Xe; NVENC follows NVIDIA's guidance.
_GPU_QUALITY = {16: {"nvidia": 17, "intel": 13}, 12: {"nvidia": 14, "intel": 11}, 20: {"nvidia": 21, "intel": 17}}
_probe_cache: dict[str, bool] = {}


def encoder_args(name: str, crf: int) -> list[str]:
    q = _GPU_QUALITY.get(int(crf), {"nvidia": int(crf) + 1, "intel": max(1, int(crf) - 3)})
    if name == "nvidia":
        return ["-c:v", "h264_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(q["nvidia"]),
                "-b:v", "0", "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "32", "-bf", "3",
                "-profile:v", "high", "-pix_fmt", "yuv420p"]
    if name == "intel":
        return ["-c:v", "h264_qsv", "-global_quality", str(q["intel"]), "-preset", "veryslow",
                "-profile:v", "high", "-pix_fmt", "nv12"]
    return ["-c:v", "libx264", "-crf", str(crf), "-preset", "slow", "-pix_fmt", "yuv420p"]


def available_encoders(cfg=None) -> dict[str, bool]:
    """Which encoders really work on this PC (a one-second test encode each, cached)."""
    if not _probe_cache:
        try:
            ffmpeg = find_tool("ffmpeg", getattr(cfg, "ffmpeg_path", ""))
        except Exception:
            return {"nvidia": False, "intel": False, "cpu": False}
        for name in AUTO_ORDER:
            r = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                                "testsrc2=s=1280x720:d=0.5:r=24", *encoder_args(name, 16), "-f", "null", "-"],
                               capture_output=True, text=True, creationflags=NO_WINDOW, timeout=60)
            _probe_cache[name] = r.returncode == 0
            if r.returncode:
                log.info("encoder %s not available: %s", name, (r.stderr.strip().splitlines() or ["?"])[-1][:160])
    return dict(_probe_cache)


def pick_encoder(pref: str, cfg=None) -> str:
    avail = available_encoders(cfg)
    if pref in ("nvidia", "intel", "cpu") and avail.get(pref):
        return pref
    return next((e for e in AUTO_ORDER if avail.get(e)), "cpu")


UHD_SHORT_SIDE = 2160


def upscale_size(width: int, height: int) -> tuple[int, int] | None:
    """4K size keeping the aspect ratio (1920x1080 -> 3840x2160, 1080x1920 -> 2160x3840), or None if already 4K."""
    short = min(width, height)
    if short >= UHD_SHORT_SIDE:
        return None
    f = UHD_SHORT_SIDE / short
    return _even(width * f), _even(height * f)


# Lanczos with exact rounding and full-resolution chroma: ffmpeg's best plain scaler
SCALE_FLAGS = "lanczos+accurate_rnd+full_chroma_int+full_chroma_inp"


def _filter_graph(info: dict, cfg, marks: list[str], upscale: bool = False) -> tuple[list[str], str]:
    """Extra inputs and the -filter_complex string (output label [v]).

    Marks are removed at the source size (where the mark geometry is measured), then the
    result is optionally scaled up to 4K."""
    w, h = int(info["width"]), int(info["height"])
    inputs, graph = _mark_graph(w, h, cfg, marks)
    target = upscale_size(w, h) if upscale else None
    if target:
        graph = graph[:-len("[v]")] + "[m];" + f"[m]scale={target[0]}:{target[1]}:flags={SCALE_FLAGS},format=yuv420p[v]"
    return inputs, graph


def _mark_graph(w: int, h: int, cfg, marks: list[str]) -> tuple[list[str], str]:
    chain = "[0:v]"
    first = []
    if "veo" in marks:
        x, y, bw, bh = mark_box(w, h, cfg.mark_box)
        first.append(f"delogo=x={x}:y={y}:w={bw}:h={bh}:show=0")
    if "sparkle" not in marks:
        return [], chain + (",".join(first) or "null") + "[v]"
    x, y, size = sparkle_patch(w, h, cfg.sparkle_box)
    pre = (",".join(first) + ",") if first else ""
    graph = (
        f"{chain}{pre}split=2[base][c];"
        f"[c]crop={size}:{size}:{x}:{y},format=gbrp[reg];"
        f"[1:v]scale={size}:{size},format=gbrp[al];"
        f"[reg][al]blend=all_expr='clip((A-B)/(1-B/255),0,255)'[un];"
        f"[un]split=2[u1][u2];[u2]gblur=sigma=0.8[ub];"
        f"[2:v]scale={size}:{size},format=gbrp[em];"
        f"[u1][ub][em]maskedmerge,format=yuv420p[fix];"
        f"[base][fix]overlay={x}:{y}:format=yuv420[v]"
    )
    return ["-i", str(SPARKLE_ALPHA), "-i", str(SPARKLE_EDGE)], graph


def remove_mark(src: Path, dst: Path, cfg, info: dict | None = None, marks: list[str] | None = None,
                on_progress=None, cancel=None, upscale: bool | None = None,
                encoder: str | None = None, report: dict | None = None) -> Path:
    """Write `dst` (MP4) with the marks removed (and optionally scaled up to 4K). Blocking.

    marks: which marks to remove (None = detect them; [] = none, e.g. upscale only).
    upscale: scale videos below 4K up to 4K (None = cfg.upscale_4k).
    encoder: "auto" | "nvidia" | "intel" | "cpu" (None = cfg.encoder). Mark removal and scaling
             always run on the CPU; the GPU does the encoding. If a GPU encode fails, the video
             is encoded again on the CPU.
    report: if given, receives {"encoder": name actually used, "fallback": reason or ""}.
    on_progress(0..1) reports progress; cancel is a threading.Event.
    """
    if info is None:
        info = probe(src, find_tool("ffprobe", cfg.ffmpeg_path))
    if marks is None:
        marks = detect_marks(src, cfg, info)
    if upscale is None:
        upscale = bool(getattr(cfg, "upscale_4k", False))
    chosen = pick_encoder(encoder or getattr(cfg, "encoder", "auto"), cfg)
    try:
        out = _encode(src, dst, cfg, info, marks, upscale, chosen, on_progress, cancel)
        if report is not None:
            report.update(encoder=chosen, fallback="")
        return out
    except Cancelled:
        raise
    except AutomationError as e:
        if chosen == "cpu":
            raise
        log.warning("%s encode failed for %s (%s); encoding on the CPU instead", ENCODER_NAMES[chosen], src, e)
        if on_progress:
            on_progress(0.0)
        out = _encode(src, dst, cfg, info, marks, upscale, "cpu", on_progress, cancel, restart=True)
        if report is not None:
            report.update(encoder="cpu", fallback=f"{ENCODER_NAMES[chosen]} failed")
        return out


def _encode(src, dst, cfg, info, marks, upscale, encoder, on_progress, cancel, restart=False) -> Path:
    ffmpeg = find_tool("ffmpeg", cfg.ffmpeg_path)
    extra_inputs, graph = _filter_graph(info, cfg, marks, upscale)

    tags = []
    for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                      ("color_space", "-colorspace"), ("color_range", "-color_range")):
        val = info.get(key)
        if val and val != "unknown":
            tags += [flag, val]

    # MP4 holds AAC/MP3/AC-3 audio as-is; anything else (e.g. Opus from WebM) becomes AAC
    acodec = info.get("audio_codec")
    audio = ["-c:a", "copy"] if acodec in (None, "aac", "mp3", "ac3", "eac3", "alac") else ["-c:a", "aac", "-b:a", "192k"]

    dst = Path(dst)
    tmp = dst.with_name(dst.stem + ".part.mp4")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-y",
           "-i", str(src), *extra_inputs, "-filter_complex", graph,
           "-map", "[v]", "-map", "0:a?", "-map_metadata", "0",
           *encoder_args(encoder, cfg.delogo_crf),
           *tags, *audio, "-movflags", "+faststart", str(tmp)]
    log.debug("ffmpeg: %s", " ".join(cmd))
    # Progress = video frames encoded / total frames. (ffmpeg's out_time jumps backwards because
    # the copied audio runs ahead of the video encode, so it isn't used.)
    total = int(info.get("frames") or 0) or _frame_count(info, float(info.get("duration") or 0))
    best = 0.0
    if restart and on_progress:
        on_progress(0.0)
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          creationflags=NO_WINDOW) as proc:
        try:
            for line in proc.stdout:                # "-progress" writes key=value lines
                if cancel is not None and cancel.is_set():
                    proc.kill()
                    break
                if on_progress and total and line.startswith("frame="):
                    try:
                        f = min(0.999, int(line.split("=", 1)[1]) / total)
                    except ValueError:
                        continue
                    if f > best:                    # never move backwards
                        best = f
                        on_progress(f)
            err = proc.stderr.read()
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
    if cancel is not None and cancel.is_set():
        tmp.unlink(missing_ok=True)
        raise Cancelled()
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise AutomationError(f"ffmpeg failed: {(err or '').strip()[-400:]}")
    tmp.replace(dst)
    if on_progress:
        on_progress(1.0)
    return dst
