"""Read Google Flow prompts out of a Markdown file.

Expected layout (headings can be any level, numbers any width):

    ## Section name
    ### Line 01 (00:00 - 00:08)
    *Narration:* ...
    ```text
    <the Flow prompt>
    ```

A "Line" block without a fenced prompt (for example an explainer card drawn
by another tool) is kept but marked as not a Flow clip.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)
LINE_TITLE_RE = re.compile(r"^line[ \t]*0*(\d+)\b", re.I)
FENCE_RE = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$", re.S | re.M)
PROMPT_LINE_RE = re.compile(r"^[ \t]*[*_]*prompt[*_]*[ \t]*:[*_]*[ \t]*(.+)$", re.I | re.M)
NARRATION_RE = re.compile(r"^[ \t]*[*_]*narration[*_]*[ \t]*:?[ \t]*[*_]*[ \t]*:?[ \t]*(.+)$", re.I | re.M)
CARD_HINT_RE = re.compile(r"explainer card|not a flow clip", re.I)


@dataclass(frozen=True)
class PromptItem:
    number: int          # 1 for "Line 01"
    id: str              # "line_001" - also the output file stem
    label: str           # "Line 01"
    section: str         # nearest non-Line heading above it
    narration: str
    prompt: str          # empty unless kind == "video"
    kind: str            # "video" | "card" | "missing"
    note: str = ""

    @property
    def prompt_hash(self) -> str:
        return hashlib.sha1(self.prompt.encode("utf-8")).hexdigest()[:12]


def make_id(number: int, prefix: str = "line_", pad: int = 3) -> str:
    return f"{prefix}{number:0{pad}d}"


def parse_markdown(text: str, prefix: str = "line_", pad: int = 3) -> tuple[list[PromptItem], list[str]]:
    """Return (items in file order, warnings)."""
    headings = list(HEADING_RE.finditer(text))
    items: list[PromptItem] = []
    warnings: list[str] = []
    seen: set[int] = set()
    section = ""

    for i, h in enumerate(headings):
        title = h.group(2).strip()
        m = LINE_TITLE_RE.match(title)
        if not m:
            section = title
            continue
        number = int(m.group(1))
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        body = text[h.end():end]
        label = title.split("(")[0].strip()

        if number in seen:
            warnings.append(f"{label}: duplicate line number, only the first one is used")
            continue
        seen.add(number)

        nm = NARRATION_RE.search(body)
        narration = nm.group(1).strip().strip("*_ ") if nm else ""

        prompt = ""
        fm = FENCE_RE.search(body)
        if fm:
            prompt = " ".join(fm.group(2).split())
        else:
            pm = PROMPT_LINE_RE.search(body)
            if pm:
                prompt = " ".join(pm.group(1).strip().strip("*_`").split())

        if prompt:
            kind, note = "video", ""
        elif CARD_HINT_RE.search(body):
            kind, note = "card", "Explainer card, not a Flow clip"
        else:
            kind, note = "missing", "No prompt found under this heading"
            warnings.append(f"{label}: no prompt found")

        items.append(PromptItem(number, make_id(number, prefix, pad), label, section,
                                narration, prompt, kind, note))

    if not items:
        warnings.append("No 'Line NN' headings found in the file")
    return items, warnings


def load_prompts(path: str | Path, prefix: str = "line_", pad: int = 3) -> tuple[list[PromptItem], list[str]]:
    text = Path(path).read_text(encoding="utf-8-sig")
    return parse_markdown(text, prefix, pad)
