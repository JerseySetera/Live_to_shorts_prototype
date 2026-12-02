"""ASS subtitle + overlay writer for live-selling clips, with style presets.

SRT cannot style individual words or pin a price badge to a corner. ASS can,
and FFmpeg's libass renders it without any extra Python dependency. One file
carries everything burned onto the clip:

  * word-synced captions - the word being spoken is highlighted and pops
  * the hook line at the top for the first seconds
  * a price / offer "sticker"
  * a call-to-action bar at the end
  * an optional watermark

Every preset is laid out on a 1080x1920 canvas (libass scales it to the
render size, so preview renders look identical, just smaller) and respects
the TikTok / Reels / Shorts safe zones: nothing important sits under the
bottom caption/description area or behind the like/comment buttons on the
right.

Timestamps are clip-relative (and already moved onto the shortened timeline
when pauses were removed), so the same builder works for every render.
"""

from __future__ import annotations

import re
from pathlib import Path

from app import config
from app.services import file_service

# Canvas every preset is designed on; libass scales to the real output size.
CANVAS_W, CANVAS_H = 1080, 1920


def ass_color(hex_rgb: str, alpha: int = 0) -> str:
    """'#RRGGBB' (+ alpha 0=opaque..255=clear) -> ASS &HAABBGGRR."""
    value = hex_rgb.lstrip("#")
    r, g, b = value[0:2], value[2:4], value[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _inline_color(hex_rgb: str) -> str:
    """Inline \\c override colour (&HBBGGRR&)."""
    value = hex_rgb.lstrip("#")
    return f"&H{value[4:6]}{value[2:4]}{value[0:2]}&".upper()


# Kept for callers/tests that use the old constants.
WHITE = ass_color("#FFFFFF")
YELLOW = ass_color("#FFE500")
BLACK = ass_color("#101010")
NEAR_BLACK = ass_color("#000000")
CYAN = ass_color("#00FFFF")
DARK_HALO = ass_color("#000000", 0x80)

# ------------------------------------------------------------------ presets --
# Each element: font, size (on the 1080x1920 canvas), colours, and either an
# outline ("outline") or an opaque box behind the text ("box"). For boxes the
# padding around the text is the box size.
#
# Caption "mode":
#   active - the word being spoken changes colour and pops (CapCut style)
#   fill   - words fill with colour as they are spoken (classic karaoke)
#   plain  - static line, no per-word timing
PRESETS: dict[str, dict] = {
    "bold_pop": {
        "label": "Bold Pop",
        "description": "Big white caps, the spoken word pops in yellow. Red hook and CTA, yellow price sticker.",
        "caption": {"font": "Arial Black", "size": 84, "color": "#FFFFFF", "highlight": "#FFE500",
                    "outline": 7, "outline_color": "#000000", "shadow": 3, "upper": True,
                    "mode": "active", "pop": 114, "max_words": 3},
        "hook": {"font": "Arial Black", "size": 60, "color": "#FFFFFF", "box": 18,
                 "box_color": "#E5262D", "upper": True},
        "badge": {"font": "Arial Black", "size": 88, "color": "#111111", "box": 18,
                  "box_color": "#FFE500", "tilt": -5, "offer_size": 40},
        "cta": {"font": "Arial Black", "size": 50, "color": "#FFFFFF", "box": 20,
                "box_color": "#E5262D", "upper": True, "pulse": True},
    },
    "clean_box": {
        "label": "Clean Box",
        "description": "Readable white text on soft dark boxes; the spoken word turns mint. Black-and-white hook and CTA.",
        "caption": {"font": "Segoe UI Semibold", "size": 62, "color": "#FFFFFF", "highlight": "#7CF5C5",
                    "box": 14, "box_color": "#000000", "box_alpha": 0x50, "upper": False,
                    "mode": "active", "pop": 100, "max_words": 4},
        "hook": {"font": "Segoe UI Black", "size": 58, "color": "#111111", "box": 18,
                 "box_color": "#FFFFFF"},
        "badge": {"font": "Segoe UI Black", "size": 76, "color": "#FFFFFF", "box": 16,
                  "box_color": "#111111", "tilt": 0, "offer_size": 38},
        "cta": {"font": "Segoe UI Black", "size": 46, "color": "#111111", "box": 20,
                "box_color": "#FFFFFF", "pulse": False},
    },
    "neon_sale": {
        "label": "Neon Sale",
        "description": "Night-market neon: glowing magenta outlines, the spoken word flashes cyan, lime price tag.",
        "caption": {"font": "Impact", "size": 92, "color": "#FFFFFF", "highlight": "#38F2FF",
                    "outline": 5, "outline_color": "#FF2BD6", "blur": 3, "shadow": 0, "upper": True,
                    "mode": "active", "pop": 116, "max_words": 3},
        "hook": {"font": "Impact", "size": 84, "color": "#38F2FF", "outline": 5,
                 "outline_color": "#FF2BD6", "blur": 3, "upper": True},
        "badge": {"font": "Impact", "size": 100, "color": "#0B0B0B", "box": 16,
                  "box_color": "#B6FF3B", "tilt": 4, "offer_size": 46},
        "cta": {"font": "Impact", "size": 64, "color": "#FFFFFF", "box": 18,
                "box_color": "#FF2BD6", "upper": True, "pulse": True},
    },
    "minimal": {
        "label": "Minimal",
        "description": "Small, elegant sentence-case captions with a soft shadow. Lets the product do the talking.",
        "caption": {"font": "Segoe UI Bold", "size": 58, "color": "#FFFFFF", "highlight": "#FFD36B",
                    "outline": 2, "outline_color": "#000000", "shadow": 3, "blur": 1, "upper": False,
                    "mode": "active", "pop": 100, "max_words": 5},
        "hook": {"font": "Segoe UI Bold", "size": 56, "color": "#FFFFFF", "outline": 2,
                 "outline_color": "#000000", "shadow": 3, "blur": 1},
        "badge": {"font": "Segoe UI Black", "size": 64, "color": "#FFFFFF", "box": 14,
                  "box_color": "#000000", "box_alpha": 0x40, "tilt": 0, "offer_size": 34},
        "cta": {"font": "Segoe UI Bold", "size": 44, "color": "#FFFFFF", "box": 16,
                "box_color": "#000000", "box_alpha": 0x40, "pulse": False},
    },
    "orange_deal": {
        "label": "Orange Deal",
        "description": "Marketplace-sale orange: chunky captions with orange highlights, orange price and CTA banners.",
        "caption": {"font": "Segoe UI Black", "size": 82, "color": "#FFFFFF", "highlight": "#FF7A1A",
                    "outline": 7, "outline_color": "#1A1A1A", "shadow": 2, "upper": True,
                    "mode": "active", "pop": 112, "max_words": 3},
        "hook": {"font": "Segoe UI Black", "size": 60, "color": "#FFFFFF", "box": 18,
                 "box_color": "#FF5A1F", "upper": True},
        "badge": {"font": "Segoe UI Black", "size": 86, "color": "#FFFFFF", "box": 18,
                  "box_color": "#FF5A1F", "tilt": -4, "offer_size": 40},
        "cta": {"font": "Segoe UI Black", "size": 50, "color": "#FF5A1F", "box": 20,
                "box_color": "#FFFFFF", "upper": True, "pulse": True},
    },
    "karaoke_fill": {
        "label": "Classic Karaoke",
        "description": "The original look: words fill yellow as they are spoken, yellow hook on a dark box.",
        "caption": {"font": "Arial", "size": 64, "color": "#FFE500", "highlight": "#FFFFFF",
                    "outline": 4, "outline_color": "#101010", "shadow": 1, "upper": False,
                    "mode": "fill", "max_words": 4},
        "hook": {"font": "Arial", "size": 70, "color": "#FFE500", "box": 12, "box_color": "#101010"},
        "badge": {"font": "Arial", "size": 64, "color": "#FFFFFF", "box": 12,
                  "box_color": "#000000", "tilt": 0, "offer_size": 36},
        "cta": {"font": "Arial", "size": 48, "color": "#FFFFFF", "box": 14,
                "box_color": "#000000", "pulse": False},
    },
}
DEFAULT_PRESET = "bold_pop"
# Older settings / API values.
LEGACY_STYLES = {"karaoke": "bold_pop", "clean": "clean_box", "": DEFAULT_PRESET}
STYLE_NAMES = tuple(PRESETS) + tuple(k for k in LEGACY_STYLES if k)

# Safe-zone layout on the 1080x1920 canvas.
HOOK_TOP = 250          # below the app's top bar
# The price sticker takes over the same header band when the hook fades:
# below the app bar, above the seller's face in a selfie-style live.
BADGE_Y = 230
CAPTION_MARGIN_V = 640  # caption block sits around 2/3 of the height
CTA_MARGIN_V = 440      # just above the description/caption overlay
SIDE_L, SIDE_R = 70, 170  # extra room on the right for the app's buttons


def _ink_for(hex_rgb: str) -> str:
    """Dark or white text, whichever reads better on this box colour."""
    value = hex_rgb.lstrip("#")
    r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#111111" if luminance > 150 else "#FFFFFF"


def with_accent(preset: dict, accent: str) -> dict:
    """The brand colour on the hook and CTA boxes (only where the style has a
    box: outline-only styles keep their look)."""
    if not accent:
        return preset
    out = {key: dict(value) if isinstance(value, dict) else value for key, value in preset.items()}
    for element in ("hook", "cta"):
        spec = out[element]
        if spec.get("box"):
            spec["box_color"] = accent
            spec["color"] = _ink_for(accent)
            spec.pop("box_alpha", None)
    return out


TEASER_SECONDS = 3.0


def resolve_preset(name: str | None) -> str:
    name = str(name or "").strip().lower()
    if name in PRESETS:
        return name
    return LEGACY_STYLES.get(name, DEFAULT_PRESET)


def preset_choices() -> list[dict]:
    return [{"key": key, "label": p["label"], "description": p["description"]} for key, p in PRESETS.items()]


def ass_timestamp(seconds: float) -> str:
    """Seconds -> H:MM:SS.cc (ASS uses centiseconds)."""
    total_cs = int(round(max(0.0, float(seconds)) * 100))
    h, rem = divmod(total_cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


# Emoji and pictographs render as empty boxes in burned-in text (libass has no
# colour-emoji support), so they are removed from on-screen overlays only.
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF\U00002B00-\U00002BFF️‍⃣]+"
)


