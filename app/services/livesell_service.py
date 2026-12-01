"""Live-selling clip intelligence: cues, product matching and scoring.

This is the part that makes the clipper *about selling* rather than about
generic virality. It understands the language of a live sale:

  * product demonstration - "tingnan niyo ang fabric", "look at this stitch"
  * price drop           - "₱299 na lang", "50% off"
  * bundle deal          - "buy 1 take 1", "two for 499"
  * scarcity             - "last 5 na lang", "sold out"
  * social proof         - "sold", "congrats", "thank you"
  * objection handling   - "does it shrink?", "is it legit?"
  * giveaway             - "raffle", "pamigay"
  * try-on / sizing      - "size M", "fitting"
  * comparison           - "old vs new"
  * unboxing             - "packaging", "parcel"
  * testimonial          - "review", "sabi ni customer"
  * call to action       - "comment MINE", "checkout now"

The candidate finder fuses those text cues with the audio/visual signals and
the chat replay, then cuts a sentence-aligned window around each peak. No
language model is required; when one is available it only improves the copy,
never the timestamps.
"""

from __future__ import annotations

import re
from typing import Iterable

import numpy as np

from app import config

# ------------------------------------------------------------------ cues -----
# (regex, weight). Case-insensitive, English + Tagalog/Taglish.
CUES: dict[str, list[tuple[str, float]]] = {
    "Product demonstration": [
        (r"\b(tingnan|look|check|demo|ipakita|show|quality|fabric|material|stitch|close[- ]?up|detail)\b", 1.0),
        (r"\b(suot|fit|haba|taas|lapad|dikit|up close|zoom)\b", 0.8),
    ],
    "Price drop": [
        (r"(₱|\bphp\b|\bpesos?\b|\bpresyo\b|\bprice\b|\bmagkano\b)", 1.5),
        (r"\b(discount|sale|off|bawas|drop|markdown|mura|less|promo)\b", 1.7),
    ],
    "Bundle deal": [
        (r"\b(bundle|buy\s*1\s*take\s*1|b1t1|take\s*2|2\s*for|3\s*for|set|libre|free)\b", 1.6),
    ],
    "Scarcity / urgency": [
        (r"\b(last|limited|few|konti|ubos|sold\s*out|stocks?|habol|bilisan|hurry|today only|now na)\b", 1.7),
    ],
    "Social proof": [
        (r"\b(sold|orders?|congrats|thank you|salamat|reviews?|feedback|legit|nakaorder)\b", 1.2),
    ],
    "Objection handling": [
        (r"\b(shrink|scam|return|refund|shipping|matagal|bakit|why|size|fit|sukat)\b", 1.1),
        (r"\?", 0.4),
    ],
    "Giveaway": [
        (r"\b(giveaway|raffle|pamigay|libreng|winner|prize|panalo)\b", 2.0),
    ],
    "Try-on / sizing": [
        (r"\b(try on|fitting|suot|size|measure|model|small|medium|large|xl|2xl|3xl)\b", 1.2),
    ],
    "Comparison": [
        (r"\b(compare|versus|vs\.?|mas maganda|better than|original|old|new)\b", 1.0),
    ],
    "Unboxing": [
        (r"\b(unbox|pack|packaging|parcel|open|sealed|arrive)\b", 1.2),
    ],
    "Testimonial": [
        (r"\b(testimonial|review|customer said|sabi ni|recommend|rating)\b", 1.4),
    ],
    "Call to action": [
        (r"\b(comment|mine|checkout|order now|bilhin|click|basket|cart|pm|dm|claim|link in bio|yellow basket)\b", 1.8),
    ],
}

COMPILED_CUES = {
    category: [(re.compile(pattern, re.I), weight) for pattern, weight in patterns]
    for category, patterns in CUES.items()
}

CATEGORY_CTA = {
    "Product demonstration": "Comment MINE to reserve this piece",
    "Price drop": "Tap the basket before the price goes back up",
    "Bundle deal": "Comment BUNDLE and we'll reserve yours",
    "Scarcity / urgency": "Checkout now while your size is still available",
    "Social proof": "Join the buyers - comment SOLD to order",
    "Objection handling": "Ask your question in the chat, we'll answer live",
    "Giveaway": "Follow and comment to join the giveaway",
    "Try-on / sizing": "Comment your size and we'll check stock",
    "Comparison": "Tell us which one you prefer in the comments",
    "Unboxing": "Order now and we'll pack it the same day",
    "Testimonial": "Message us to order the one they reviewed",
    "Call to action": "Comment MINE to reserve yours",
}

