"""Settings, stored as config.json next to the app.

Every page selector lives here so that a change in Google Flow's layout can be
fixed by editing config.json, without touching the code. Each selector entry
is a list tried in order; the first visible match wins.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

if getattr(sys, "frozen", False):
    # Packaged exe: its code lives in a temporary folder, so keep settings and logs per user.
    APP_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / Path(sys.executable).stem
    APP_DIR.mkdir(parents=True, exist_ok=True)
else:
    APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_FLOW_SELECTORS: dict = {
    # The text box you type the prompt into.
    # Checked against Flow as of Nov 2026 (flow.google.com project page).
    # The text box you type the prompt into (a ProseMirror editor).
    "prompt_input": [
        "[role='textbox'][aria-label*='want to create' i]",
        "div.ProseMirror[contenteditable='true']",
        "[contenteditable='true'][role='textbox']",
        "textarea[placeholder*='create' i]",
    ],
    # The button that starts generation.
    "submit_button": [
        "button[aria-label='Start generation']",
        "button[aria-label*='generat' i]",
        "button:has-text('arrow_forward')",
    ],
    # Shown in place of "Start generation" when Flow won't generate (e.g. not enough credits).
    # If one is visible, the run stops instead of trying the next line.
    "blocker_buttons": [
        "button[aria-label*='Insufficient credits' i]",
        "button.prompt-warning-button",
    ],
    # The settings chip next to the prompt box, e.g. "Video Â· 720p Â· 8s crop_16_9 x1".
    # Before each prompt the app checks it shows video settings with one output.
    "settings_trigger": ["button[aria-label='Settings trigger']"],
    "settings_ok_regex": r"\bvideo\b|\bveo\b",
    "settings_bad_regex": r"\bx[2-4]\b|crop_9_16|9:16",
    # One grid cell per generation (placeholder while generating, then the clip).
    "tile_query": "flow-grid-tile-container",
    # "Reuse prompt" on a clip puts its prompt back in the box: used to check which line a clip is.
    "reuse_prompt_button": ["button[aria-label='Reuse prompt']"],
    # In the settings popover (opened from the settings chip): the model and the credit cost.
    "model_button": ["button[aria-label='Select model family']"],
    "credits_regex": r"Generating will use\s+(\d+)\s+credits?",
    # The account panel (opened from the PRO badge): credits left and when they reset.
    "account_button": ["[aria-label='Account details']"],
    "credits_display": "[aria-label='Credits display']",
    "ai_credits_display": "[aria-label='AI credits display']",
    "account_panel_close": ["button[aria-label='Close account panel']"],
    # The project's name in the header.
    "project_title": ".header-title",
    # Finished clips in the project grid. New ones are found by comparing against
    # a snapshot taken just before the prompt is sent.
    "video_query": "flow-video-tile img, flow-video-tile video",
    "min_media_width": 160,
    # A direct download control on a clip (Flow currently has none; the menu is used).
    "download_button": [
        "button[aria-label='Download']",
        "[role='button'][aria-label='Download']",
    ],
    # The clip's "More options" menu (top right of each clip).
    "more_button": [
        "button[aria-label='More options']",
        "button:has-text('more_vert')",
    ],
    # A "Download" entry inside a menu (leads to the size choices).
    "download_menu_item": [
        "[role='menuitem']:has-text('Download')",
        "[role='option']:has-text('Download')",
        "li:has-text('Download')",
    ],
    # The 1080p choice in the Download submenu ("1080p Upscaled"). Never matches 4K.
    "upscale_option": [
        "[role='menuitem']:has-text('1080p')",
        "[role='option']:has-text('1080p')",
    ],
    # A "Download" button inside a toast that some versions show once upscaling ends.
    "toast_download": [
        "[role='alert'] button:has-text('Download')",
        "[role='status'] button:has-text('Download')",
        "[role='alert'] a:has-text('Download')",
        "[role='status'] a:has-text('Download')",
    ],
    # Text in a failed clip that means Google's checks flagged the account's activity. The run stops
    # straight away (no retries) and the lines go back to Ready.
    "flagged_regex": r"unusual activity|unusual traffic|automated (?:queries|requests|traffic)",
    # Flow's failed-clip tile.
    "error_tile": "flow-error-tile",
    # Text that means Flow refused or failed this generation (regex, case-insensitive).
    "failure_regex": r"failed to generate|generation failed|couldn.t generate|could not generate|unusual activity"
                     r"|violates?|against our policies|unsafe content|something went wrong",
    # Text that means generation is in progress (used to confirm the prompt was submitted).
    "progress_regex": r"\b\d{1,3}\s?%",
}

DEFAULT_REMOVER_SELECTORS: dict = {
    "file_input": "input[type='file'][accept*='video']",
    "process_button": [
        "button:has-text('Start local cleanup')",
        "button[aria-label='Start local cleanup']",
    ],
    # Shown when the site is unsure a watermark is present. Never the paid "Remove with AI".
    "process_anyway": [
        "[data-video-blocking-dialog] button:has-text('Process locally anyway')",
        "[role='dialog'] button:has-text('Process locally anyway')",
        "button:has-text('Process locally anyway')",
    ],
    "resume_button": ["button:has-text('Resume')"],
    # Present (greyed out) from the start; only clicked once enabled.
    "download_button": [
        "a:has-text('Download MP4')",
        "button:has-text('Download MP4')",
    ],
    "error_regex": r"Video cleanup failed|Export failed|could not decode this video|can.t be processed here"
                   r"|does not support local video processing|could not be read|Unable to load the local AI model"
                   r"|over the current 100 MB",
    "no_watermark_regex": r"No Gemini watermark detected",
}


@dataclass
class Config:
    prompts_file: str = ""
    output_dir: str = ""
    downloads_dir: str = str(Path.home() / "Downloads")
    # Paste your Flow project URL here (open the project in Flow, copy the address bar).
    flow_url: str = "https://labs.google/fx/tools/flow"
    remover_url: str = "https://geminiwatermarkremover.io/video"

    chrome_path: str = ""                     # blank = find Chrome (or Edge) automatically
    chrome_profile_dir: str = str(APP_DIR / "chrome_profile")
    debug_port: int = 9222

    remove_watermark: bool = True
    # "local": hide Flow's "Veo" corner mark with ffmpeg (default).
    # "website": geminiwatermarkremover.io (made for Gemini's sparkle mark; doesn't remove "Veo").
    watermark_method: str = "local"
    mark_box: list = field(default_factory=lambda: [1858, 1037, 44, 25])   # "Veo" text: x, y, w, h at 1920x1080
    sparkle_box: list = field(default_factory=lambda: [1688, 848, 104])    # Gemini sparkle patch: x, y, size at 1920x1080
    delogo_crf: int = 16                      # x264 quality for the re-encode (lower = better, bigger)
    upscale_4k: bool = False                  # scale 720p/1080p results up to 4K (Lanczos) after mark removal
    encoder: str = "auto"                     # "auto" | "nvidia" | "intel" | "cpu" (GPU encodes, CPU fallback)
    quality: str = "high"                     # "high" | "very_high" | "small"  (sets delogo_crf)
    flow_parallel: int = 1                    # clips generating in Flow at the same time (1-4)
    ffmpeg_path: str = ""                     # blank = find ffmpeg automatically
    parallel_cleanup: bool = True             # clean clip N while Flow generates clip N+1
    manual_assist: bool = True                # ask you to click when automation can't find a control
    keep_raw: bool = True                     # keep the un-cleaned 1080p download in <output>/_raw

    id_prefix: str = "line_"
    id_pad: int = 3

    max_attempts: int = 2                     # per stage, per run
    max_consecutive_failures: int = 3         # pause the run after this many failed lines in a row
    generation_timeout_s: int = 900
    upscale_timeout_s: int = 900
    cleanup_timeout_s: int = 1200
    assist_timeout_s: int = 1800
    pause_between_prompts_s: float = 3.0
    expected_height: int = 1080               # warn when a Flow download is smaller than this
    no_watermark_action: str = "copy_original"   # or "process_anyway" (damages Veo clips: see README)

    flow_selectors: dict = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_FLOW_SELECTORS)))
    remover_selectors: dict = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_REMOVER_SELECTORS)))

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = Path(path or CONFIG_PATH)                 # read at call time (tests can redirect it)
        cfg = cls()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            names = {f.name for f in fields(cls)}
            for k, v in raw.items():
                if k in names:
                    setattr(cfg, k, v)
            # keep any selector keys added in newer versions
            for attr, defaults in (("flow_selectors", DEFAULT_FLOW_SELECTORS),
                                   ("remover_selectors", DEFAULT_REMOVER_SELECTORS)):
                merged = json.loads(json.dumps(defaults))
                merged.update(getattr(cfg, attr) or {})
                setattr(cfg, attr, merged)
        return cfg

    def save(self, path: Path | None = None) -> None:
        path = Path(path or CONFIG_PATH)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)

    def resolved_output_dir(self) -> Path:
        if self.output_dir:
            return Path(self.output_dir)
        if self.prompts_file:
            return Path(self.prompts_file).resolve().parent / "flow_videos"
        return APP_DIR / "output"