def escape_text(value: str) -> str:
    text = _EMOJI_RE.sub(" ", str(value or ""))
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

    A few words per line is what stays readable on a phone without covering
    the seller's hands or the product.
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
            ends_sentence = current[-1]["word"][-1:] in ".!?"
            if (len(current) >= max_words or chars + len(token) > max_chars
                    or gap > max_gap or ends_sentence):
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


# ------------------------------------------------------------------ styles --


def _style_line(name: str, spec: dict, *, scale: float, alignment: int,
                margin_l: int, margin_r: int, margin_v: int) -> str:
    size = int(round(spec["size"] * scale))
    primary = ass_color(spec["color"])
    secondary = ass_color(spec.get("highlight", spec["color"]))
    if spec.get("box"):
        # BorderStyle 3: opaque box in OutlineColour; Outline = padding.
        border_style = 3
        outline_color = ass_color(spec["box_color"], spec.get("box_alpha", 0))
        outline = spec["box"]
        back = ass_color("#000000", 0xFF)
        shadow = 0
    else:
        border_style = 1
        outline_color = ass_color(spec.get("outline_color", "#000000"))
        outline = spec.get("outline", 4)
        back = ass_color("#000000", 0x60)
        shadow = spec.get("shadow", 0)
    return (
        f"Style: {name},{spec['font']},{size},{primary},{secondary},{outline_color},{back},"
        f"-1,0,0,0,100,100,0,0,{border_style},{outline},{shadow},{alignment},"
        f"{margin_l},{margin_r},{margin_v},1"
    )


