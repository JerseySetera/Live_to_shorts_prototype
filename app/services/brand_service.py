"""Brand kit, correct product names, and live prices for clips.

A project belongs to a brand (the seller's shop, stored as a Client). The
brand gives every clip its look (@handle, logo, colour, caption style), the
"LIVE again tonight" teaser, and a list of words speech-to-text keeps
mishearing. The project's product list gives the correct product names
(fixed in captions and titles) and the current prices (Price Sync).
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from app.models import Clip, Product, Project

DEFAULT_TEASER = "LIVE ulit {schedule}!"

# Common words that look like product names to a fuzzy matcher but must never
# be "corrected" (Taglish selling talk + short English words).
_PROTECTED = {
    "ganda", "maganda", "lang", "size", "sizes", "code", "confirm", "mine", "guys", "ate", "kuya",
    "this", "that", "with", "have", "your", "price", "today", "right", "white", "black", "brown",
    "women", "mens", "men's", "women's", "pair", "pairs", "available", "next", "style", "color",
    "original", "retail", "salamat", "thank", "naman", "siya", "tayo", "ito", "yung", "mga",
}
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’-]*")


@dataclass
class Brand:
    name: str = ""
    handle: str = ""
    logo_path: str = ""
    accent: str = ""
    caption_preset: str = ""
    teaser: str = ""
    fixes: dict | None = None


def brand_for(project: Project | None) -> Brand:
    client = getattr(project, "client", None) if project is not None else None
    if client is None:
        return Brand(fixes={})
    return Brand(
        name=client.name or "",
        handle=_handle(client.handle),
        logo_path=client.logo_path or "",
        accent=normalise_color(client.accent_color),
        caption_preset=client.caption_preset or "",
        teaser=teaser_line(client),
        fixes=parse_fixes(client.word_fixes),
    )


def _handle(value: str) -> str:
    value = str(value or "").strip()
    if value and not value.startswith("@"):
        value = "@" + value
    return value


def normalise_color(value: str) -> str:
    value = str(value or "").strip()
    if re.fullmatch(r"#?[0-9a-fA-F]{6}", value):
        return "#" + value.lstrip("#").upper()
    return ""


def teaser_line(client) -> str:
    """'LIVE ulit Mon-Sat 8PM!' - or '' when the brand has no schedule."""
    if client is None or not client.teaser_enabled:
        return ""
    schedule = str(client.live_schedule or "").strip()
    text = str(client.teaser_text or "").strip() or DEFAULT_TEASER
    if "{schedule}" in text:
        if not schedule:
            return ""
        text = text.replace("{schedule}", schedule)
    return text[:80]


def parse_fixes(raw: str) -> dict:
    """'Locos=Lacoste, Baileese = Bailey's' -> {'locos': 'Lacoste', ...}."""
    fixes = {}
    for part in re.split(r"[,\n;]+", str(raw or "")):
        if "=" not in part:
            continue
        wrong, right = (x.strip() for x in part.split("=", 1))
        if wrong and right:
            fixes[wrong.lower()] = right
    return fixes


# ------------------------------------------------------------ product names --


def vocabulary(products: list[Product]) -> list[str]:
    """Correct spellings to steer towards: product names and their aliases."""
    words: list[str] = []
    for product in products or []:
        for term in [product.name] + list(product.alias_list):
            for word in _WORD_RE.findall(term or ""):
                if len(word) >= 4 and word.lower() not in _PROTECTED:
                    words.append(word)
    seen, out = set(), []
    for word in words:
        if word.lower() not in seen:
            seen.add(word.lower())
            out.append(word)
    return out


def hotwords(project: Project | None) -> str:
    """Product and brand names to prime speech-to-text with (source fix)."""
    if project is None:
        return ""
    words = vocabulary(list(project.products))
    brand = brand_for(project)
    words += [v for v in (brand.fixes or {}).values()]
    return " ".join(dict.fromkeys(words))[:400]


def fix_text(text: str, vocab: list[str], fixes: dict) -> str:
    """Correct misheard names: explicit fixes first, then close spellings."""
    if not text or (not vocab and not fixes):
        return text
    lower_vocab = {w.lower(): w for w in vocab}

    def repl(match: re.Match) -> str:
        word = match.group(0)
        key = word.lower()
        if key in fixes:
            return fixes[key]
        if key in _PROTECTED or len(key) < 4 or key in lower_vocab:
            return lower_vocab.get(key, word) if key in lower_vocab else word
        close = difflib.get_close_matches(key, lower_vocab.keys(), n=1, cutoff=0.85)
        return lower_vocab[close[0]] if close else word

    text = _apply_phrase_fixes(text, fixes)
    return _WORD_RE.sub(repl, text)


def _apply_phrase_fixes(text: str, fixes: dict) -> str:
    """Multi-word fixes ('lacos te' = 'Lacoste') are applied as phrases."""
    for wrong, right in fixes.items():
        if " " in wrong:
            text = re.sub(re.escape(wrong), right, text, flags=re.I)
    return text


def fix_segments(segments: list[dict], project: Project | None) -> list[dict]:
    """Return copies of transcript segments with product names corrected."""
    if project is None:
        return segments
    vocab = vocabulary(list(project.products))
    fixes = brand_for(project).fixes or {}
    if not vocab and not fixes:
        return segments
    out = []
    for segment in segments:
        entry = dict(segment)
        entry["text"] = fix_text(str(segment.get("text", "")), vocab, fixes)
        if segment.get("words"):
            entry["words"] = [
                {**w, "word": fix_text(str(w.get("word", "")), vocab, fixes)} for w in segment["words"]
            ]
        out.append(entry)
    return out


# ------------------------------------------------------------- Price Sync ----


def current_price(clip: Clip, product: Product | None) -> str:
    """The price a clip should show now: the product list wins over what was
    heard on the live, because the posted price must match the listing."""
    if product is not None and str(product.price_text or "").strip():
        return product.price_text.strip()
    return str(clip.price_text or "").strip()


def stale_clips(project: Project) -> dict[int, tuple[str, str]]:
    """{clip_id: (shown, now)} for every rendered clip with an outdated price."""
    products = {p.id: p for p in project.products}
    out = {}
    for clip in project.clips:
        stale = stale_price(clip, products.get(clip.product_id))
        if stale:
            out[clip.id] = stale
    return out


def stale_price(clip: Clip, product: Product | None) -> tuple[str, str] | None:
    """(shown, now) when a rendered clip shows a price that no longer matches."""
    if not clip.output_path or not clip.rendered_price:
        return None
    now = current_price(clip, product)
    if now and now != clip.rendered_price:
        return clip.rendered_price, now
    return None