CATEGORY_HOOK = {
    "Product demonstration": "Look at this up close",
    "Price drop": "The price just dropped",
    "Bundle deal": "This bundle is the deal",
    "Scarcity / urgency": "Last pieces - watch this",
    "Social proof": "Look how fast this sold",
    "Objection handling": "You asked, here's the answer",
    "Giveaway": "We're giving this away",
    "Try-on / sizing": "Here's how it fits",
    "Comparison": "Old vs new - the difference",
    "Unboxing": "This is exactly how it ships",
    "Testimonial": "A buyer just said this",
    "Call to action": "Here's how to claim it",
}

_PRICE_PATTERNS = [
    re.compile(r"(?:₱|php|p|peso[s]?)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.I),
    re.compile(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:php|pesos?|each|per piece)", re.I),
]
_OFFER_PATTERN = re.compile(
    r"\b(buy\s*1\s*take\s*1|b1t1|\d+\s*%\s*off|bundle|2\s*for\s*\d+|3\s*for\s*\d+|"
    r"free shipping|libre(?:ng)? shipping|free gift|plus free|promo)\b",
    re.I,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def detect_cues(text: str) -> dict[str, dict]:
    """Return cue hits per live-selling category for a piece of text."""
    text = _norm(text)
    found: dict[str, dict] = {}
    for category, patterns in COMPILED_CUES.items():
        hits: list[str] = []
        score = 0.0
        for pattern, weight in patterns:
            matches = pattern.findall(text)
            if matches:
                score += weight * min(3, len(matches))
                hits.extend(str(m).strip() for m in matches[:3])
        if score > 0:
            found[category] = {"score": round(score, 2), "hits": hits[:6]}
    return found


def dominant_category(cues: dict[str, dict], fallback: str = "Product demonstration") -> str:
    if not cues:
        return fallback
    return max(cues.items(), key=lambda pair: pair[1].get("score", 0))[0]


def _alias_terms(product) -> list[str]:
    name = str(getattr(product, "name", "") or "").strip()
    aliases = getattr(product, "alias_list", None)
    if callable(aliases):
        aliases = aliases()
    terms = [name] + list(aliases or [])
    out = []
    for term in terms:
        term = _norm(term).lower()
        if len(term) >= 2:
            out.append(term)
    return out


def match_products(text: str, products: Iterable, start: float, end: float) -> list[dict]:
    """Score every catalog product against a transcript window."""
    lowered = " " + _norm(text).lower() + " "
    matches: list[dict] = []
    for product in products or []:
        terms = _alias_terms(product)
        hits = [term for term in terms if term and term in lowered]
        if not hits:
            continue
        score = float(len(hits))
        p_start = getattr(product, "start_time", None)
        p_end = getattr(product, "end_time", None)
        if p_start is not None and p_end is not None:
            overlap = max(0.0, min(float(end), float(p_end)) - max(float(start), float(p_start)))
            if overlap > 0:
                score += 2.0 + overlap / max(1.0, float(end) - float(start))
        matches.append({"product": product, "score": round(score, 2), "hits": hits[:4]})
    matches.sort(key=lambda item: -item["score"])
    return matches


def extract_price(text: str) -> str:
    for pattern in _PRICE_PATTERNS:
        match = pattern.search(text or "")
        if not match:
            continue
        raw = match.group(0).strip()
        number = match.group(1)
        if not raw:
            continue
        if raw.lower().startswith(("php", "p", "peso")):
            return f"₱{number}"
        return f"₱{number}"
    return ""


def extract_offer(text: str) -> str:
    match = _OFFER_PATTERN.search(text or "")
    if not match:
        return ""
    return _norm(match.group(0)).title()


def _snap_start(target: float, segments: list[dict], max_distance: float = 4.0) -> float:
    best = target
    best_distance = max_distance
    for segment in segments:
        start = float(segment.get("start", 0.0))
        distance = abs(start - target)
        if distance < best_distance:
            best, best_distance = start, distance
    return round(max(0.0, best), 3)


def _snap_end(target: float, segments: list[dict], max_distance: float = 5.0) -> float:
    best = target
    best_distance = max_distance
    for segment in segments:
        end = float(segment.get("end", 0.0))
        distance = abs(end - target)
        if distance < best_distance:
            best, best_distance = end, distance
    return round(max(0.0, best), 3)


def _text_for_range(segments: list[dict], start: float, end: float) -> str:
    return " ".join(
        str(segment.get("text", "")).strip()
        for segment in segments
        if float(segment.get("end", 0.0)) > start and float(segment.get("start", 0.0)) < end
    ).strip()


def _segments_for_range(segments: list[dict], start: float, end: float) -> list[dict]:
    return [
        segment for segment in segments
        if float(segment.get("end", 0.0)) > start and float(segment.get("start", 0.0)) < end
    ]


def _best_sentence(text: str) -> str:
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text or "") if s.strip()]
    if not sentences:
        return _norm(text)[:90]
    scored = []
    for sentence in sentences:
        cues = detect_cues(sentence)
        weight = sum(item.get("score", 0) for item in cues.values())
        scored.append((weight, len(sentence), sentence))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    return scored[0][2]