def _prep(text: str, spec: dict) -> str:
    text = escape_text(text)
    return text.upper() if spec.get("upper") else text


def _caption_events(chunk: dict, spec: dict, event) -> None:
    """One chunk of words -> Dialogue events in the preset's caption mode."""
    words = [_prep(w["word"], spec) for w in chunk["words"]]
    if not any(words):
        return
    blur = f"\\blur{spec['blur']}" if spec.get("blur") else ""
    head = "{" + blur + "}" if blur else ""
    mode = spec.get("mode", "active")
    if mode == "plain":
        event(chunk["start"] + 0.01, chunk["end"] + 0.02, "Caption", head + " ".join(words))
        return
    if mode == "fill":
        parts = []
        for word, text in zip(chunk["words"], words):
            duration = max(1, int(round((word["end"] - word["start"]) * 100)))
            parts.append("{\\k%d}%s" % (duration, text))
        event(chunk["start"] + 0.01, chunk["end"] + 0.02, "Caption", head + " ".join(parts))
        return

    # active: re-show the line once per word with that word highlighted
    highlight = _inline_color(spec.get("highlight", "#FFE500"))
    pop = int(spec.get("pop", 100))
    for index, word in enumerate(chunk["words"]):
        start = chunk["start"] if index == 0 else word["start"]
        nxt = chunk["words"][index + 1]["start"] if index + 1 < len(chunk["words"]) else chunk["end"] + 0.02
        pieces = []
        for j, text in enumerate(words):
            if j == index:
                grow = ""
                if pop > 100:
                    grow = f"\\fscx{pop - 8}\\fscy{pop - 8}\\t(0,90,\\fscx{pop}\\fscy{pop})"
                pieces.append("{\\c" + highlight + grow + "}" + text + "{\\r" + blur + "}")
            else:
                pieces.append(text)
        event(start + 0.01, max(start + 0.06, nxt), "Caption", head + " ".join(pieces))


