"""Platform packs, the repeat-clip guard and the posting planner.

Rules come from the platforms' own seller guidance (2025-2026):
- TikTok Shop: shoppable videos that are near-duplicates of each other get
  less reach; post 1-3 a day; the call to action is the orange basket.
- Shopee Video: no other app's watermark, no unlicensed music, AI-made or
  AI-edited videos need the AI label; buyers tap the product below the video.
- Facebook: there is no basket, so the order is a comment ("MINE + size").
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta


@dataclass(frozen=True)
class Pack:
    key: str
    label: str
    cta: str
    hashtags: tuple[str, ...]
    max_hashtags: int
    per_day: int
    max_seconds: int
    checklist: tuple[str, ...] = field(default_factory=tuple)


PACKS: dict[str, Pack] = {
    "tiktok": Pack(
        key="tiktok", label="TikTok Shop", cta="Tap the basket to check out",
        hashtags=("#TikTokShopPH", "#LiveSelling"), max_hashtags=5, per_day=3, max_seconds=60,
        checklist=(
            "Tag the product (the orange basket) on every clip; a clip without it can't sell.",
            "Post at most 3 a day and space them out; near-identical clips get less reach.",
            "Use TikTok's own music library if you add music.",
            "Turn on \"AI-generated content\" only if you added AI voices or images; auto-captions don't need it.",
        ),
    ),
    "shopee": Pack(
        key="shopee", label="Shopee Video", cta="Tap the product below to buy",
        hashtags=("#ShopeePH", "#ShopeeVideo"), max_hashtags=3, per_day=3, max_seconds=60,
        checklist=(
            "Link the product from your shop before posting.",
            "No other app's watermark: these clips only carry your own @handle.",
            "No outside music: Shopee mutes or removes videos with unlicensed songs.",
            "Tick the AI label if Shopee asks whether AI helped make or edit the video.",
        ),
    ),
    "facebook": Pack(
        key="facebook", label="Facebook Reels", cta="Comment MINE + your size to order",
        hashtags=("#LiveSelling", "#OnlineSellerPH"), max_hashtags=3, per_day=2, max_seconds=90,
        checklist=(
            "Post as a Reel from your page so it shows up for non-followers.",
            "Pin a comment with how to order and your next live time.",
            "Reply to MINE comments fast; Messenger orders go cold within the hour.",
        ),
    ),
}

_PLATFORM_MAP = {"tiktok": "tiktok", "shopee": "shopee", "lazada": "shopee", "facebook": "facebook",
                 "fb": "facebook", "youtube": "facebook"}

# what each platform's buyers physically do to order
_BASKET_RE = re.compile(r"\b(tap|click|check\s?out|add)\b.*\b(basket|cart|link|product)\b|\bcheckout now\b", re.I)
_COMMENT_RE = re.compile(r"\bcomment\b\s+(mine|sold|bundle)\b", re.I)


def pack_key(platform: str) -> str:
    low = (platform or "").lower()
    for word, key in _PLATFORM_MAP.items():
        if word in low:
            return key
    return "tiktok"


# category CTAs that fit how each platform's buyers order
_CATEGORY_CTA = {
    "basket": {
        "Product demonstration": "Tap the basket to grab this piece",
        "Bundle deal": "Tap the basket for the bundle",
        "Social proof": "Join the buyers - tap the basket",
        "Call to action": "Tap the basket to order yours",
        "Try-on / sizing": "Pick your size in the basket",
        "Testimonial": "Tap the basket for the one they reviewed",
    },
    "facebook": {
        "Price drop": "Comment MINE before the price goes back up",
        "Scarcity / urgency": "Comment MINE + size while stock lasts",
        "Unboxing": "Comment MINE and we'll pack it the same day",
    },
}


def category_cta(category: str, key: str, default: str) -> str:
    table = _CATEGORY_CTA["facebook" if key == "facebook" else "basket"]
    return table.get(category) or adapt_cta(default, key)


def adapt_cta(cta: str, key: str) -> str:
    """Swap a call to action that can't work on this platform for one that can."""
    cta = (cta or "").strip()
    pack = PACKS.get(key, PACKS["tiktok"])
    if not cta:
        return pack.cta
    if key == "facebook" and _BASKET_RE.search(cta):
        return pack.cta  # Facebook has no basket
    if key in ("tiktok", "shopee") and _COMMENT_RE.search(cta):
        return pack.cta  # a shoppable video sells through the basket, not comments
    return cta


