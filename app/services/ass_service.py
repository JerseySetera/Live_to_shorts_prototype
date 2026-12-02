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

import functools
import hashlib
import json
import os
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
                "box_color": "#E5262D", "upper": True, "pulse": True, "shape": "pill", "icon": "auto"},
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
                "box_color": "#FFFFFF", "pulse": False, "shape": "rounded", "icon": "auto"},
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
        "cta": {"font": "Impact", "size": 60, "color": "#FFFFFF", "box": 18,
                "box_color": "#FF2BD6", "upper": True, "pulse": True, "shape": "sticker", "icon": "auto",
                "border": 4, "border_color": "#38F2FF", "tilt": -4},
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
                "box_color": "#000000", "box_alpha": 0x50, "pulse": False, "shape": "pill", "icon": "none"},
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
                "box_color": "#FFFFFF", "upper": True, "pulse": True, "shape": "sticker", "icon": "cart",
                "border": 5, "border_color": "#FF5A1F", "tilt": -3},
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
                "box_color": "#000000", "pulse": False, "shape": "rounded", "icon": "none"},
    },
    "luxe_gold": {
        "label": "Luxe Gold",
        "description": "Boutique look: serif captions with gold highlights, black-and-gold price card and button.",
        "caption": {"font": "Cambria", "size": 64, "color": "#FFFFFF", "highlight": "#E8C766",
                    "outline": 3, "outline_color": "#000000", "shadow": 3, "blur": 1, "upper": False,
                    "mode": "active", "pop": 104, "max_words": 4},
        "hook": {"font": "Cambria", "size": 58, "color": "#111111", "box": 18, "box_color": "#E8C766"},
        "badge": {"font": "Cambria", "size": 80, "color": "#E8C766", "box": 18,
                  "box_color": "#111111", "tilt": 0, "offer_size": 36},
        "cta": {"font": "Cambria", "size": 46, "color": "#E8C766", "box": 18, "box_color": "#111111",
                "pulse": True, "shape": "pill", "icon": "auto", "border": 3, "border_color": "#E8C766"},
    },
    "pastel_pop": {
        "label": "Pastel Pop",
        "description": "Soft and friendly: lilac outlines, butter-yellow word pop, pink hook, mint price tag.",
        "caption": {"font": "Trebuchet MS", "size": 74, "color": "#FFFFFF", "highlight": "#FFE38A",
                    "outline": 6, "outline_color": "#7A4FD1", "shadow": 2, "upper": False,
                    "mode": "active", "pop": 110, "max_words": 3},
        "hook": {"font": "Trebuchet MS", "size": 60, "color": "#FFFFFF", "box": 18, "box_color": "#FF6FA5"},
        "badge": {"font": "Trebuchet MS", "size": 82, "color": "#2B2B2B", "box": 18,
                  "box_color": "#B8F2E6", "tilt": -3, "offer_size": 38},
        "cta": {"font": "Trebuchet MS", "size": 48, "color": "#FFFFFF", "box": 18, "box_color": "#7A4FD1",
                "pulse": True, "shape": "pill", "icon": "chat", "border": 4, "border_color": "#FFFFFF"},
    },
    "flash_sale": {
        "label": "Flash Sale",
        "description": "Mega-sale energy: red-edged caps, yellow word pop, red hook, yellow price tag and a red buy button.",
        "caption": {"font": "Arial Black", "size": 82, "color": "#FFFFFF", "highlight": "#FFE500",
                    "outline": 7, "outline_color": "#B00010", "shadow": 3, "upper": True,
                    "mode": "active", "pop": 116, "max_words": 3},
        "hook": {"font": "Arial Black", "size": 60, "color": "#FFE500", "box": 18,
                 "box_color": "#E5262D", "upper": True},
        "badge": {"font": "Arial Black", "size": 90, "color": "#C8102E", "box": 18,
                  "box_color": "#FFE500", "tilt": -6, "offer_size": 42},
        "cta": {"font": "Arial Black", "size": 50, "color": "#FFFFFF", "box": 20, "box_color": "#E5262D",
                "upper": True, "pulse": True, "shape": "pill", "icon": "cart", "border": 5,
                "border_color": "#FFE500"},
    },
    "street_bold": {
        "label": "Street Bold",
        "description": "Streetwear drop: tall Impact caps two words at a time, lime pop, full-width lime shop bar.",
        "caption": {"font": "Impact", "size": 100, "color": "#FFFFFF", "highlight": "#C6FF00",
                    "outline": 6, "outline_color": "#000000", "shadow": 4, "upper": True,
                    "mode": "active", "pop": 118, "max_words": 2},
        "hook": {"font": "Impact", "size": 78, "color": "#000000", "box": 16,
                 "box_color": "#C6FF00", "upper": True},
        "badge": {"font": "Impact", "size": 104, "color": "#C6FF00", "box": 16,
                  "box_color": "#000000", "tilt": 3, "offer_size": 44},
        "cta": {"font": "Impact", "size": 60, "color": "#000000", "box": 18, "box_color": "#C6FF00",
                "upper": True, "pulse": True, "shape": "bar", "icon": "arrow"},
    },
    "fresh_mint": {
        "label": "Fresh Mint",
        "description": "Clean and calm: dark text on white caption cards, the spoken word turns green, green button.",
        "caption": {"font": "Segoe UI Bold", "size": 60, "color": "#12352A", "highlight": "#0E9F63",
                    "box": 14, "box_color": "#FFFFFF", "box_alpha": 0x10, "upper": False,
                    "mode": "active", "pop": 100, "max_words": 4},
        "hook": {"font": "Segoe UI Black", "size": 58, "color": "#FFFFFF", "box": 18, "box_color": "#0E9F63"},
        "badge": {"font": "Segoe UI Black", "size": 78, "color": "#0E9F63", "box": 16,
                  "box_color": "#FFFFFF", "tilt": 0, "offer_size": 36},
        "cta": {"font": "Segoe UI Black", "size": 46, "color": "#FFFFFF", "box": 18, "box_color": "#0E9F63",
                "pulse": True, "shape": "pill", "icon": "cart"},
    },
    "price_tag": {
        "label": "Price Tag",
        "description": "Bargain-bin yellow and ink: condensed caps, yellow tilted price tag and a sticker-style button.",
        "caption": {"font": "Bahnschrift", "size": 84, "color": "#FFFFFF", "highlight": "#FFD23F",
                    "outline": 6, "outline_color": "#17151C", "shadow": 2, "upper": True,
                    "mode": "active", "pop": 112, "max_words": 3},
        "hook": {"font": "Bahnschrift", "size": 64, "color": "#FFD23F", "box": 18,
                 "box_color": "#17151C", "upper": True},
        "badge": {"font": "Bahnschrift", "size": 92, "color": "#17151C", "box": 18,
                  "box_color": "#FFD23F", "tilt": -4, "offer_size": 40},
        "cta": {"font": "Bahnschrift", "size": 54, "color": "#17151C", "box": 18, "box_color": "#FFD23F",
                "upper": True, "pulse": True, "shape": "sticker", "icon": "cart", "border": 5,
                "border_color": "#FFFFFF", "tilt": -4},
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
        if spec.get("box") and spec.get("shape") != "text":
            spec["box_color"] = accent
            spec["color"] = _ink_for(accent)
            spec.pop("box_alpha", None)
    return out


TEASER_SECONDS = 3.0


# ----------------------------------------------------------- custom styles --
# Sellers can copy any style, change it and save it as their own. Saved styles
# live in DATA_DIR/custom_styles.json and are used exactly like built-ins.

FONT_CHOICES = (
    "Arial Black", "Impact", "Segoe UI Black", "Segoe UI Bold", "Segoe UI Semibold", "Arial",
    "Bahnschrift", "Trebuchet MS", "Verdana", "Tahoma", "Georgia", "Cambria", "Calibri",
    "Franklin Gothic Medium", "Comic Sans MS",
)
CAPTION_MODES = (("active", "Spoken word pops"), ("fill", "Words fill in (karaoke)"), ("plain", "Plain line"))
CTA_SHAPES = (("pill", "Pill button"), ("rounded", "Rounded button"), ("sticker", "Tilted sticker"),
              ("bar", "Full-width bar"), ("text", "Text only"))
CTA_ICONS = (("auto", "Automatic"), ("cart", "Shopping bag"), ("chat", "Comment bubble"),
             ("arrow", "Arrow"), ("none", "No icon"))

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_INT_LIMITS = {
    "size": (24, 140), "outline": (0, 12), "shadow": (0, 8), "blur": (0, 8), "box": (0, 30),
    "box_alpha": (0, 230), "pop": (100, 130), "max_words": (1, 7), "tilt": (-12, 12),
    "offer_size": (20, 80), "border": (0, 10),
}
_COLOR_KEYS = ("color", "highlight", "outline_color", "box_color", "border_color")
_BOOL_KEYS = ("upper", "pulse")
_CHOICES = {
    "font": FONT_CHOICES,
    "mode": tuple(k for k, _ in CAPTION_MODES),
    "shape": tuple(k for k, _ in CTA_SHAPES),
    "icon": tuple(k for k, _ in CTA_ICONS),
}
CUSTOM_PREFIX = "my_"
_custom_cache: dict = {"stamp": None, "data": {}}


def _custom_file() -> Path:
    return config.DATA_DIR / "custom_styles.json"


def custom_presets() -> dict[str, dict]:
    """Saved custom styles (re-read only when the file changes)."""
    path = _custom_file()
    try:
        stat = path.stat()
    except OSError:
        _custom_cache.update(stamp=None, data={})
        return {}
    stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    if _custom_cache["stamp"] != stamp:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        data = {}
        for key, spec in (raw.items() if isinstance(raw, dict) else []):
            if isinstance(key, str) and key.startswith(CUSTOM_PREFIX) and isinstance(spec, dict):
                base = PRESETS.get(spec.get("base"), PRESETS[DEFAULT_PRESET])
                data[key] = {**sanitize_preset(spec, base), "base": spec.get("base", DEFAULT_PRESET),
                             "custom": True}
        _custom_cache.update(stamp=stamp, data=data)
    return _custom_cache["data"]


def all_presets() -> dict[str, dict]:
    return {**PRESETS, **custom_presets()}


def is_preset(name: str | None) -> bool:
    return str(name or "") in all_presets()


def resolve_preset(name: str | None) -> str:
    name = str(name or "").strip().lower()
    if name in PRESETS or name in custom_presets():
        return name
    return LEGACY_STYLES.get(name, DEFAULT_PRESET)


def get_preset(name: str | None) -> dict:
    return all_presets()[resolve_preset(name)]


def preset_choices() -> list[dict]:
    return [{"key": key, "label": p["label"], "description": p.get("description", ""),
             "custom": bool(p.get("custom"))} for key, p in all_presets().items()]


def preset_fingerprint(name_or_spec: str | dict) -> str:
    """Short hash of a style's design, for preview caching."""
    spec = name_or_spec if isinstance(name_or_spec, dict) else get_preset(name_or_spec)
    return hashlib.sha1(json.dumps(spec, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def sanitize_preset(raw: dict, base: dict | None = None) -> dict:
    """A complete, safe preset from user input: unknown keys dropped, numbers
    clamped, colours must be #RRGGBB and fonts come from FONT_CHOICES."""
    base = base or PRESETS[DEFAULT_PRESET]
    label = re.sub(r"\s+", " ", str(raw.get("label") or "")).strip()[:40] or "My style"
    out: dict = {"label": label,
                 "description": re.sub(r"\s+", " ", str(raw.get("description") or "")).strip()[:160]}
    for element in ("caption", "hook", "badge", "cta"):
        spec = dict(base[element])
        src = raw.get(element) if isinstance(raw.get(element), dict) else {}
        for key, value in src.items():
            if key in _INT_LIMITS:
                try:
                    number = int(round(float(value)))
                except (TypeError, ValueError):
                    continue
                low, high = _INT_LIMITS[key]
                spec[key] = max(low, min(high, number))
            elif key in _COLOR_KEYS:
                if isinstance(value, str) and _HEX_RE.match(value.strip()):
                    spec[key] = value.strip().upper()
            elif key in _BOOL_KEYS:
                spec[key] = value in (True, 1, "1", "on", "true", "yes")
            elif key in _CHOICES:
                if value in _CHOICES[key]:
                    spec[key] = value
        out[element] = spec
    return out


def _write_custom(data: dict) -> None:
    path = _custom_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _stored_custom() -> dict:
    try:
        raw = json.loads(_custom_file().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def save_custom_preset(raw: dict, base_key: str, key: str | None = None) -> str:
    """Create (or update, when ``key`` is one of the custom styles) a style."""
    base_key = base_key if base_key in PRESETS else DEFAULT_PRESET
    spec = sanitize_preset(raw, PRESETS[base_key])
    data = _stored_custom()
    if not (key and key in data and key.startswith(CUSTOM_PREFIX)):
        slug = re.sub(r"[^a-z0-9]+", "_", spec["label"].lower()).strip("_")[:24] or "style"
        key, n = f"{CUSTOM_PREFIX}{slug}", 2
        while key in data or key in PRESETS:
            key, n = f"{CUSTOM_PREFIX}{slug}_{n}", n + 1
    data[key] = {**spec, "base": base_key}
    _write_custom(data)
    return key


def delete_custom_preset(key: str) -> bool:
    data = _stored_custom()
    if key not in data:
        return False
    del data[key]
    _write_custom(data)
    return True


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


# ------------------------------------------------------------ CTA buttons --
# The call-to-action is drawn as a real button (vector shapes, so it stays
# crisp at any size): a rounded pill, a tilted sticker or a full-width shop
# bar, with an optional icon, a soft drop shadow, a slide-up entrance and a
# "tap me" ripple. Text width is measured with the actual font so the button
# hugs its label.

_FONT_FILES = {
    "arial black": ("ariblk.ttf",), "impact": ("impact.ttf",), "segoe ui black": ("seguibl.ttf",),
    "segoe ui bold": ("segoeuib.ttf",), "segoe ui semibold": ("seguisb.ttf", "segoeuib.ttf"),
    "segoe ui": ("segoeuib.ttf",), "arial": ("arialbd.ttf",), "bahnschrift": ("bahnschrift.ttf",),
    "trebuchet ms": ("trebucbd.ttf",), "verdana": ("verdanab.ttf",), "tahoma": ("tahomabd.ttf",),
    "georgia": ("georgiab.ttf",), "cambria": ("cambriab.ttc", "cambriab.ttf"), "calibri": ("calibrib.ttf",),
    "franklin gothic medium": ("framd.ttf",), "comic sans ms": ("comicbd.ttf",),
}


@functools.lru_cache(maxsize=32)
def _measure_font(font: str):
    try:
        from PIL import ImageFont
    except ImportError:  # pragma: no cover - Pillow is a requirement
        return None
    folder = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in _FONT_FILES.get(font.lower(), ()):
        try:
            return ImageFont.truetype(str(folder / name), 100)
        except OSError:
            continue
    return None


def text_width(text: str, font: str, size: float) -> float:
    """Rendered width of ``text`` on the 1080x1920 canvas (libass sizes a font
    by its ascent + descent, so the measurement is scaled the same way)."""
    measured = _measure_font(font)
    if measured is None:
        letters = sum(1 for ch in text if ch.isupper() or ch.isdigit())
        return size * (0.62 * letters + 0.5 * (len(text) - letters))
    ascent, descent = measured.getmetrics()
    return measured.getlength(text) * size / max(1, ascent + descent)


def _n(value: float) -> str:
    return str(int(round(value)))


def rounded_rect_path(w: float, h: float, r: float, x: float = 0.0, y: float = 0.0) -> str:
    """ASS drawing commands for a rounded rectangle (bezier corners)."""
    r = max(0.0, min(r, w / 2, h / 2))
    k = r * 0.448  # control-point offset that makes a quarter circle
    if r < 0.5:
        pts = [(0, 0), (w, 0), (w, h), (0, h)]
        return "m " + " l ".join(f"{_n(x + a)} {_n(y + b)}" for a, b in pts)
    P = lambda a, b: f"{_n(x + a)} {_n(y + b)}"  # noqa: E731
    return " ".join([
        "m", P(r, 0), "l", P(w - r, 0), "b", P(w - k, 0), P(w, k), P(w, r),
        "l", P(w, h - r), "b", P(w, h - k), P(w - k, h), P(w - r, h),
        "l", P(r, h), "b", P(k, h), P(0, h - k), P(0, h - r),
        "l", P(0, r), "b", P(0, k), P(k, 0), P(r, 0),
    ])


def _scaled(points: list[tuple], size: float, x: float, y: float) -> str:
    out = []
    for item in points:
        if isinstance(item, str):
            out.append(item)
        else:
            out.append(f"{_n(x + item[0] * size)} {_n(y + item[1] * size)}")
    return " ".join(out)


# Icons on a unit square (0..1), filled.
_ICONS = {
    # shopping bag: handle band + body
    "cart": [
        ["m", (0.27, 0.42), "l", (0.27, 0.30), "b", (0.27, 0.02), (0.73, 0.02), (0.73, 0.30),
         "l", (0.73, 0.42), "l", (0.63, 0.42), "l", (0.63, 0.30), "b", (0.63, 0.13), (0.37, 0.13),
         (0.37, 0.30), "l", (0.37, 0.42)],
        ["m", (0.10, 0.34), "l", (0.90, 0.34), "l", (0.95, 1.0), "l", (0.05, 1.0)],
    ],
    # speech bubble with a tail
    "chat": [
        ["m", (0.20, 0.06), "l", (0.80, 0.06), "b", (0.92, 0.06), (1.0, 0.14), (1.0, 0.26),
         "l", (1.0, 0.58), "b", (1.0, 0.70), (0.92, 0.78), (0.80, 0.78), "l", (0.48, 0.78),
         "l", (0.20, 0.98), "l", (0.24, 0.78), "l", (0.20, 0.78), "b", (0.08, 0.78), (0.0, 0.70),
         (0.0, 0.58), "l", (0.0, 0.26), "b", (0.0, 0.14), (0.08, 0.06), (0.20, 0.06)],
    ],
    "arrow": [
        ["m", (0.02, 0.38), "l", (0.52, 0.38), "l", (0.52, 0.12), "l", (0.98, 0.50),
         "l", (0.52, 0.88), "l", (0.52, 0.62), "l", (0.02, 0.62)],
    ],
}
# dots inside the chat bubble, drawn in the button colour
_CHAT_DOTS = [(0.30, 0.42), (0.50, 0.42), (0.70, 0.42)]

_CART_WORDS = ("basket", "cart", "checkout", "check out", "buy", "order", "shop", "add to", "bili", "orderin")
_CHAT_WORDS = ("comment", "mine", "message", "dm", "chat", "reply", "type", "pm")


def pick_icon(setting: str, text: str) -> str:
    setting = (setting or "auto").lower()
    if setting in _ICONS or setting == "none":
        return setting
    low = text.lower()
    if any(word in low for word in _CHAT_WORDS):
        return "chat"
    if any(word in low for word in _CART_WORDS):
        return "cart"
    return "arrow"


def _cta_shape(spec: dict) -> str:
    shape = spec.get("shape")
    if shape in ("pill", "rounded", "sticker", "bar", "text"):
        return shape
    return "rounded" if spec.get("box") else "text"


def cta_button_events(text: str, spec: dict, start: float, end: float, *, preview: bool = False
                      ) -> list[tuple[float, float, str, str, int]]:
    """(start, end, style, text, layer) events that draw the CTA button."""
    shape = _cta_shape(spec)
    font = spec.get("font", "Arial Black")
    size = float(spec.get("size", 50))
    icon = pick_icon(spec.get("icon", "auto"), text)
    if icon == "none":
        icon = ""
    bar = shape == "bar"
    max_w = (CANVAS_W - 60) if bar else (CANVAS_W - SIDE_L - SIDE_R)

    def layout(s: float):
        pad, gap = s * 0.72, s * 0.38
        icon_size = s * 1.0 if icon else 0.0
        tw = text_width(text, font, s)
        content = tw + (icon_size + gap if icon else 0.0)
        return pad, gap, icon_size, tw, content

    pad, gap, icon_size, tw, content = layout(size)
    if content + 2 * pad > max_w:  # long CTA: shrink the font to fit one line
        size = max(26.0, size * (max_w - 2 * pad) / (content + 2 * pad) * 0.98)
        pad, gap, icon_size, tw, content = layout(size)
    h = size * 1.8
    if bar:
        w, x0 = float(CANVAS_W), 0.0
        cx = (SIDE_L + CANVAS_W - SIDE_R) / 2 + 20
        radius = 0.0
    else:
        w = content + 2 * pad
        cx = (SIDE_L + CANVAS_W - SIDE_R) / 2 + 10
        x0 = cx - w / 2
        radius = h / 2 if shape in ("pill", "sticker") else min(h * 0.28, 26.0)
    cy = CANVAS_H - CTA_MARGIN_V - h / 2
    y0 = cy - h / 2
    content_x = (cx - content / 2) if bar else (x0 + pad)

    fill = _inline_color(spec.get("box_color", "#000000"))
    fill_alpha = int(spec.get("box_alpha", 0) or 0)
    ink = _inline_color(spec.get("color", "#FFFFFF"))
    border = int(spec.get("border", 0) or 0) if not bar else 0
    tilt = 0
    if shape == "sticker":
        tilt = int(spec.get("tilt", -4) or -4)
    rot = f"\\org({_n(cx)},{_n(cy)})\\frz{-tilt}" if tilt else ""

    rise = 0 if preview else 70

    def place(x: float, y: float, align: int = 7) -> str:
        if preview:
            return f"\\an{align}\\pos({_n(x)},{_n(y)})"
        return f"\\an{align}\\move({_n(x)},{_n(y + rise)},{_n(x)},{_n(y)},0,260)\\fad(160,0)"

    out: list[tuple[float, float, str, str, int]] = []

    def shape_event(path: str, x: float, y: float, colour: str, alpha: int, layer: int, extra: str = "") -> None:
        tags = place(x, y) + rot + f"\\bord0\\shad0\\1c{colour}\\1a&H{alpha:02X}&" + extra
        out.append((start, end, "Shape", "{" + tags + "\\p1}" + path + "{\\p0}", layer))

    # drop shadow, border ring, button
    shadow_path = rounded_rect_path(w, h, radius)
    shape_event(shadow_path, x0 + (0 if bar else 4), y0 + 10, "&H000000&", 0x9A, 3, "\\blur9")
    if border:
        ring = rounded_rect_path(w + 2 * border, h + 2 * border, radius + border if radius else 0)
        shape_event(ring, x0 - border, y0 - border, _inline_color(spec.get("border_color", "#FFFFFF")), 0, 4)
    shape_event(rounded_rect_path(w, h, radius), x0, y0, fill, fill_alpha, 5)

    # icon
    if icon:
        ix, iy = content_x, cy - icon_size / 2
        paths = [_scaled(part, icon_size, 0, 0) for part in _ICONS[icon]]
        shape_event(" ".join(paths), ix, iy, ink, 0, 6)
        if icon == "chat":
            dot = icon_size * 0.13
            dots = " ".join(rounded_rect_path(dot, dot, dot / 2, a * icon_size - dot / 2, b * icon_size - dot / 2)
                            for a, b in _CHAT_DOTS)
            shape_event(dots, ix, iy, fill, 0, 7)

    # label
    tx = content_x + (icon_size + gap if icon else 0.0)
    label_tags = place(tx, cy, 4) + rot + f"\\fs{_n(size)}\\1c{ink}\\bord0\\shad0"
    out.append((start, end, "CTA", "{" + label_tags + "}" + text, 6))

    # "tap me": two soft ripples spreading out from the button
    if spec.get("pulse") and not preview and end - start > 2.2:
        ripple = rounded_rect_path(w, h, radius)
        for delay in (1.1, 2.4):
            if start + delay + 0.8 > end:
                break
            tags = (f"\\an5\\pos({_n(cx)},{_n(cy)})" + rot + f"\\bord0\\shad0\\1c{fill}\\1a&H50&"
                    "\\t(0,800,\\fscx112\\fscy135\\1a&HFF&)")
            out.append((start + delay, start + delay + 0.8, "Shape", "{" + tags + "\\p1}" + ripple + "{\\p0}", 2))
    return out


def build_clip_ass(
    segments: list[dict],
    duration: float,
    *,
    hook: str = "",
    price_badge: str = "",
    offer_text: str = "",
    cta: str = "",
    watermark: str = "",
    style: str | dict = DEFAULT_PRESET,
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
    preset = with_accent(style if isinstance(style, dict) else get_preset(style), accent)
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
        _style_line("CTA", cta_spec if _cta_shape(cta_spec) == "text" else {**cta_spec, "box": 0, "outline": 0,
                    "shadow": 0}, scale=1.0, alignment=2,
                    margin_l=SIDE_L + 20, margin_r=SIDE_R, margin_v=CTA_MARGIN_V),
        f"Style: Shape,Arial,20,{WHITE},{WHITE},{NEAR_BLACK},{NEAR_BLACK},0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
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
        if _cta_shape(cta_spec) == "text":
            anim = "" if preview else "\\fad(200,0)\\fscx80\\fscy80\\t(0,180,\\fscx104\\fscy104)\\t(180,280,\\fscx100\\fscy100)"
            event(cta_start, duration, "CTA", "{" + anim + "}" + cta_text, layer=2)
        else:
            for start, end, name, text, layer in cta_button_events(
                    cta_text, cta_spec, cta_start, duration, preview=preview):
                event(start, end, name, text, layer=layer)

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
    preset: str | dict,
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

    if not isinstance(preset, dict):
        preset = get_preset(preset)
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    work = out_png.parent
    ass_name = f"preview_{out_png.stem}.ass"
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
