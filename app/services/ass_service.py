"""ASS subtitle + overlay writer for live-selling clips.

SRT cannot style individual words or pin a price badge to a corner. ASS can,
and FFmpeg's libass handles it without any extra Python dependency. One file
carries everything burned onto the clip:

  * word-synced captions (karaoke fill when word timing exists)
  * the hook line at the top
  * a price / offer badge
  * a call-to-action bar
  * an optional watermark

Timestamps are clip-relative (the caller shifts the transcript first), so the
same builder works for every render.
"""

from __future__ import annotations

import re
from pathlib import Path

from app import config
from app.services import file_service

# ASS colours are &HAABBGGRR (alpha first, then blue/green/red).
WHITE = "&H00FFFFFF"
YELLOW = "&H0000E5FF"
BLACK = "&H00101010"
NEAR_BLACK = "&H00000000"
CYAN = "&H00FFFF00"
DARK_HALO = "&H80000000"

STYLE_NAMES = ("karaoke", "clean")


def ass_timestamp(seconds: float) -> str:
    """Seconds -> H:MM:SS.cc (ASS uses centiseconds)."""
    total_cs = int(round(max(0.0, float(seconds)) * 100))
    h, rem = divmod(total_cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def escape_text(value: str) -> str:
    text = str(value or "")
    text = text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def chunk_words(
    words: list[dict],
    *,
    max_words: int = 4,
    max_chars: int = 30,
    max_gap: float = 1.0,
) -> list[dict]:
    """Group word timings into short caption lines.

    Four words / ~30 characters is the size that stays readable on a phone
    without covering the seller's hands or the product.
    """
    chunks: list[dict] = []
    current: list[dict] = []
    chars = 0

    def flush() -> None:
        nonlocal current, chars
        if current:
            chunks.append(
                {
                    "start": float(current[0]["start"]),
                    "end": float(current[-1]["end"]),
                    "words": list(current),
                }
            )
        current = []
        chars = 0

    for word in words:
        token = str(word.get("word", "")).strip()
        if not token:
            continue
        start = float(word.get("start", 0.0))
        end = float(word.get("end", start + 0.2))
        if current:
            gap = start - float(current[-1]["end"])
            if len(current) >= max_words or chars + len(token) > max_chars or gap > max_gap:
                flush()
        current.append({"start": start, "end": max(start + 0.05, end), "word": token})
        chars += len(token) + 1
    flush()
    return chunks


def words_for_segment(segment: dict) -> list[dict]:
    """Real word timings when present, otherwise an even split of the text."""
    words = segment.get("words") or []
    clean = []
    for word in words:
        token = str(word.get("word", "")).strip()
        if not token:
            continue
        start = float(word.get("start", 0.0))
        end = float(word.get("end", start + 0.2))
        clean.append({"start": start, "end": max(start + 0.05, end), "word": token})
    if clean:
        return clean

    text = str(segment.get("text", "")).strip()
    tokens = [t for t in re.split(r"\s+", text) if t]
    if not tokens:
        return []
    start = float(segment.get("start", 0.0))
    end = max(start + 0.2, float(segment.get("end", start + 0.2)))
    weights = [max(1, len(t)) for t in tokens]
    total = float(sum(weights))
    cursor = start
    out = []
    for token, weight in zip(tokens, weights):
        share = (end - start) * weight / total
        out.append({"start": cursor, "end": min(end, cursor + share), "word": token})
        cursor += share
    return out


def _karaoke_line(chunk: dict, style: str) -> str:
    if style != "karaoke":
        return escape_text(" ".join(w["word"] for w in chunk["words"]))

    parts = []
    for word in chunk["words"]:
        duration = max(1, int(round((word["end"] - word["start"]) * 100)))
        parts.append("{\\k%d}%s" % (duration, escape_text(word["word"])))
    return " ".join(parts)


def _caption_style(style: str) -> str:
    settings = config.load_settings()
    size = int(settings.get("subtitle_font_size", 64) or 64)
    primary, secondary = (YELLOW, WHITE) if style == "karaoke" else (WHITE, WHITE)
    return (
        f"Style: Caption,Arial,{size},{primary},{secondary},{BLACK},{DARK_HALO},"
        "-1,0,0,0,100,100,0,0,1,4,1,2,80,80,150,1"
    )


def build_clip_ass(
    segments: list[dict],
    duration: float,
    *,
    hook: str = "",
    price_badge: str = "",
    offer_text: str = "",
    cta: str = "",
    watermark: str = "",
    style: str = "karaoke",
    width: int = 1080,
    height: int = 1920,
    hook_font_size: int | None = None,
) -> str:
    """Return the ASS document for one rendered clip."""
    style = style if style in STYLE_NAMES else "karaoke"
    duration = max(0.1, float(duration or 0.1))
    settings = config.load_settings()
    hook_size = int(hook_font_size or settings.get("hook_font_size", 70) or 70)
    badge_size = max(38, int(hook_size * 0.72))
    cta_size = max(36, int(hook_size * 0.68))

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        _caption_style(style),
        f"Style: Hook,Arial,{hook_size},{YELLOW},{YELLOW},{BLACK},{DARK_HALO},"
        "-1,0,0,0,100,100,0,0,3,3,0,8,70,70,105,1",
        f"Style: Badge,Arial,{badge_size},{WHITE},{CYAN},{NEAR_BLACK},{DARK_HALO},"
        "-1,0,0,0,100,100,1,0,3,3,0,7,70,70,300,1",
        f"Style: CTA,Arial,{cta_size},{WHITE},{WHITE},{NEAR_BLACK},{DARK_HALO},"
        "-1,0,0,0,100,100,0,0,3,3,0,2,90,90,330,1",
        f"Style: Mark,Arial,{max(28, badge_size // 2)},{WHITE},{WHITE},{BLACK},{DARK_HALO},"
        "0,0,0,0,100,100,1,0,1,2,0,3,40,40,40,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events: list[str] = []

    def event(start: float, end: float, name: str, text: str, effect: str = "") -> None:
        start = max(0.0, min(float(start), duration))
        end = max(start + 0.05, min(float(end), duration))
        if end <= start or not text.strip():
            return
        events.append(
            f"Dialogue: 0,{ass_timestamp(start)},{ass_timestamp(end)},{name},,0,0,0,{effect or ''},{text}"
        )

    # ---------------------------------------------------------- captions --
    for segment in segments:
        words = words_for_segment(segment)
        if not words:
            continue
        for chunk in chunk_words(words):
            line = _karaoke_line(chunk, style)
            event(chunk["start"] + 0.01, chunk["end"] + 0.02, "Caption", line)

    # -------------------------------------------------------------- hook --
    hook = escape_text(hook)
    if hook:
        visible = min(4.2, max(2.0, duration * 0.22))
        event(0.05, visible, "Hook", hook)

    # ------------------------------------------------------ price / offer --
    badge = escape_text(" ".join(part for part in (price_badge, offer_text) if part))
    if badge:
        visible_end = min(duration, max(5.0, duration * 0.45))
        event(0.25, visible_end, "Badge", badge)

    # --------------------------------------------------------------- CTA --
    cta = escape_text(cta)
    if cta:
        event(max(0.0, duration - 4.5), duration, "CTA", cta)

    # --------------------------------------------------------- watermark --
    mark = escape_text(watermark)
    if mark:
        event(0.0, duration, "Mark", mark)

    return "\n".join(header + events) + "\n"


def write_clip_ass(
    clip_dir: Path,
    segments: list[dict],
    duration: float,
    *,
    hook: str = "",
    price_badge: str = "",
    offer_text: str = "",
    cta: str = "",
    watermark: str = "",
    style: str = "karaoke",
    width: int = 1080,
    height: int = 1920,
) -> Path:
    """Write ``clip.ass`` next to the render (FFmpeg runs with this cwd)."""
    path = Path(clip_dir) / "clip.ass"
    document = build_clip_ass(
        segments,
        duration,
        hook=hook,
        price_badge=price_badge,
        offer_text=offer_text,
        cta=cta,
        watermark=watermark,
        style=style,
        width=width,
        height=height,
    )
    file_service.write_text(path, document)
    return path