def hashtags_for(hashtags: str, key: str) -> str:
    pack = PACKS.get(key, PACKS["tiktok"])
    own = [t for t in re.findall(r"#\w+", hashtags or "")
           if t.lower() not in {"#tiktok", "#shopee", "#facebook", "#lazada", "#youtube", "#other"}]
    tags = list(dict.fromkeys([pack.hashtags[0], *own, *pack.hashtags[1:]]))
    return " ".join(tags[: pack.max_hashtags])


def caption_for(clip, key: str) -> str:
    """The post text for one platform: caption with the right CTA, then hashtags."""
    cta = adapt_cta(clip.cta, key)
    caption = (clip.caption or clip.title or "").strip()
    if clip.cta and clip.cta in caption:
        caption = caption.replace(clip.cta, cta)
    elif cta.lower() not in caption.lower():
        caption = f"{caption} {cta}".strip() if caption.endswith((".", "!", "?")) or not caption \
            else f"{caption}. {cta}"
    return f"{caption}\n{hashtags_for(clip.hashtags, key)}".strip()


# ---------------------------------------------------------- repeat guard ---


def _text(clip) -> str:
    return " ".join(str(x or "") for x in (clip.hook, clip.title, (clip.transcript_evidence or "")[:300])).lower()


def _overlap(a, b) -> float:
    shared = min(a.end_time, b.end_time) - max(a.start_time, b.start_time)
    return max(0.0, shared) / max(0.1, min(a.end_time - a.start_time, b.end_time - b.start_time))


def similar(a, b) -> str:
    """Why two clips would look like duplicates to the platform ('' if they don't)."""
    if _overlap(a, b) > 0.5:
        return "uses the same part of the live"
    same_product = (a.product_id and a.product_id == b.product_id) or \
        (a.product_name and a.product_name.lower() == (b.product_name or "").lower())
    words = difflib.SequenceMatcher(None, _text(a), _text(b)).ratio()
    if same_product and (a.category == b.category or words > 0.6):
        return f"same product ({a.product_name or 'item'}) and the same kind of moment"
    if words > 0.8:
        return "almost the same words"
    return ""


def repeat_warnings(clips: list) -> dict[int, tuple[int, str]]:
    """{clip_id: (other_clip_id, reason)} for clips that repeat an earlier, higher-scored one."""
    out: dict[int, tuple[int, str]] = {}
    ranked = sorted(clips, key=lambda c: -(c.score or 0))
    for i, clip in enumerate(ranked):
        for better in ranked[:i]:
            if better.id in out:
                continue
            reason = similar(clip, better)
            if reason:
                out[clip.id] = (better.id, reason)
                break
    return out


# -------------------------------------------------------- posting planner ---

SLOTS = ("12:00", "19:00", "21:00")  # PH lunch break and evening scroll peaks


def schedule(clips: list, key: str, start: date | None = None, per_day: int | None = None) -> list[dict]:
    """Spread clips over days: best first, never the same product or a repeat on one day."""
    pack = PACKS.get(key, PACKS["tiktok"])
    per_day = max(1, min(per_day or pack.per_day, len(SLOTS)))
    start = start or (datetime.now().date() + timedelta(days=1))
    days: list[list] = []
    for clip in sorted(clips, key=lambda c: -(c.score or 0)):
        for day in days:
            if len(day) < per_day and not any(similar(clip, other) or
                                              (clip.product_id and clip.product_id == other.product_id)
                                              for other in day):
                day.append(clip)
                break
        else:
            days.append([clip])
    plan = []
    for offset, day in enumerate(days):
        for slot, clip in zip(SLOTS[:per_day] if per_day > 1 else ("19:00",), day):
            plan.append({"clip": clip, "date": start + timedelta(days=offset), "time": slot})
    return plan
