"""Mine Board (who claimed what) and Live Recap (how the live went).

Both read what the app already has: the transcript, the product list, the
chat replay and the analysis. Nothing is guessed silently: every claim keeps
the line it came from, so the seller can check it in one glance.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass

from app.services import livesell_service

# ------------------------------------------------------------- Mine Board ---

_NUM_WORDS = {"six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11",
              "twelve": "12", "five": "5", "four": "4"}
_HONORIFIC = r"(?i:ate|ati|at|kuya|kuys|sis|ma'?am|miss|sir|madam)"
_NAME = r"([A-Z][A-Za-z'’.-]+(?:\s+[A-Z][A-Za-z'’.-]+)?)"
_BUYER_RES = [
    re.compile(rf"\b{_HONORIFIC}\.?,?\s+{_NAME}"),                       # "Ate JC", "At Elisha"
    re.compile(rf"\b{_NAME},?\s+(?i:confirm|mined|kuha|sayo)"),           # "Loella, confirm"
    re.compile(rf"\b{_HONORIFIC}\s+([a-z][a-z-]{{2,}}),?\s+(?i:confirm)"),  # "Ati edit confirm"
    re.compile(rf"\b(?i:confirm(?:ed)?)\s+(?i:na\s+)?(?i:po\s+)?(?i:kay\s+|for\s+|ka,?\s+(?:{_HONORIFIC},?\s+(?i:and\s+)?)?)?{_NAME}"),
]
_NOT_NAMES = {
    "confirm", "confirmed", "okay", "ok", "size", "thank", "thanks", "code", "next", "guys", "wait",
    "tapos", "yes", "yeah", "sana", "and", "then", "for", "po", "na", "ito", "yung", "meron", "ay",
    "so", "the", "this", "that", "men", "mens", "women", "womens", "brown", "black", "white", "all",
    "storm", "active", "court", "base", "power", "elite", "again", "four", "five", "six", "seven",
    "eight", "nine", "ten", "eleven", "twelve", "pas", "paskry", "shout", "out", "ulit",
    "siya", "pa", "natin", "mo", "ko", "ka", "kay", "lang", "sayo", "mine", "sold", "atin", "a",
    "ate", "ati", "at", "kuya", "kuys", "sis", "maam", "ma'am", "miss", "sir", "madam", "um", "or", "yun",
    "ay", "oh", "hi", "hello", "salamat", "meron", "wala", "naman", "din", "rin", "e", "in",
}
_SIZE_RES = [
    re.compile(r"\bsize\s*(\d{1,2}(?:\.5)?|six|seven|eight|nine|ten|eleven|twelve)\b", re.I),
    re.compile(r"\b(\d{1,2}(?:\.5)?)\s*(?:mens|men's|men|womens|women's|women|us|uk)\b", re.I),
    re.compile(r"\bfor\s+(\d{1,2}\.5|\d{1,2})\b", re.I),
    re.compile(r"(?<![\d.₱$])(\d{1,2}\.5)(?![\d])"),  # a bare half size: "At Eleya, 9.5. Confirm."
]
_GENDER_RE = re.compile(r"\b(men'?s?|women'?s?)\b", re.I)
_CONFIRM_RE = re.compile(r"\b(confirm(?:ed)?|mined|sold\s+(?:na\s+)?(?:kay|to))\b", re.I)
_CODE_RE = re.compile(r"\bcode(?:\s+is)?\s+([A-Za-z][\w-]+)|\b([A-Za-z][\w-]+)\s+is\s+the\s+code\b", re.I)
_COLOR_RE = re.compile(r"\b(all[- ]white|white|black|brown|gray|grey|blue|red|pink|green|beige|cream|navy)\b", re.I)
_CHAT_MINE_RE = re.compile(r"\bmine\b", re.I)


@dataclass
class Claim:
    time: float
    buyer: str
    item: str
    size: str
    price: str
    source: str  # "voice" | "chat"
    evidence: str
    confidence: str  # "high" | "check"
    key: str = ""  # fixed at creation, so renaming the buyer keeps the saved status

    def __post_init__(self) -> None:
        if not self.key:
            self.key = f"{int(self.time)}|{self.buyer.lower()}"


def _clean_name(raw: str) -> str:
    words = [w for w in re.split(r"\s+", raw.strip(" ,.?!")) if w]
    words = [re.sub(r"^e-", "", w, flags=re.I) for w in words]
    words = [w for w in words if w.lower().strip(".,'’") not in _NOT_NAMES]
    name = " ".join(words[:2]).strip(" ,.")
    name = name[:1].upper() + name[1:]
    return name if len(name) >= 2 else ""


def find_buyer(text: str) -> str:
    for pattern in _BUYER_RES:
        for match in pattern.finditer(text):
            name = _clean_name(match.group(1))
            if name:
                return name
    return ""


def find_size(text: str) -> str:
    for pattern in _SIZE_RES:
        match = pattern.search(text)
        if match:
            value = _NUM_WORDS.get(match.group(1).lower(), match.group(1))
            try:
                if not 3 <= float(value) <= 15:
                    continue
            except ValueError:
                continue
            gender = _GENDER_RE.search(text)
            if gender:
                value += " " + ("women's" if gender.group(1).lower().startswith("w") else "men's")
            return value
    return ""


def _context_item(segments: list[dict], index: int, products: list, seconds: float = 180.0) -> str:
    """The product being sold around this moment: catalog match, else 'code X', else colour."""
    t = float(segments[index]["start"])
    window = [s for s in segments[max(0, index - 40): index + 2] if t - float(s["start"]) <= seconds]
    text_near = " ".join(str(s.get("text", "")) for s in window[-3:])
    text_all = " ".join(str(s.get("text", "")) for s in window)
    if products:
        matches = livesell_service.match_products(text_near, products, t - 5, t + 5) or \
            livesell_service.match_products(text_all, products, t - seconds, t + 5)
        if matches:
            return matches[0]["product"].name
    codes = [m.group(1) or m.group(2) for m in _CODE_RE.finditer(text_all)]
    codes = [c for c in codes if c.lower() not in {"is", "the", "for", "ko", "ng", "na"}]
    color = _COLOR_RE.search(text_near)
    item = f"Code {codes[-1].title()}" if codes else ""
    if color and color.group(1).lower() not in item.lower():
        item = (item + " " if item else "") + color.group(1).title()
    return item


def _context_price(segments: list[dict], index: int, products: list, item: str) -> str:
    for product in products or []:
        if product.name == item and product.price_text:
            return product.price_text
    t = float(segments[index]["start"])
    for segment in reversed(segments[max(0, index - 60): index + 1]):
        if t - float(segment["start"]) > 240:
            break
        price = livesell_service.extract_price(str(segment.get("text", "")))
        if price:
            return price
    return ""


def extract_claims(segments: list[dict], products: list | None = None,
                   chat_messages: list[dict] | None = None) -> list[Claim]:
    """Every 'confirm' the seller says, turned into buyer / item / size / price."""
    products = list(products or [])
    claims: list[Claim] = []
    for index, segment in enumerate(segments):
        text = str(segment.get("text", ""))
        if not _CONFIRM_RE.search(text):
            continue
        prev_text = str(segments[index - 1].get("text", "")) if index else ""
        next_text = str(segments[index + 1].get("text", "")) if index + 1 < len(segments) else ""
        near_prev = index and float(segment["start"]) - float(segments[index - 1]["end"]) < 4
        buyer = find_buyer(text) or (find_buyer(prev_text) if near_prev else "")
        size = find_size(text) or (find_size(prev_text) if near_prev else "") or find_size(next_text)
        if not buyer and not size:
            continue  # a bare "Confirm." carries nothing to record
        item = _context_item(segments, index, products)
        claims.append(Claim(
            time=round(float(segment["start"]), 1),
            buyer=buyer or "?",
            item=item,
            size=size,
            price=_context_price(segments, index, products, item),
            source="voice",
            evidence=" ".join(x for x in (prev_text if near_prev else "", text) if x).strip()[:160],
            confidence="high" if buyer and size else "check",
        ))
    for message in chat_messages or []:
        body = str(message.get("text", ""))
        if not _CHAT_MINE_RE.search(body):
            continue
        claims.append(Claim(
            time=round(float(message.get("time") or 0.0), 1),
            buyer=str(message.get("user") or "?")[:60],
            item="", size=find_size(body), price="", source="chat",
            evidence=body[:160], confidence="check",
        ))
    claims.sort(key=lambda c: c.time)
    return _dedupe(claims)


def _dedupe(claims: list[Claim]) -> list[Claim]:
    """The seller often repeats a confirmation ('Ate JC, size 7... JC, confirm size 7')."""
    out: list[Claim] = []
    for claim in claims:
        dup = next((c for c in reversed(out[-6:]) if c.time >= claim.time - 25 and
                    (claim.buyer == "?" or c.buyer.lower() == claim.buyer.lower()) and
                    (not claim.size or not c.size or c.size.split()[0] == claim.size.split()[0])), None)
        if dup:
            if dup.buyer == "?" and claim.buyer != "?":
                dup.buyer = claim.buyer
            dup.size = dup.size or claim.size
            dup.confidence = "high" if dup.buyer != "?" and dup.size else dup.confidence
            continue
        out.append(claim)
    return out


def claims_csv(claims: list[Claim], statuses: dict) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["time", "buyer", "item", "size", "price", "status", "source", "heard"])
    for c in claims:
        minutes, seconds = divmod(int(c.time), 60)
        writer.writerow([f"{minutes}:{seconds:02d}", c.buyer, c.item, c.size, c.price,
                         statuses.get(c.key, "unpaid"), c.source, c.evidence])
    return buffer.getvalue()


def buyer_messages(claims: list[Claim], shop: str = "", payment: str = "") -> list[dict]:
    """One ready-to-send order summary per buyer (Taglish, copy into Messenger)."""
    by_buyer: dict[str, list[Claim]] = {}
    for c in claims:
        if c.buyer != "?":
            by_buyer.setdefault(c.buyer, []).append(c)
    out = []
    for buyer, items in by_buyer.items():
        lines = []
        total = 0.0
        for c in items:
            label = " ".join(x for x in (c.item, f"size {c.size}" if c.size else "") if x) or "item"
            lines.append(f"- {label}" + (f" {c.price}" if c.price else ""))
            number = re.sub(r"[^\d.]", "", c.price or "")
            total += float(number) if number and number.count(".") <= 1 and c.price.startswith("₱") else 0
        text = f"Hi {buyer}! Salamat sa mine{(' sa ' + shop) if shop else ''} 💛\nConfirmed order:\n" + \
            "\n".join(lines)
        if total:
            text += f"\nTotal: ₱{total:,.0f}"
        text += "\n" + (payment or "Pa-send po ng proof of payment para ma-reserve. Salamat!")
        out.append({"buyer": buyer, "count": len(items), "text": text})
    return out


def as_dicts(claims: list[Claim]) -> list[dict]:
    return [asdict(c) for c in claims]


# ------------------------------------------------------------- Live Recap ---


def live_recap(segments: list[dict], duration: float, products: list, claims: list[Claim],
               signals: dict | None, clips: list) -> dict:
    """How the live went, and what to try next time."""
    duration = max(1.0, float(duration or 0.0) or max((float(s["end"]) for s in segments), default=1.0))
    minutes = duration / 60.0
    text_all = " ".join(str(s.get("text", "")) for s in segments)

    # products shown: catalog matches, else the "code X" names the seller used
    shown: list[dict] = []
    if products:
        for product in products:
            times = [float(s["start"]) for s in segments
                     if livesell_service.match_products(str(s.get("text", "")), [product], s["start"], s["end"])]
            if times:
                shown.append({"name": product.name, "first": min(times), "mentions": len(times),
                              "price": product.price_text})
    else:
        codes = Counter()
        first: dict[str, float] = {}
        for s in segments:
            for m in _CODE_RE.finditer(str(s.get("text", ""))):
                code = (m.group(1) or m.group(2) or "").title()
                if len(code) >= 3 and code.lower() not in _NOT_NAMES - {"court", "active", "storm", "base",
                                                                         "power", "elite", "brown", "black"}:
                    codes[code] += 1
                    first.setdefault(code, float(s["start"]))
        shown = [{"name": f"Code {c}", "first": first[c], "mentions": n, "price": ""}
                 for c, n in codes.most_common(12) if n >= 2]
    shown.sort(key=lambda x: x["first"])

    prices = []
    for s in segments:
        price = livesell_service.extract_price(str(s.get("text", "")))
        if price:
            prices.append({"time": float(s["start"]), "price": price})

    sizes = Counter(c.size.split()[0] for c in claims if c.size)
    spoken = sum(min(duration, float(s["end"])) - float(s["start"]) for s in segments)
    talk_ratio = max(0.0, min(1.0, spoken / duration))
    cta_count = len(re.findall(r"\b(mine|comment|checkout|basket|cart|add to cart|order)\b", text_all, re.I))
    confirm_seconds = sum(float(s["end"]) - float(s["start"]) for s in segments
                          if _CONFIRM_RE.search(str(s.get("text", ""))))

    tips = []
    if prices and minutes / max(1, len(prices)) > 6:
        tips.append(f"You said a price about every {minutes / len(prices):.0f} minutes. Say it every time a new "
                    "item comes up: price moments make your best clips and viewers who join late need it.")
    elif not prices:
        tips.append("No prices were heard. Say the price out loud for each item; it's what makes clips sell.")
    if talk_ratio < 0.55:
        tips.append(f"About {100 - talk_ratio * 100:.0f}% of the live was quiet. Keep talking while you look for "
                    "sizes: describe the item, repeat the price, read comments.")
    if minutes and cta_count / minutes < 0.3:
        tips.append("Ask for the order more often (\"comment MINE + size\", \"tap the basket\"): about once every "
                    "3 minutes keeps buyers moving.")
    if claims and len(claims) >= 10 and confirm_seconds / max(1.0, spoken) > 0.12:
        tips.append("A lot of air time went to confirming buyers one by one. Try confirming in batches every few "
                    "items so the show keeps moving; the Mine Board keeps the list for you.")
    if len(shown) >= 2:
        gaps = [b["first"] - a["first"] for a, b in zip(shown, shown[1:])]
        long_item = max(gaps)
        if long_item > 15 * 60:
            tips.append(f"One item ran for {long_item / 60:.0f} minutes. Viewers scroll away from long "
                        "stretches; rotate items every 5-10 minutes.")
    energy_note = ""
    audio = (signals or {}).get("audio") or {}
    rms = audio.get("score") or []
    if rms and len(rms) > 600:
        third = len(rms) // 3
        start, end = sum(rms[:third]) / third, sum(rms[-third:]) / third
        if start > 0 and end < start * 0.7:
            energy_note = "Your energy dropped in the last third of the live."
            tips.append("Your voice energy dropped in the last third. Save a giveaway or flash price for the end "
                        "to finish strong.")

    best = sorted([c for c in clips if c.score], key=lambda c: -c.score)[:5]
    return {
        "minutes": round(minutes, 1),
        "products": shown,
        "prices": prices,
        "claims": len(claims),
        "buyers": len({c.buyer.lower() for c in claims if c.buyer != "?"}),
        "top_sizes": sizes.most_common(6),
        "talk_ratio": round(talk_ratio, 2),
        "cta_per_10min": round(cta_count / max(0.1, minutes) * 10, 1),
        "prices_per_10min": round(len(prices) / max(0.1, minutes) * 10, 1),
        "best": best,
        "tips": tips[:5],
        "energy_note": energy_note,
    }
