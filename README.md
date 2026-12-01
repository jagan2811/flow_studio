# Flow Video Automator

A Windows app that takes a Markdown prompts file through the whole clip workflow:

1. reads every `Line NN` prompt from the `.md` file (explainer-card lines with no prompt are skipped);
2. types each prompt into Google Flow, generates the clip, and downloads it upscaled to 1080p;
3. watches the downloads and works out which line each file belongs to;
4. removes Flow's "Veo" corner mark on this PC with ffmpeg (or, optionally, with geminiwatermarkremover.io/video; see below);
5. moves the clean file into the output folder as `line_001.mp4`, `line_002.mp4`, ...;
6. records the status of every line, so a re-run never repeats finished work and failed lines can be retried.

## First-time setup

1. Double-click **install.bat** (it installs Playwright; the app drives your installed Google Chrome).
2. Double-click **Flow Automator.bat**.
3. Click **Open Chrome**. A Chrome window opens with its own profile, kept in `chrome_profile\` here. Sign in to Google in it once.
4. In that window, open (or create) your Flow project and set it up in the settings chip next to the prompt box ("Video · 720p · 8s"): **Video, 16:9, your Veo 3.1 model, x1**. The app expects exactly one new clip per prompt. Copy the project's address into **Flow project URL**.
5. Pick the prompts file. The output folder defaults to `flow_videos\` next to the prompts file.
6. Click **Start**.

Keep the Chrome windows open while it runs. Minimizing them is fine.

## Using it

| Button | What it does |
|---|---|
| Start | Processes every line that isn't done, skipped or failed. |
| Stop after current | Finishes the step in progress, then stops. |
| Abort now | Stops immediately. The line in progress goes back to its last finished stage. |
| Retry failed | Puts failed lines back at the stage where they failed and starts. A line that failed at watermark removal does not regenerate. |
| Run selected | Runs only the lines selected in the table. |
| Regenerate selected | Makes the selected lines again in Flow (this uses credits). The old output goes to `_replaced\`. |
| Redo watermark for selected | Runs watermark removal again on the saved 1080p download. |
| Page snapshot | Saves a screenshot and the page's controls from the Flow and remover windows to `_diagnostics\`. Use it when a step can't find a button. |

Double-click a row to see its prompt, narration, file paths and last error.

**Manual help.** If the app can't find a control (for example after Flow changes its layout), a yellow bar asks you to do that one click yourself. For example: "download the newest clip as 1080p". The app keeps watching and carries on once the download arrives. **Skip this step** marks the step as failed instead. Untick "Ask me to click..." to have such steps fail straight away.

**Safety stop.** After 3 lines fail in a row, the run pauses so it doesn't spend credits on a problem such as being signed out or out of credits.

## Watermark removal and Veo clips

Two corner marks are detected and removed, alone or together:

- **"Veo" text** (Flow, small, opaque, bottom-right): filled in from the pixels around it (ffmpeg `delogo`).
- **Gemini ✦ sparkle** (72 px on 1080p, 144 px in from the right and bottom; white at about 29 % opacity): removed exactly by undoing the blend, `original = (seen - a*255) / (1 - a)`. The per-pixel opacity `a` was measured from real clips and is stored in `flow_automator/assets/sparkle_alpha.png`; only a 104×104 patch is changed. Its position is `sparkle_box` in config.json, scaled for other sizes.

Each video is checked first: the sparkle must match the star's exact shape and brightness in most sampled frames, so a bright object in that corner doesn't count. Videos with neither mark are skipped, or kept as they are in the Flow pipeline.

Flow's Veo clips (Nov 2026) carry the small "Veo" text mark in the bottom-right corner. The app has two ways to remove it, chosen with the dropdown next to **Remove watermark**:

- **Veo mark, on this PC (ffmpeg)**, the default. ffmpeg's `delogo` filter fills just the mark's box (`mark_box` in config.json: x, y, width, height at 1920×1080, scaled for other sizes) from the pixels around it. The clip is re-encoded at high quality (`delogo_crf`, default 16). The colour tags and audio are kept, and it takes about 8 seconds per clip. Needs FFmpeg (installed via winget here; set `ffmpeg_path` if it isn't found). If Flow ever moves the mark, update `mark_box`.
- **geminiwatermarkremover.io**. This site is made for Gemini's ✦ sparkle mark and does **not** remove "Veo". For Veo clips it says "No Gemini watermark detected". When forced, it leaves the "Veo" mark, paints a dark blotch and darkens the picture. With this method, the app keeps the original clip whenever the site finds no watermark (`"no_watermark_action": "copy_original"`). It never clicks the site's paid "Remove with AI" option.

## Veo Mark Remover (separate app for existing videos)

Double-click **Veo Mark Remover.bat** (or `dist\Veo Mark Remover.exe`) to remove the "Veo" mark from videos you already have, up to 100 at a time. It doesn't use Flow.

The window has three panels: **Videos** (one card per video, with stat pills above), **Output** (where to save and the options), and **Progress** (a gauge and the list of results). The interface is a local page shown in an Edge app window, served from this PC with a per-launch secret key, so no website can control it. File pickers are the normal Windows dialogs. Closing the window stops any batch that is running and quits.

1. **Add videos...** (choose several at once with Ctrl or Shift) or **Add folder...**. MP4, MOV, M4V, WebM and MKV all work. Each video is checked as it's added; the **Veo mark** column shows whether the mark was found.
2. Choose where to save. Either pick one folder (default: a `no_watermark` folder next to the first video; files keep their names) or tick **Save next to each video**, which adds `_clean` to the name. The output is always MP4.
3. Press **Start**. Each row shows its progress, and the bar at the bottom shows the whole batch.

Options:
- **Upscale to 4K** (off by default) scales 720p and 1080p videos (portrait ones too) up to 3840×2160 after removing the mark. It uses Lanczos scaling with full-precision colour and the same high-quality encode, so it adds no loss: shrinking the 4K file back to 1080p gives the original again (48.5 dB, visually identical). It can't add detail the source never had. It takes about 5× longer and makes files about 3–5× larger. Videos that are already 4K are left at their size. With it on, videos with no mark are upscaled only. The Flow automator has the same **Upscale to 4K** checkbox (config `upscale_4k`), applied in its local cleanup step.
- **Skip videos with no mark** (on by default) leaves videos with neither mark untouched.
- **Overwrite existing files** is off by default, so a re-run skips videos that are already done.
- **Quality**: High (recommended) is fine for most clips; the other two choices trade file size for quality.
- **Videos at once** sets how many videos are processed in parallel (1–4).

**Installer:** `dist\VeoMarkRemover-Setup.exe` installs the app for the current user (no admin rights) into `%LOCALAPPDATA%\Programs\Veo Mark Remover`. It adds a Start-menu shortcut and an optional desktop shortcut, offers to install FFmpeg with winget if it's missing, and registers under Settings → Apps → Installed apps for uninstalling. Running it again updates an existing install. `--silent` installs with defaults. Rebuild with `build_installer.bat`.

**As a standalone exe:** `dist\Veo Mark Remover.exe` (about 11 MB) runs without Python. Copy it anywhere. It uses the FFmpeg installed on the PC (`winget install Gyan.FFmpeg`); to make it fully portable, put `ffmpeg.exe` and `ffprobe.exe` in an `ffmpeg` folder next to it. Its settings and log are kept in `%LOCALAPPDATA%\Veo Mark Remover`. You can drop videos or a folder onto the exe's icon to open it with them listed. From a command line, `"Veo Mark Remover.exe" <videos or folders> --out <folder> --auto` processes them and closes. Rebuild it with `build_exe.bat` (needs `pip install pyinstaller`). Windows may show "Windows protected your PC" the first time, because the exe isn't code-signed: click **More info → Run anyway**.

**Stop** cancels the videos in progress and any still waiting. **Retry failed** runs the failed and stopped ones again. Double-click a row to play its result. The settings are remembered in `batch_settings.json`, and a log is kept in `logs\veo_mark_remover.log`.

## Output folder

```
flow_videos\
  line_001.mp4 ...                  final clips, watermark removed
  _raw\line_001_raw.mp4             the 1080p Flow download, kept so cleanup can be redone without regenerating
  _replaced\                        older versions of regenerated clips
  _diagnostics\                     page snapshots saved when a step failed
  flow_automation_state.json        the status of every line
```

If you delete a `line_XXX.mp4`, the next run makes it again. If a `line_XXX.mp4` is already there, that line counts as done.

## When Flow changes its layout

Every button the app looks for is listed in `config.json` under `flow_selectors` and `remover_selectors` (open it with **Advanced settings...**). Each entry is a list of Playwright selectors, tried in order. Take a **Page snapshot**, find the right control in `_diagnostics\flow_manual_*_controls.json`, add a selector for it, save, and restart the app. Timeouts are in the same file (`generation_timeout_s`, `upscale_timeout_s`, `cleanup_timeout_s`).

## Command line

```
python -m flow_automator parse "path\to\prompts.md"     # list what the parser finds
python -m flow_automator run --prompts "path\to\prompts.md" [--only line_001,line_005] [--retry-failed]
```

## Tests

```
python -m unittest discover -s tests -v    # parser, status store, MP4 reader, Downloads watcher
python tests\e2e_mock.py                   # full run in Chrome against local mock copies of both sites (no credits used)
```

Logs go to `logs\flow_automator.log`.
