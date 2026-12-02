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
from app.services import copy_service, platform_service

# ------------------------------------------------------------------ cues -----
# (regex, weight). Case-insensitive, English + Tagalog/Taglish.
CUES: dict[str, list[tuple[str, float]]] = {
    "Product demonstration": [
        (r"\b(tingnan|look|check|demo|ipakita|show|quality|fabric|material|stitch|close[- ]?up|detail)\b", 1.0),
        (r"\b(suot|fit|haba|taas|lapad|dikit|up close|zoom)\b", 0.8),
        # Praise while showing the item is how most Filipino sellers demo.
        (r"\b(ganda|maganda|perfect|comfortable|comfy|soft|malambot|look at (?:that|this)|this one|eto|ito po)\b", 0.9),
    ],
    "Price drop": [
        (r"(₱|\bphp\b|\bpesos?\b|\bpresyo\b|\bprice\b|\bmagkano\b)", 1.5),
        (r"\b(discount|sale|off|bawas|drop|markdown|mura|less|promo)\b", 1.7),
        # Spoken prices rarely carry a currency sign: "190 po", "600 lang",
        # "original price 195", "Active is 240".
        (r"\b(original|retail|regular|srp|presyo)\s*(price)?\b", 1.4),
        (r"\b\d{2,5}\s*(lang|only|each|pesos?|dollars?|bucks)\b", 1.9),
        (r"\b(price|presyo)\s+(niya|nya|is|po)\b|\b(is|for)\s+(only\s+)?\d{3,5}\b", 1.4),
        (r"\b(for today|today only|ngayon lang|right now|dollars?\s+off)\b", 1.5),
    ],
    "Bundle deal": [
        (r"\b(bundle|buy\s*1\s*take\s*1|b1t1|take\s*2|2\s*for|3\s*for|set|libre|free)\b", 1.6),
        (r"\bif you buy\s+\w+|\b\d+\s+for\s+\d{2,5}\b|\b(two|three|four|five|six|\d+)\s+(pairs?|pcs|pieces)\b", 1.7),
    ],
    "Scarcity / urgency": [
        (r"\b(last|limited|few|konti|ubos|sold\s*out|stocks?|habol|bilisan|hurry|today only|now na)\b", 1.7),
        # Flash "mine" countdowns: "5, 4, 3, 2, 1" / "54321".
        # Whisper often hears the countdown as "5 for 321".
        (r"\b5\W{0,2}(?:4|for|four)\W{0,2}3\W{0,2}2\W{0,2}1\b|\bfive,?\s+four,?\s+three\b", 2.2),
        (r"\b(isa na lang|last (pair|piece|size)|one left|natitira|wala na)\b", 1.6),
    ],
    "Social proof": [
        (r"\b(sold|orders?|congrats|thank you|salamat|reviews?|feedback|legit|nakaorder)\b", 1.2),
        # Buyers claiming items live ("confirm", "mined") is the room selling.
        (r"\b(confirm(ed)?|mined|nakuha|got it)\b", 1.3),
    ],
    "Objection handling": [
        # "size" alone is stock talk, not an objection (it is the most common
        # word in a sneaker sale): only real buyer doubts count here.
        (r"\b(shrink|scam|return|refund|shipping|matagal|bakit|why|totoo ba|original ba|legit ba|masikip|maluwag)\b", 1.1),
        (r"\?", 0.3),
    ],
    "Giveaway": [
        (r"\b(giveaway|raffle|pamigay|libreng|winner|prize|panalo)\b", 2.0),
    ],
    "Try-on / sizing": [
        (r"\b(try on|fitting|suot|measure|true to size|fits? (?:well|small|big)|sakto)\b", 1.2),
        (r"\b(size|small|medium|large|xl|2xl|3xl)\b", 0.6),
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
        (r"\b(code|type|mine na)\b", 1.0),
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

# Ordered from most to least explicit. Group 1 is the amount.
_PRICE_PATTERNS = [
    re.compile(r"(?:₱|\bphp\b\.?)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.I),
    re.compile(r"\b([0-9][0-9,]{1,6})\s*(?:php|pesos?)\b", re.I),
    # Spoken Taglish prices: "600 lang", "190 each", "190 po yung price niya"
    re.compile(r"\b([0-9]{2,5})\s*(?:lang|only|each|per piece|po\s+(?:yung\s+)?(?:price|presyo))\b", re.I),
    re.compile(r"\b(?:price|presyo|srp|retail)\b\D{0,25}?\b([0-9]{2,5})\b", re.I),
    re.compile(r"\b(?:is|for)\s+(?:only\s+)?([0-9]{3,5})\b(?!\s*(?:pairs?|pcs|pieces))", re.I),
]
_DOLLAR_PATTERN = re.compile(r"\b([0-9]{2,5})\s*(?:dollars?|bucks)\b(?!\s+off)", re.I)
_COUNTDOWNS = {"54321", "12345"}
_COUNTDOWN_RE = re.compile(r"\b5\W{0,2}(?:4|for|four)\W{0,2}3\W{0,2}2\W{0,2}1\b", re.I)
_OFFER_PATTERN = re.compile(
    r"\b(buy\s*1\s*take\s*1|b1t1|\d+\s*%\s*off|\d+\s*dollars?\s*off|bundle|\d+\s*for\s*\d{2,5}|"
    r"if you buy\s+(?:\w+\s+){0,2}?(?:pairs?|pieces?|pcs)|free shipping|libre(?:ng)? shipping|"
    r"free gift|plus free|promo)\b",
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
            matches = [m.group(0).strip() for m in pattern.finditer(text)]
            if matches:
                score += weight * min(3, len(matches))
                hits.extend(matches[:3])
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
    """The price said in a window, as badge text.

    When several prices are mentioned ("original 195 ... today 100 each"),
    the *last* explicit one wins: in a live sale the deal price comes after
    the reference price.
    """
    text = _COUNTDOWN_RE.sub(" ", text or "")
    found: list[tuple[int, str]] = []
    for pattern in _PRICE_PATTERNS:
        for match in pattern.finditer(text):
            number = match.group(1).strip().rstrip(",")
            if not number or number.replace(",", "") in _COUNTDOWNS:
                continue
            found.append((match.start(1), f"₱{number}"))
    peso_shop = config.currency() == "₱"
    for match in _DOLLAR_PATTERN.finditer(text):
        # Speech-to-text writes "100 pesos" as "$100" / "100 dollars" in Taglish lives.
        found.append((match.start(1), f"{'₱' if peso_shop else '$'}{match.group(1)}"))
    if peso_shop:
        for match in re.finditer(r"\$\s?([0-9]{2,5})\b", text):
            found.append((match.start(1), f"₱{match.group(1)}"))
    if not found:
        return ""
    found.sort()
    return found[-1][1]


def extract_offer(text: str) -> str:
    match = _OFFER_PATTERN.search(_COUNTDOWN_RE.sub(" ", text or ""))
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


# ------------------------------------------------------- moment scoring v3 --
# Modelled on how Clips Kitty scores moments, tuned for live selling:
#
#   * every per-second signal is percentile-ranked *within this stream*, so a
#     quiet seller and a shouting one both produce usable peaks;
#   * cue categories are weighted by how rare they are in this stream (a
#     sneaker seller says "size" 120 times - that cannot make every window a
#     highlight, but the one price reveal must stand out);
#   * a "silence-to-explosion" energy jump catches reactions;
#   * windows start on a fresh sentence at the hook (product intro) and end on
#     a sentence end after the payoff (price / deal / countdown / CTA);
#   * dead air and buyer roll-call ("Ate JC confirm size 9") are penalised;
#   * near-duplicate moments are dropped by time overlap *and* by text
#     similarity (sellers repeat the same pitch many times).

PAUSE_SECONDS = 0.6
HOOK_RE = re.compile(
    r"\b(this is|this one|next|eto|ito na|ito po|meron (?:tayo|ako)|we have|i have|look at|tingnan|"
    r"ang ganda|code is|code\b|presenting|new arrival|bagong)\b",
    re.I,
)
PAYOFF_CATEGORIES = ("Price drop", "Bundle deal", "Scarcity / urgency", "Call to action", "Giveaway")
_SENTENCE_END_RE = re.compile(r"[.!?…]['\")\]]*\s*$")
_ROLLCALL_RE = re.compile(
    r"\b(confirm(?:ed)?|ate|kuya|sis|size\s*\d+(?:\.5)?|size\s+(?:six|seven|eight|nine|ten|eleven|twelve))\b",
    re.I,
)
_WORD_RE = re.compile(r"[a-z0-9']+")


def _pct_rank(values) -> np.ndarray:
    """Percentile rank 0..1 within the stream; an all-zero signal stays 0."""
    array = np.asarray(values, dtype=np.float32)
    if not array.size or float(array.max()) <= 1e-9:
        return np.zeros_like(array)
    order = array.argsort(kind="stable")
    ranks = np.empty_like(array)
    ranks[order] = np.arange(array.size, dtype=np.float32)
    # ties share the mean rank so long flat stretches do not look like peaks
    _, inverse, counts = np.unique(array, return_inverse=True, return_counts=True)
    sums = np.bincount(inverse, weights=ranks)
    ranks = (sums / counts)[inverse]
    out = ranks / max(1, array.size - 1)
    out[array <= 1e-9] = 0.0
    return out.astype(np.float32)


def _category_idf(segment_cues: list[dict]) -> dict[str, float]:
    """Rarer cue categories in this stream weigh more (bounded idf)."""
    total = max(1, len(segment_cues))
    counts: dict[str, int] = {}
    for item in segment_cues:
        for category in item["cues"]:
            counts[category] = counts.get(category, 0) + 1
    idf = {}
    for category, count in counts.items():
        idf[category] = float(np.clip(np.log((total + 1) / (count + 1)) / np.log(8.0), 0.25, 1.6))
    return idf


def _weighted_cue_score(cues: dict[str, dict], idf: dict[str, float]) -> float:
    return sum(item.get("score", 0.0) * idf.get(category, 1.0) for category, item in cues.items())


def _energy_jump(rms: list[float], length: int) -> np.ndarray:
    """Silence-to-explosion: loudness now versus the few seconds before."""
    values = np.asarray(_fit(list(rms or []), length), dtype=np.float32)
    jump = np.zeros(length, dtype=np.float32)
    if not values.size or float(values.max()) <= 1e-9:
        return jump
    for second in range(8, length - 1):
        before = float(np.median(values[second - 8:second - 1]))
        now = float(values[second:second + 2].mean())
        jump[second] = max(0.0, now - before)
    return jump


def _is_sentence_end(text: str) -> bool:
    return bool(_SENTENCE_END_RE.search(str(text or "").strip()))


def _boundary_flags(segments: list[dict]) -> tuple[list[bool], list[bool]]:
    """Which segments may open a clip (fresh sentence) or close one."""
    starts, ends = [], []
    for index, segment in enumerate(segments):
        prev = segments[index - 1] if index else None
        nxt = segments[index + 1] if index + 1 < len(segments) else None
        gap_before = float(segment["start"]) - float(prev["end"]) if prev else 99.0
        gap_after = float(nxt["start"]) - float(segment["end"]) if nxt else 99.0
        starts.append(prev is None or gap_before >= PAUSE_SECONDS or _is_sentence_end(prev.get("text", "")))
        ends.append(nxt is None or gap_after >= PAUSE_SECONDS or _is_sentence_end(segment.get("text", "")))
    return starts, ends


def _fit_window(
    peak: float,
    segments: list[dict],
    flags: tuple[list[bool], list[bool]],
    seg_cues: list[dict],
    *,
    minimum: float,
    maximum: float,
    target: float,
    duration: float,
) -> tuple[float, float] | None:
    """Sentence-aligned window around a peak: hook first, payoff last."""
    can_start, can_end = flags
    count = len(segments)
    # --- start: a fresh sentence shortly before the peak; prefer a hook ----
    lo, hi = peak - 0.7 * target, peak + 1.0
    options = [i for i in range(count) if can_start[i] and lo <= float(segments[i]["start"]) <= hi]
    if not options:
        before = [i for i in range(count) if can_start[i] and float(segments[i]["start"]) <= peak]
        options = before[-1:] or [0]
    hooks = [i for i in options if HOOK_RE.search(str(segments[i].get("text", "")))]
    ideal = peak - 0.3 * target
    pool = hooks or options
    first = min(pool, key=lambda i: abs(float(segments[i]["start"]) - ideal))
    start = float(segments[first]["start"])

    # --- end: a sentence end near the target length; reward a payoff -------
    best_index, best_value = None, -1e9
    for i in range(first, count):
        end = float(segments[i]["end"])
        length = end - start
        if length > maximum:
            break
        if length < minimum or not can_end[i]:
            continue
        value = -abs(length - target) / max(1.0, target)
        # the clip should close on (or just after) the deal / countdown / CTA
        if any(c in seg_cues[i]["cues"] for c in PAYOFF_CATEGORIES):
            value += 0.6
        elif i > 0 and any(c in seg_cues[i - 1]["cues"] for c in PAYOFF_CATEGORIES):
            value += 0.35
        if value > best_value:
            best_index, best_value = i, value
    if best_index is None:
        # no clean sentence end in range: fall back to the clock
        end = min(duration, start + target)
        if end - start < minimum:
            return None
        return round(max(0.0, start - 0.15), 3), round(end, 3)
    end = float(segments[best_index]["end"])
    nxt = segments[best_index + 1]["start"] if best_index + 1 < count else duration
    # a breath of air at each end, never into the next sentence
    return round(max(0.0, start - 0.15), 3), round(min(float(nxt), end + 0.35, duration), 3)


def _speech_stats(segments: list[dict], start: float, end: float) -> tuple[float, float]:
    """(speech coverage 0..1, longest silent gap in seconds) for a window."""
    inside = _segments_for_range(segments, start, end)
    if not inside:
        return 0.0, end - start
    spoken = sum(min(end, float(s["end"])) - max(start, float(s["start"])) for s in inside)
    longest = max(0.0, float(inside[0]["start"]) - start)
    for a, b in zip(inside, inside[1:]):
        longest = max(longest, float(b["start"]) - float(a["end"]))
    longest = max(longest, end - float(inside[-1]["end"]))
    return max(0.0, min(1.0, spoken / max(1.0, end - start))), longest


def _rollcall_ratio(segments: list[dict], start: float, end: float, seg_cues: list[dict],
                    index_of: dict[int, int]) -> float:
    """Share of the window that is buyer roll-call with nothing being sold."""
    inside = _segments_for_range(segments, start, end)
    if not inside:
        return 0.0
    filler = 0
    for segment in inside:
        cues = seg_cues[index_of[id(segment)]]["cues"]
        selling = any(c in cues for c in ("Price drop", "Bundle deal", "Product demonstration", "Giveaway"))
        if _ROLLCALL_RE.search(str(segment.get("text", ""))) and not selling:
            filler += 1
    return filler / len(inside)


def _similar(a: str, b: str) -> float:
    """Word-set similarity (fast, order-insensitive) for duplicate pitches."""
    wa, wb = set(_WORD_RE.findall(a.lower())), set(_WORD_RE.findall(b.lower()))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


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
    category_bias: dict[str, float] | None = None,
    language: str = "English",
) -> list[dict]:
    """Find scored, sentence-aligned live-selling clips. Pure function."""
    settings = config.load_settings()
    minimum, maximum, target_length = config.clip_limits()
    max_candidates = int(max_candidates or settings.get("max_candidates", 40) or 40)
    quality_bar = config.quality_bar() if quality_bar is None else float(quality_bar)
    products = list(products or [])
    category_bias = category_bias or {}
    # copies: the caller's transcript dicts are never modified
    segments = sorted(
        (dict(s) for s in segments if str(s.get("text", "")).strip()),
        key=lambda s: float(s.get("start", 0.0)),
    )
    if not segments:
        return []
    for segment in segments:
        segment["start"] = float(segment.get("start", 0.0))
        segment["end"] = max(segment["start"] + 0.05, float(segment.get("end", 0.0)))

    duration = max(float(duration or 0.0), max(s["end"] for s in segments))
    length = int(max(1, round(duration + 0.999)))
    # what this live sells ("shoes"), for titles like "Court shoes · ₱190"
    noun = copy_service.item_noun(" ".join(str(s.get("text", "")) for s in segments))

    signals = signals or {}
    audio_raw = _fit(list((signals.get("audio") or {}).get("score") or []), length)
    visual_raw = _fit(list((signals.get("visual") or {}).get("score") or []), length)
    chat_raw = _fit(list((chat or {}).get("score") or []), length)
    jump_raw = _energy_jump((signals.get("audio") or {}).get("rms") or [], length)

    # --- text: rarity-weighted cues spread over each segment's seconds -------
    _, seg_cues = _cue_timeline(segments, length)
    idf = _category_idf(seg_cues)
    text_raw = np.zeros(length, dtype=np.float32)
    for item in seg_cues:
        weighted = _weighted_cue_score(item["cues"], idf)
        item["weighted"] = weighted
        if weighted <= 0:
            continue
        segment = segments[item["index"]]
        lo = max(0, int(segment["start"]))
        hi = min(length, max(lo + 1, int(np.ceil(segment["end"]))))
        text_raw[lo:hi] += weighted / max(1, hi - lo)
    product_raw = np.asarray(_product_timeline(segments, products, length), dtype=np.float32)

    text = _pct_rank(_moving_average(text_raw.tolist(), window=3))
    audio = _pct_rank(audio_raw)
    visual = _pct_rank(visual_raw)
    chat_pct = _pct_rank(chat_raw)
    jump = _pct_rank(jump_raw)

    # Live selling is talk-led: the transcript carries most of the weight.
    # Chat replay, like Clips Kitty's audience data, is a small capped bonus
    # on top, so a stream without chat is not penalised.
    weights = {"text": 0.50, "audio": 0.24, "visual": 0.14, "jump": 0.12}
    if not visual.any():
        weights["text"] += weights.pop("visual")
    channels = {"text": text, "audio": audio, "visual": visual, "jump": jump}
    fused = sum(weights[name] * channels[name] for name in weights)
    smooth = _moving_average(np.asarray(fused).tolist(), window=5)

    # --- candidate peaks: fused, per-modality and strongest text lines -------
    spacing = max(6, int(target_length // 3))
    peaks = _peak_indices(smooth, min_distance=spacing, limit=240)
    for curve in (text, audio, jump):
        peaks += _peak_indices(curve, min_distance=spacing * 2, limit=40)
    for item in sorted(seg_cues, key=lambda value: -value.get("weighted", 0.0))[:60]:
        peaks.append(int(segments[item["index"]]["start"]))
    seen: list[int] = []
    for peak in peaks:
        if all(abs(peak - existing) >= max(4, int(target_length // 4)) for existing in seen):
            seen.append(peak)

    flags = _boundary_flags(segments)
    index_of = {id(segment): index for index, segment in enumerate(segments)}

    def top_third(values: np.ndarray, lo: int, hi: int) -> float:
        window = values[lo:hi]
        if not window.size:
            return 0.0
        k = max(1, window.size // 3)
        return float(np.sort(window)[-k:].mean())

    scored: list[dict] = []
    tried: set[tuple[float, float]] = set()
    for peak in seen:
        window = _fit_window(
            float(peak), segments, flags, seg_cues,
            minimum=minimum, maximum=maximum, target=target_length, duration=duration,
        )
        if window is None or window in tried:
            continue
        tried.add(window)
        start, end = window
        if end - start < minimum - 0.01 or end > duration + 0.5:
            continue
        clip_text = _text_for_range(segments, start, end)
        if not clip_text:
            continue

        lo, hi = max(0, int(start)), min(length, int(np.ceil(end)))
        parts = {
            "text": top_third(text, lo, hi),
            "audio": top_third(audio, lo, hi),
            "visual": top_third(visual, lo, hi),
            "jump": float(jump[lo:hi].max()) if hi > lo else 0.0,
            "chat": top_third(chat_pct, lo, hi),
        }
        # Signals make up to 80 points; the live-selling structure (story arc,
        # deal, product, audience, learned taste) adds up to ~20, so only a
        # moment that is loud, on-topic AND well-built reaches the 90s.
        base = 80.0 * sum(weights[name] * parts[name] for name in weights)
        audience = 6.0 * parts["chat"]

        cues = detect_cues(clip_text)
        weighted = {c: v["score"] * idf.get(c, 1.0) for c, v in cues.items()}
        category = max(weighted.items(), key=lambda kv: kv[1])[0] if weighted else "Product demonstration"
        matches = match_products(clip_text, products, start, end)
        product = matches[0]["product"] if matches else None
        product_name = str(getattr(product, "name", "") or "") if product else ""
        # The product list's price is the listing price (what the law says a
        # shown price must match); the spoken price is only a fallback.
        price = str(getattr(product, "price_text", "") or "").strip() if product is not None else ""
        if not price:
            price = extract_price(clip_text)
        offer = extract_offer(clip_text)

        # --- live-selling story: hook early, payoff later -----------------
        inside = _segments_for_range(segments, start, end)
        cut = start + 0.4 * (end - start)
        hook_early = any(HOOK_RE.search(str(s.get("text", ""))) for s in inside if s["start"] <= cut)
        payoff_late = any(
            any(c in seg_cues[index_of[id(s)]]["cues"] for c in PAYOFF_CATEGORIES)
            for s in inside if s["start"] >= start + 0.25 * (end - start)
        )
        arc = 6.0 if (hook_early and payoff_late) else 2.0 if payoff_late else 0.0
        deal = (3.0 if price else 0.0) + (2.0 if offer else 0.0)
        spoken = "" if product is not None else copy_service.spoken_code(clip_text)
        product_bonus = 3.0 if product is not None else 1.5 if spoken else 0.0
        # a complete pitch (what it is + price + sizes or how to order) stands on its own
        says_sizes = bool(re.search(r"\bsizes?\b", clip_text, re.I))
        says_order = bool(re.search(r"\b(mine|comment|checkout|basket|cart|order|reserve)\b", clip_text, re.I))
        pitch = 4.0 if (product is not None or spoken) and price and (says_sizes or says_order) else 0.0
        learned = float(np.clip(category_bias.get(category, 0.0), -6.0, 6.0))

        coverage, longest_gap = _speech_stats(segments, start, end)
        dead_air = min(12.0, 20.0 * max(0.0, 0.62 - coverage) + 1.5 * max(0.0, longest_gap - 3.0))
        rollcall = _rollcall_ratio(segments, start, end, seg_cues, index_of)
        filler = 16.0 * max(0.0, rollcall - 0.3) / 0.7
        # "5-4-3-2-1 ... confirm" countdowns only make sense to people who were in the live
        countdowns = len(_COUNTDOWN_RE.findall(clip_text)) + clip_text.count("54321")
        filler += min(8.0, 3.0 * countdowns) if not offer else 0.0

        score = base + audience + arc + deal + product_bonus + pitch + learned - dead_air - filler
        score = round(max(0.0, min(100.0, score)), 1)
        scored.append({
            "start": start, "end": end, "score": score, "text": clip_text, "cues": cues,
            "category": category, "product": product, "product_name": product_name, "spoken": spoken,
            "pitch": pitch,
            "price": price, "offer": offer, "parts": parts, "arc": arc, "deal": deal,
            "learned": learned, "dead_air": dead_air, "filler": filler, "coverage": coverage,
        })

    # --- best first; drop overlaps and repeated pitches ---------------------
    scored.sort(key=lambda item: -item["score"])
    accepted: list[dict] = []
    kept: list[dict] = []
    for item in scored:
        if item["score"] < quality_bar:
            break
        start, end = item["start"], item["end"]
        if any(
            min(end, other["end"]) - max(start, other["start"])
            > 0.2 * min(end - start, other["end"] - other["start"])
            for other in kept
        ):
            continue
        # word-set overlap: the same pitch repeated a minute later
        if any(_similar(item["text"], other["text"]) > 0.45 for other in kept):
            continue
        kept.append(item)

        category = item["category"]
        product_name = item["product_name"]
        product = item["product"]
        price, offer, cues, parts = item["price"], item["offer"], item["cues"], item["parts"]
        cta = platform_service.category_cta(
            category, platform_service.pack_key(platform), CATEGORY_CTA.get(category, "Comment MINE to reserve yours"))
        breakdown = {
            "peak": round(item["score"] / 100.0, 3),
            "cues": round(parts["text"], 3),
            "audio": round(parts["audio"], 3),
            "visual": round(parts["visual"], 3),
            "energy_jump": round(parts["jump"], 3),
            "chat": round(parts["chat"], 3),
            "story_arc": item["arc"],
            "deal": item["deal"],
            "learned": item["learned"],
            "dead_air_penalty": round(item["dead_air"], 1),
            "rollcall_penalty": round(item["filler"], 1),
            "speech_coverage": round(item["coverage"], 2),
            "product": bool(product is not None),
            "category": category,
            "cue_hits": {key: value.get("hits", [])[:4] for key, value in cues.items()},
            "complete_pitch": item["pitch"],
        }
        copy = copy_service.build(item["text"], category, cta, product_name=product_name or item["spoken"],
                                  price=price, noun=noun, offer=offer, language=language)
        accepted.append(
            {
                "start_time": round(start, 3),
                "end_time": round(end, 3),
                "category": category,
                "title": copy["title"],
                "hook": copy["hook"],
                "caption": copy["caption"],
                "_key": (product_name or item["spoken"]).lower(),
                "cta": cta,
                "hashtags": _hashtags(product_name, category, platform),
                "transcript_evidence": item["text"][:600],
                "explanation": (
                    f"Live-selling {category.lower()} moment. "
                    f"Talk {int(parts['text'] * 100)}%, audio {int(parts['audio'] * 100)}%, "
                    f"visual {int(parts['visual'] * 100)}%, chat {int(parts['chat'] * 100)}% "
                    "(ranked within this stream)."
                    + (" Hook then payoff." if item["arc"] >= 6 else "")
                    + (f" Price {price}." if price else "")
                    + (f" Offer: {offer}." if offer else "")
                    + (f" Product: {product_name}." if product_name else "")
                ),
                "score": item["score"],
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
        if len(accepted) >= max_candidates:
            break

    # variety: the 2nd clip of the same product loses a little, the 3rd+ more,
    # so the top of the list covers more of what was sold
    counts: dict[str, int] = {}
    for item in accepted:
        key = item.pop("_key", "")
        if not key:
            continue
        seen = counts.get(key, 0)
        repeat = 0.0 if seen == 0 else 3.0 if seen == 1 else 8.0
        if repeat:
            item["score"] = round(max(0.0, item["score"] - repeat), 1)
            item["score_breakdown"]["repeat_penalty"] = repeat
        counts[key] = seen + 1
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