def build_clip_ass(
    segments: list[dict],
    duration: float,
    *,
    hook: str = "",
    price_badge: str = "",
    offer_text: str = "",
    cta: str = "",
    watermark: str = "",
    style: str = DEFAULT_PRESET,
    width: int = 1080,
    height: int = 1920,
    hook_font_size: int | None = None,
    preview: bool = False,
    teaser: str = "",
    accent: str = "",
) -> str:
    """Return the ASS document for one rendered clip.

    ``preview=True`` shows every overlay at once with no animation (for the
    style picker in Settings).

    ``width``/``height`` are accepted for compatibility; the document is
    always laid out on the 1080x1920 canvas and libass scales it.
    """
    preset = with_accent(PRESETS[resolve_preset(style)], accent)
    duration = max(0.1, float(duration or 0.1))
    settings = config.load_settings()
    # The Settings font sizes act as a scale on top of the preset.
    caption_scale = max(0.6, min(1.6, float(settings.get("subtitle_font_size", 64) or 64) / 64.0))
    hook_scale = max(0.6, min(1.6, float(hook_font_size or settings.get("hook_font_size", 70) or 70) / 70.0))

    cap, hk, badge_spec, cta_spec = preset["caption"], preset["hook"], preset["badge"], preset["cta"]
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {CANVAS_W}",
        f"PlayResY: {CANVAS_H}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        _style_line("Caption", cap, scale=caption_scale, alignment=2,
                    margin_l=SIDE_L, margin_r=SIDE_R, margin_v=CAPTION_MARGIN_V),
        _style_line("Hook", hk, scale=hook_scale, alignment=8,
                    margin_l=SIDE_L + 20, margin_r=SIDE_R, margin_v=HOOK_TOP),
        _style_line("Badge", badge_spec, scale=1.0, alignment=7,
                    margin_l=SIDE_L, margin_r=SIDE_R, margin_v=BADGE_Y),
        _style_line("CTA", cta_spec, scale=1.0, alignment=2,
                    margin_l=SIDE_L + 20, margin_r=SIDE_R, margin_v=CTA_MARGIN_V),
        _style_line("Teaser", {**hk, "size": int(hk["size"] * 0.9)}, scale=hook_scale, alignment=8,
                    margin_l=SIDE_L + 20, margin_r=SIDE_R, margin_v=HOOK_TOP),
        f"Style: Mark,Segoe UI Semibold,30,{ass_color('#FFFFFF', 0x40)},{WHITE},"
        f"{ass_color('#000000', 0x80)},{DARK_HALO},0,0,0,0,100,100,1,0,1,2,0,9,40,40,60,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events: list[str] = []

    def event(start: float, end: float, name: str, text: str, layer: int = 0) -> None:
        start = max(0.0, float(start))
        if start >= duration - 0.02 or not text.strip():
            return  # starts after the (possibly shortened) clip ends
        end = min(max(start + 0.05, float(end)), duration)
        if end <= start:
            return
        events.append(
            f"Dialogue: {layer},{ass_timestamp(start)},{ass_timestamp(end)},{name},,0,0,0,,{text}"
        )

    # ---------------------------------------------------------- captions --
    # Rough characters-per-line for this font size, so lines stay single.
    usable = CANVAS_W - SIDE_L - SIDE_R
    # measured on the real render: Arial Black caps ~0.52 em per character
    max_chars = max(10, int(usable / (cap["size"] * caption_scale * (0.56 if cap.get("upper") else 0.50))))
    for segment in segments:
        words = words_for_segment(segment)
        if not words:
            continue
        for chunk in chunk_words(words, max_words=int(cap.get("max_words", 4)), max_chars=max_chars):
            _caption_events(chunk, cap, event)

    # -------------------------------------------------------------- hook --
    hook_text = _prep(hook, hk)
    hook_end = 0.0
    if hook_text:
        visible = min(3.6, max(2.0, duration * 0.22))
        hook_end = visible
        intro = "{\\fad(120,200)\\fscx88\\fscy88\\t(0,160,\\fscx100\\fscy100)" + (
            f"\\blur{hk['blur']}" if hk.get("blur") else "") + "}"
        if preview:
            intro = "{" + (f"\\blur{hk['blur']}" if hk.get("blur") else "") + "}"
            visible = hook_end = 0.0
            event(0.0, duration, "Hook", intro + hook_text, layer=2)
        else:
            event(0.05, visible, "Hook", intro + hook_text, layer=2)

    # ---------------------------------------------- price / offer sticker --
    price = escape_text(price_badge)
    offer = escape_text(offer_text)
    if price or offer:
        tilt = badge_spec.get("tilt", 0)
        start = max(0.4, hook_end - 0.15)
        visible_end = min(duration, max(start + 4.0, duration * 0.55))
        badge_y = BADGE_Y
        if preview:
            start, visible_end, badge_y = 0.0, duration, BADGE_Y + 270
        tags = f"\\an7\\pos({SIDE_L + 10},{badge_y})"
        if not preview:
            tags += "\\fad(150,200)"
        if tilt:
            tags += f"\\org({SIDE_L + 10},{badge_y})\\frz{-tilt}"
        if not preview:
            tags += "\\fscx70\\fscy70\\t(0,140,\\fscx108\\fscy108)\\t(140,240,\\fscx100\\fscy100)"
        lines = []
        if price:
            lines.append(price)
        if offer:
            offer_size = int(badge_spec.get("offer_size", 40))
            lines.append("{\\fs%d}%s" % (offer_size, offer.upper()))
        event(start, visible_end, "Badge", "{" + tags + "}" + "\\N".join(lines), layer=3)

    # --------------------------------------------------------------- CTA --
    cta_text = _prep(cta, cta_spec)
    if cta_text:
        cta_start = 0.0 if preview else max(0.0, duration - 4.5)
        anim = "\\fad(200,0)\\fscx80\\fscy80\\t(0,180,\\fscx104\\fscy104)\\t(180,280,\\fscx100\\fscy100)"
        if preview:
            anim = ""
        elif cta_spec.get("pulse") and duration - cta_start > 2.0:
            # one gentle "tap me" pulse halfway through
            anim += "\\t(1500,1750,\\fscx106\\fscy106)\\t(1750,2000,\\fscx100\\fscy100)"
        event(cta_start, duration, "CTA", "{" + anim + "}" + cta_text, layer=2)

    # ------------------------------------------- next-live teaser (end) --
    # Clips are discovery: the last seconds send viewers to the next live.
    teaser_text = _prep(teaser, hk)
    if teaser_text and not preview and duration >= 8.0:
        start = max(duration * 0.6, duration - TEASER_SECONDS)
        anim = "{\\fad(200,0)\\fscx85\\fscy85\\t(0,180,\\fscx100\\fscy100)" + (
            f"\\blur{hk['blur']}" if hk.get("blur") else "") + "}"
        event(start, duration, "Teaser", anim + teaser_text, layer=2)

    # --------------------------------------------------------- watermark --
    mark = escape_text(watermark)
    if mark:
        event(0.0, duration, "Mark", mark, layer=1)

    return "\n".join(header + events) + "\n"