def _title(product_name: str, category: str, text: str) -> str:
    if product_name:
        return _norm(f"{product_name} - {category.lower()}")[:120]
    sentence = _best_sentence(text)
    words = sentence.split()
    short = " ".join(words[:9]).strip(" .,!?:;")
    if short:
        return (short[:1].upper() + short[1:])[:120]
    return category


def _hook(category: str, text: str) -> str:
    sentence = _best_sentence(text)
    words = sentence.split()
    short = " ".join(words[:12]).strip(" .,!?:;")
    if short and len(short) >= 8:
        return (short[:1].upper() + short[1:])[:110]
    return CATEGORY_HOOK.get(category, "Watch this moment")


def _hashtags(product_name: str, category: str, platform: str) -> str:
    def slug(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "", str(value or "")).strip()

    tags = ["#LiveSelling", "#LiveSale"]
    if platform:
        tags.append("#" + slug(platform.replace(" Live", "")))
    product_tag = slug(product_name)
    if product_tag:
        tags.append("#" + product_tag)
    category_tag = slug(category)
    if category_tag and category_tag.lower() not in ("products", "calltoaction"):
        tags.append("#" + category_tag)
    tags.append("#ShopLive")
    return " ".join(dict.fromkeys(tags))


def _caption(product_name: str, price: str, offer: str, category: str, cta: str) -> str:
    parts = []
    if product_name:
        parts.append(product_name)
    if price:
        parts.append(price)
    if offer:
        parts.append(offer)
    lead = " · ".join(parts) if parts else CATEGORY_HOOK.get(category, "Live find")
    return f"{lead}. {cta}".strip()


def _moving_average(values: list[float], window: int = 5) -> np.ndarray:
    if not values:
        return np.zeros(0, dtype=np.float32)
    array = np.asarray(values, dtype=np.float32)
    if window <= 1 or array.size < window:
        return array
    kernel = np.ones(window, dtype=np.float32) / window
    padded = np.pad(array, (window // 2, window - 1 - window // 2), mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def _fit(values: list[float], length: int) -> list[float]:
    if len(values) >= length:
        return [float(v) for v in values[:length]]
    return [float(v) for v in values] + [0.0] * (length - len(values))


def _cue_timeline(segments: list[dict], duration: int) -> tuple[list[float], list[dict]]:
    """Spread each segment's cue score across its seconds."""
    timeline = [0.0] * duration
    per_segment: list[dict] = []
    for index, segment in enumerate(segments):
        start = max(0, int(float(segment.get("start", 0.0))))
        end = min(duration, max(start + 1, int(np.ceil(float(segment.get("end", 0.0))))))
        cues = detect_cues(str(segment.get("text", "")))
        total = sum(item.get("score", 0.0) for item in cues.values())
        per_segment.append({"index": index, "cues": cues, "total": round(total, 2)})
        if total <= 0:
            continue
        span = max(1, end - start)
        for second in range(start, min(duration, end)):
            timeline[second] += total / span
    return timeline, per_segment


def _product_timeline(segments: list[dict], products: list, duration: int) -> list[float]:
    timeline = [0.0] * duration
    if not products:
        return timeline
    for segment in segments:
        start = max(0, int(float(segment.get("start", 0.0))))
        end = min(duration, max(start + 1, int(np.ceil(float(segment.get("end", 0.0))))))
        matches = match_products(str(segment.get("text", "")), products, start, end)
        if matches:
            value = min(1.0, matches[0]["score"] / 3.0)
            for second in range(start, min(duration, end)):
                timeline[second] = max(timeline[second], value)
    return timeline


def _peak_indices(values: np.ndarray, *, min_distance: int = 12, limit: int = 200) -> list[int]:
    if values.size == 0:
        return []
    peaks: list[int] = []
    for index in range(values.size):
        lo = max(0, index - min_distance)
        hi = min(values.size, index + min_distance + 1)
        if values[index] >= float(values[lo:hi].max()):
            peaks.append(index)
    # Collapse plateaus: keep one index per run.
    collapsed: list[int] = []
    for index in peaks:
        if collapsed and index - collapsed[-1] <= 2:
            if values[index] > values[collapsed[-1]]:
                collapsed[-1] = index
            continue
        collapsed.append(index)
    collapsed.sort(key=lambda i: -float(values[i]))
    return collapsed[:limit]


def find_candidates(
    segments: list[dict],
    duration: float,
    *,
    signals: dict | None = None,
    chat: dict | None = None,
    products: Iterable | None = None,
    platform: str = "TikTok Live",
    layout: str = "crop",
    max_candidates: int | None = None,
    quality_bar: float | None = None,
) -> list[dict]:
    """Find scored, sentence-aligned live-selling clips. Pure function."""
    settings = config.load_settings()
    minimum, maximum, target_length = config.clip_limits()
    max_candidates = int(max_candidates or settings.get("max_candidates", 40) or 40)
    quality_bar = config.quality_bar() if quality_bar is None else float(quality_bar)
    products = list(products or [])
    segments = [s for s in segments if str(s.get("text", "")).strip()]
    if not segments:
        return []

    duration = max(float(duration or 0.0), max(float(s.get("end", 0.0)) for s in segments))
    length = int(max(1, round(duration + 0.999)))

    signals = signals or {}
    combined = _fit(list(signals.get("combined") or []), length)
    audio = _fit(list((signals.get("audio") or {}).get("score") or []), length)
    visual = _fit(list((signals.get("visual") or {}).get("score") or []), length)
    chat_score = _fit(list((chat or {}).get("score") or []), length)
    cue_timeline, segment_cues = _cue_timeline(segments, length)
    product_timeline = _product_timeline(segments, products, length)

    def norm(values: list[float], percentile: float = 95.0) -> np.ndarray:
        array = np.asarray(values, dtype=np.float32)
        if not array.size:
            return array
        ceiling = float(np.percentile(array, percentile))
        if ceiling <= 1e-6:
            ceiling = float(array.max())
        if ceiling <= 1e-6:
            return np.zeros_like(array)
        return np.clip(array / ceiling, 0.0, 1.0)

    cue_norm = norm(cue_timeline)
    product_norm = np.asarray(product_timeline, dtype=np.float32)
    fused = (
        0.34 * np.asarray(combined, dtype=np.float32)
        + 0.18 * np.asarray(audio, dtype=np.float32)
        + 0.12 * np.asarray(visual, dtype=np.float32)
        + 0.26 * cue_norm
        + 0.10 * np.asarray(chat_score, dtype=np.float32)
        + 0.06 * product_norm
    )
    smooth = _moving_average(fused.tolist(), window=5)

    # Candidate peaks: the fused signal plus the strongest text-only moments,
    # so a quiet price reveal still becomes a clip.
    peaks = _peak_indices(smooth, min_distance=max(6, int(target_length // 3)), limit=240)
    for item in sorted(segment_cues, key=lambda value: -value["total"])[:60]:
        peaks.append(int(float(segments[item["index"]].get("start", 0.0))))
    seen_peaks: list[int] = []
    for peak in peaks:
        if any(abs(peak - existing) < max(4, int(target_length // 4)) for existing in seen_peaks):
            continue
        seen_peaks.append(peak)

    accepted: list[dict] = []
    accepted_ranges: list[tuple[float, float]] = []
    for peak in seen_peaks:
        if len(accepted) >= max_candidates * 2:
            break
        peak_time = float(peak)
        start = _snap_start(peak_time - target_length * 0.38, segments)
        end = _snap_end(start + target_length, segments)
        if end - start < minimum:
            end = _snap_end(start + minimum, segments) if start + minimum <= duration else duration
        if end - start > maximum:
            end = start + maximum
        if end - start < minimum or end > duration + 0.5:
            continue
        if end - start < minimum:
            continue
        if any(
            min(end, other_end) - max(start, other_start) > 0.35 * min(end - start, other_end - other_start)
            for other_start, other_end in accepted_ranges
        ):
            continue

        text = _text_for_range(segments, start, end)
        if not text:
            continue
        cues = detect_cues(text)
        category = dominant_category(cues)
        matches = match_products(text, products, start, end)
        product = matches[0]["product"] if matches else None
        product_name = str(getattr(product, "name", "") or "") if product else ""

        price = extract_price(text)
        if not price and product is not None:
            price = str(getattr(product, "price_text", "") or "").strip()
        offer = extract_offer(text)

        seconds = slice(max(0, int(start)), min(length, int(np.ceil(end))))
        peak_value = float(smooth[seconds].max()) if smooth.size else 0.0
        cue_value = float(cue_norm[seconds].max()) if cue_norm.size else 0.0
        audio_value = float(np.mean(audio[max(0, int(start)):min(length, int(np.ceil(end)))]) or 0.0)
        visual_value = float(np.mean(visual[max(0, int(start)):min(length, int(np.ceil(end)))]) or 0.0)
        chat_value = float(np.mean(chat_score[max(0, int(start)):min(length, int(np.ceil(end)))]) or 0.0)

        score = (
            46.0 * peak_value
            + 18.0 * cue_value
            + 10.0 * audio_value
            + 6.0 * visual_value
            + 10.0 * chat_value
            + (10.0 if product is not None else 0.0)
        )
        # Cross-signal bonus: what was said, what the room did, and what the
        # product catalog knows all agree.
        agreements = sum(1 for value in (cue_value, audio_value, visual_value, chat_value) if value >= 0.45)
        score += 2.0 * max(0, agreements - 1)
        score = round(max(0.0, min(100.0, score)), 1)

        if score < quality_bar:
            continue

        cta = CATEGORY_CTA.get(category, "Comment MINE to reserve yours")
        title = _title(product_name, category, text)
        hook = _hook(category, text)
        evidence = text[:600]
        breakdown = {
            "peak": round(peak_value, 3),
            "cues": round(cue_value, 3),
            "audio": round(audio_value, 3),
            "visual": round(visual_value, 3),
            "chat": round(chat_value, 3),
            "product": bool(product is not None),
            "category": category,
            "cue_hits": {key: value.get("hits", [])[:4] for key, value in cues.items()},
        }
        accepted.append(
            {
                "start_time": round(start, 3),
                "end_time": round(end, 3),
                "category": category,
                "title": title,
                "hook": hook,
                "caption": _caption(product_name, price, offer, category, cta),
                "cta": cta,
                "hashtags": _hashtags(product_name, category, platform),
                "transcript_evidence": evidence,
                "explanation": (
                    f"Live-selling {category.lower()} moment. "
                    f"Cue strength {int(cue_value * 100)}%, audio {int(audio_value * 100)}%, "
                    f"visual {int(visual_value * 100)}%, chat {int(chat_value * 100)}%."
                    + (f" Product: {product_name}." if product_name else "")
                ),
                "score": score,
                "score_breakdown": breakdown,
                "product_id": getattr(product, "id", None) if product is not None else None,
                "product_name": product_name,
                "price_text": price,
                "offer_text": offer,
                "badge_text": " · ".join(part for part in (price, offer) if part),
                "layout": layout,
                "origin": "analysis",
            }
        )
        accepted_ranges.append((start, end))
        if len(accepted) >= max_candidates:
            break

    accepted.sort(key=lambda item: -item["score"])
    for order, item in enumerate(accepted, start=1):
        item["sort_order"] = order
    return accepted


def best_layout(project_layout: str, source_width: int, source_height: int) -> str:
    """Keep a vertical livestream vertical; otherwise honour the project default."""
    if project_layout in config.CLIP_LAYOUTS:
        return project_layout
    if source_width and source_height and source_height > source_width * 1.15:
        return "vertical"
    return "crop"


def copy_prompt(candidate: dict, product_name: str, language: str) -> str:
    """Prompt used for the optional local-LLM copy pass (titles only)."""
    return (
        "You are writing short-form selling copy for a live-selling clip. "
        "Use ONLY the transcript and product name below. Never invent a price, "
        "discount, testimonial or claim.\n\n"
        f"PRODUCT: {product_name or '(not specified)'}\n"
        f"LANGUAGE: {language}\n"
        f"CATEGORY: {candidate.get('category')}\n"
        f"TRANSCRIPT: {candidate.get('transcript_evidence', '')[:1200]}\n\n"
        "Return STRICT JSON: {\"title\":\"max 70 chars\",\"hook\":\"max 60 chars\","
        "\"caption\":\"social caption\",\"cta\":\"one line\",\"hashtags\":\"#tag #tag\"}"
    )