PREVIEW_WORDS = [("Ang", 0.0, 0.3), ("ganda", 0.3, 0.9), ("nito,", 0.9, 1.3),
                 ("600", 1.3, 1.7), ("lang!", 1.7, 2.2)]
PREVIEW_AT = 0.6  # "ganda" is the active word at this instant


def render_style_preview(
    preset: str,
    out_png: Path,
    background: Path | None = None,
    *,
    accent: str = "",
    handle: str = "",
    logo: Path | None = None,
) -> Path:
    """One 360x640 PNG of a preset over a real frame (or a neutral gradient).

    Uses the exact libass path the renderer uses, so what the operator picks
    is what the clips will look like.
    """
    import subprocess

    preset = resolve_preset(preset)
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    work = out_png.parent
    ass_name = f"preview_{preset}.ass"
    segments = [{"start": 0.0, "end": 2.2, "text": "Ang ganda nito, 600 lang!",
                 "words": [{"word": w, "start": a, "end": b} for w, a, b in PREVIEW_WORDS]}]
    document = build_clip_ass(
        segments, 3.0, hook="Next style: buy 6 for 600!", price_badge="₱600",
        offer_text="Buy 6 pairs", cta="Comment MINE + your size", style=preset, preview=True,
        accent=accent, watermark=handle,
    )
    (work / ass_name).write_text(document, encoding="utf-8")
    logo_name = None
    if logo is not None and Path(logo).exists():
        logo_name = f"preview_logo{Path(logo).suffix.lower()}"
        (work / logo_name).write_bytes(Path(logo).read_bytes())
    ffmpeg = config.find_binary("ffmpeg") or "ffmpeg"
    scale = (f"scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=increase,"
             f"crop={CANVAS_W}:{CANVAS_H},setsar=1")
    if background is not None and Path(background).exists():
        inputs = ["-loop", "1", "-t", "1", "-i", str(background)]
    else:
        inputs = ["-f", "lavfi", "-i", f"gradients=s={CANVAS_W}x{CANVAS_H}:c0=0x3a4a5c:c1=0x8a6f5a:d=1"]
    if logo_name:
        from app.services.video_service import _logo_overlay

        logo_src, logo_over = _logo_overlay(logo_name, CANVAS_W)
        vf = (f"[in]{scale},setpts=PTS+{PREVIEW_AT}/TB[base];{logo_src};"
              f"[base][lg]{logo_over},ass={ass_name},scale=360:640[out]")
    else:
        vf = f"{scale},setpts=PTS+{PREVIEW_AT}/TB,ass={ass_name},scale=360:640"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs,
           "-vf", vf, "-frames:v", "1", out_png.name]
    try:
        result = subprocess.run(cmd, cwd=str(work), capture_output=True, timeout=60)
    finally:
        (work / ass_name).unlink(missing_ok=True)
        if logo_name:
            (work / logo_name).unlink(missing_ok=True)
    if result.returncode != 0 or not out_png.exists():
        raise RuntimeError((result.stderr or b"").decode(errors="replace")[-300:] or "preview failed")
    return out_png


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
    style: str = DEFAULT_PRESET,
    width: int = 1080,
    height: int = 1920,
    teaser: str = "",
    accent: str = "",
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
        teaser=teaser,
        accent=accent,
    )
    file_service.write_text(path, document)
    return path
