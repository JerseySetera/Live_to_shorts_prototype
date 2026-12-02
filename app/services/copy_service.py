"""Sales copy from what was actually said: title, on-video hook and caption.

Every fact comes from the clip's own words (or the product list): product
code, price, the "original" price, discount, bundle, sizes, stock left and
freebies. Nothing is invented. The copy reads like an online shop listing:
product first, then the price, then why to buy now.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
        "ten": 10, "eleven": 11, "twelve": 12, "isa": 1, "dalawa": 2, "tatlo": 3, "apat": 4, "lima": 5}
_NUMWORD = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|isa|dalawa|tatlo|apat|lima)"

_NOUNS = {
    "shoes": "shoes", "shoe": "shoes", "sneakers": "sneakers", "sneaker": "sneakers", "sandals": "sandals",
    "slippers": "slippers", "heels": "heels", "boots": "boots", "bag": "bag", "bags": "bags",
    "dress": "dress", "dresses": "dresses", "shirt": "shirt", "shirts": "shirts", "tee": "tee",
    "pants": "pants", "jeans": "jeans", "shorts": "shorts", "hoodie": "hoodie", "jacket": "jacket",
    "lipstick": "lipstick", "serum": "serum", "cream": "cream", "perfume": "perfume", "watch": "watch",
    "earrings": "earrings", "necklace": "necklace", "bracelet": "bracelet", "cap": "cap", "set": "set",
    "polo": "polo", "blouse": "blouse", "skirt": "skirt", "wallet": "wallet", "tumbler": "tumbler",
}
_CODE_RE = re.compile(r"\bcode(?:\s+is|\s+ko(?:\s+dito)?|\s+natin)?\s+([A-Za-z][\w'-]{2,})"
                      r"|\b([A-Za-z][\w'-]{2,})\s+is\s+the\s+code\b"
                      r"|\b(?:this is called|it'?s called|tawag dito(?: ay)?)\s+([A-Za-z][\w'-]{2,})", re.I)
_CODE_STOP = {"the", "for", "this", "that", "ang", "natin", "dito", "and", "yung", "niya", "is", "ko", "po",
              "men's", "mens", "women's", "womens", "kids", "unisex", "size", "sizes", "one", "it's", "all"}
_COLORS = ("all white", "all-white", "white", "black", "brown", "beige", "cream", "gray", "grey", "navy",
           "blue", "red", "pink", "green", "yellow", "orange", "purple", "maroon", "nude", "tan")
_DISCOUNT_RE = re.compile(r"\b(?:up to\s+)?(\d{1,2}(?:\s*(?:to|-)\s*\d{1,2})?)\s*%\s*(?:off|discount|of discount)?", re.I)
_BUNDLE_RE = re.compile(rf"\b(?:if you (?:buy|get|take)|buy|bili(?:hin)?|kuha(?:in)?)\s+{_NUMWORD}\s*"
                        r"(pairs?|pieces?|pcs|items?|sets?|bottles?)", re.I)
_BXTY_RE = re.compile(r"\b(?:buy\s*1\s*take\s*1|b1t1)\b", re.I)
_WAS_RE = re.compile(r"\b(?:original(?:ly)?|retail|srp|dati|regular(?:ly)?)\b\D{0,20}?(?:₱\s*)?(\d{2,5})\b", re.I)
_STOCK_RE = re.compile(rf"\b(?:last|only|natitirang|isa na lang|(?:i have|meron (?:pa )?(?:ako|tayo)))\s+{_NUMWORD}"
                       r"\s*(?:left|na lang|pairs?|pieces?|pcs)?\b|\b{_NUMWORD}\s+(?:left|na lang|remaining)\b"
                       .replace("{_NUMWORD}", _NUMWORD), re.I)
_FREE_RE = re.compile(r"\b(?:free|libre(?:ng)?|plus|with)\s+(?:a\s+)?((?:paper\s+)?bag|box|shipping|gift|"
                      r"socks|pouch|keychain|sample|dust\s?bag)\b|\b(paper\s+bag)s?\s+(?:with it|kasama|po siyang kasama)",
                      re.I)
_SIZE_RE = re.compile(r"\b(?:size|sizes|sz)\s*((?:\d{1,2}(?:\.5)?)(?:\s*(?:,|and|to|-|hanggang)\s*\d{1,2}(?:\.5)?)*)",
                      re.I)
_SIZE_LIST_RE = re.compile(r"\b(\d{1,2}(?:\.5)?)\b")
_LETTER_SIZE_RE = re.compile(r"\b(XS|S|M|L|XL|XXL|small|medium|large|free ?size)\b")
_GENDER_RE = re.compile(r"\b(men'?s|women'?s|unisex|kids?)\b", re.I)
_TAGALOG_HINT = re.compile(r"\b(po|lang|ang|ng|yung|natin|tayo|mga|ito|eto|kayo|niyo|na)\b", re.I)


@dataclass
class Facts:
    product: str = ""          # catalog name, or the code the seller used ("Court")
    noun: str = ""             # what it is ("sneakers")
    color: str = ""
    price: str = ""            # "₱190"
    was: str = ""              # "₱195" (only when higher than price)
    discount: str = ""         # "65% off"
    bundle: str = ""           # "6 pairs"
    stock: int = 0             # pieces left, when said
    sizes: str = ""            # "6-10"
    gender: str = ""           # "women's"
    freebie: str = ""          # "free paper bag"
    extras: list[str] = field(default_factory=list)


def _num(token: str) -> int:
    token = token.lower()
    return int(token) if token.isdigit() else _NUM.get(token, 0)


def _peso(value: str) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", value or "") or 0)
    except ValueError:
        return 0.0


def item_noun(full_text: str) -> str:
    """The kind of product this live sells, from the whole transcript."""
    words = Counter(w for w in re.findall(r"[a-z]+", (full_text or "").lower()) if w in _NOUNS)
    if not words:
        return ""
    word, count = words.most_common(1)[0]
    return _NOUNS[word] if count >= 2 else ""


def spoken_code(text: str) -> str:
    codes = [(m.group(1) or m.group(2) or m.group(3) or "") for m in _CODE_RE.finditer(text or "")]
    colors = {c.replace("-", " ") for c in _COLORS}
    codes = [c for c in codes if c.lower() not in _CODE_STOP and c.lower() not in colors]
    return _cap(codes[-1].strip("'")) if codes else ""


def _cap(word: str) -> str:
    return word[:1].upper() + word[1:].lower()


def _sizes(text: str) -> tuple[str, str]:
    values: list[float] = []
    for match in _SIZE_RE.finditer(text):
        values += [float(v) for v in _SIZE_LIST_RE.findall(match.group(1)) if 3 <= float(v) <= 15]
    if len(values) < 2:  # "I have size 6, 6.5, 7..." spoken as a run of numbers
        run = re.search(r"\b(?:i have|meron (?:ako|tayo)|available)\b[^.]{0,20}?((?:\d{1,2}(?:\.5)?[,\s]+(?:and\s+)?){3,}"
                        r"\d{1,2}(?:\.5)?)", text, re.I)
        if run:
            values += [float(v) for v in _SIZE_LIST_RE.findall(run.group(1)) if 3 <= float(v) <= 15]
    letters = [m.group(1) for m in _LETTER_SIZE_RE.finditer(text)]
    gender_match = _GENDER_RE.search(text)
    gender = ""
    if gender_match:
        g = gender_match.group(1).lower()
        gender = "women's" if g.startswith("w") else "men's" if g.startswith("m") else g
    if values:
        lo, hi = min(values), max(values)
        fmt = lambda v: f"{v:g}"  # noqa: E731
        return (fmt(lo) if lo == hi else f"{fmt(lo)}-{fmt(hi)}"), gender
    if letters:
        uniq = list(dict.fromkeys(l.upper() if len(l) <= 3 else l.lower() for l in letters))
        if any(u.replace(" ", "") == "freesize" for u in uniq):
            return "free size", gender
        return "/".join(uniq[:4]), gender
    return "", gender


def extract(text: str, *, product_name: str = "", price: str = "", noun: str = "", offer: str = "") -> Facts:
    text = text or ""
    low = text.lower()
    facts = Facts(product=product_name or spoken_code(text), noun=noun, price=price)
    for color in _COLORS:
        if re.search(rf"\b{re.escape(color)}\b", low):
            facts.color = color.replace("-", " ").title()
            break
    discount = _DISCOUNT_RE.search(text)
    if discount and "%" in discount.group(0):
        facts.discount = re.sub(r"\s+", "", discount.group(1)).replace("to", "-") + "% off"
        if re.search(r"\bup to\b", discount.group(0), re.I) and "-" not in facts.discount:
            facts.discount = "up to " + facts.discount
    bundle = _BUNDLE_RE.search(text)
    if bundle and _num(bundle.group(1)) >= 2:
        unit = bundle.group(2).lower().rstrip("s")
        unit = {"pc": "piece", "item": "piece"}.get(unit, unit)
        facts.bundle = f"{_num(bundle.group(1))} {unit}s"
    elif _BXTY_RE.search(text):
        facts.bundle = "Buy 1 Take 1"
    was = [int(m.group(1)) for m in _WAS_RE.finditer(text)]
    if was and price and max(was) > _peso(price) > 0:
        facts.was = f"₱{max(was):,}"
    for m in _STOCK_RE.finditer(text):
        n = _num(next(g for g in m.groups() if g))
        if 1 <= n <= 5:
            facts.stock = n
            break
    free = _FREE_RE.search(text)
    if free:
        facts.freebie = "free " + (free.group(1) or free.group(2)).lower().replace("  ", " ")
    facts.sizes, facts.gender = _sizes(text)
    if offer and not (facts.discount or facts.bundle):
        facts.extras.append(offer)
    return facts


def _is_taglish(text: str, language: str) -> bool:
    if (language or "").lower() in ("tagalog", "filipino", "taglish"):
        return True
    return len(_TAGALOG_HINT.findall(text or "")) >= 4


def _name(f: Facts) -> str:
    """'Court sneakers', 'Brown Court', or just 'Sneakers'."""
    base = f.product
    if f.color and not set(f.color.lower().split()) & set(base.lower().split()):
        base = f"{f.color} {base}".strip() if base else f.color
    if f.noun and f.noun.lower() not in base.lower():
        base = f"{base} {f.noun}".strip()
    return base[:1].upper() + base[1:] if base else ""


def _deal(f: Facts) -> str:
    if f.discount and f.bundle and f.bundle != "Buy 1 Take 1":
        return f"{f.discount} on {f.bundle}"
    return f.discount or f.bundle or (f.extras[0] if f.extras else "")


def title(f: Facts, category: str) -> str:
    """Listing-style title: product, price, then the deal. Max ~70 characters."""
    name = _name(f) or {"Giveaway": "Live giveaway", "Bundle deal": "Bundle deal",
                        "Try-on / sizing": "Size check", "Unboxing": "Unboxing"}.get(category, "Live find")
    parts = [name]
    if f.price:
        parts.append(f"{f.price}" + (f" (was {f.was})" if f.was else ""))
    deal = _deal(f)
    if deal:
        parts.append(deal)
    elif f.stock:
        parts.append(f"last {f.stock}")
    elif f.sizes:
        parts.append("free size" if f.sizes == "free size" else f"sizes {f.sizes}")
    out = " · ".join(parts)
    while len(out) > 72 and len(parts) > 1:
        parts.pop()
        out = " · ".join(parts)
    return out[:72]


def hook(f: Facts, category: str, *, taglish: bool) -> str:
    """The big line in the first seconds of the video: 2-6 words, the strongest fact."""
    t = taglish
    if f.discount:
        return f"{f.discount.upper()}{' NGAYON!' if t else ' TODAY!'}"
    if f.was and f.price:
        return f"{f.was} → {f.price}{' na lang!' if t else ' today!'}"
    if f.stock:
        unit = "pair" if f.noun in ("shoes", "sneakers", "sandals", "slippers", "heels", "boots") else "piece"
        return (f"{f.stock} {unit}{'s' if f.stock > 1 else ''} na lang!" if t
                else f"Only {f.stock} {unit}{'s' if f.stock > 1 else ''} left!")
    if f.bundle == "Buy 1 Take 1":
        return "BUY 1 TAKE 1!"
    if f.bundle:
        return f"Sulit sa {f.bundle}!" if t else f"Best deal on {f.bundle}!"
    if f.price:
        return f"{f.price} lang!" if t else f"Only {f.price}!"
    if f.freebie:
        return f"May {f.freebie}!" if t else f"Comes with a {f.freebie.replace('free ', '')}!"
    if f.sizes == "free size":
        return "Free size!"
    if f.sizes:
        return f"Sizes {f.sizes} available"
    return {
        "Product demonstration": "Tingnan niyo 'to!" if t else "Look at this up close",
        "Social proof": "Sold out agad!" if t else "Selling fast!",
        "Giveaway": "May giveaway tayo!" if t else "Giveaway time!",
        "Try-on / sizing": "Sakto ba sa'yo?" if t else "Here's how it fits",
        "Objection handling": "Sinagot ko na!" if t else "You asked, here's the answer",
        "Comparison": "Alin ang pipiliin mo?" if t else "Which one would you pick?",
        "Unboxing": "Unboxing time!",
        "Testimonial": "Tingnan ang review!" if t else "Real buyer review",
    }.get(category, "Watch this!" if not t else "Panoorin niyo 'to!")


def caption(f: Facts, category: str, cta: str, *, taglish: bool) -> str:
    """Post text: what it is and costs, why now, sizes, then the call to action."""
    lines = []
    name = _name(f)
    if name and f.price:
        lines.append(f"{name} for {f.price}" + (f" (originally {f.was})" if f.was else "") + ".")
    elif name:
        lines.append(f"{name}.")
    elif f.price:
        lines.append(f"Only {f.price}.")
    deal = _deal(f)
    if deal:
        lines.append(("Sulit: " if taglish else "Deal: ") + deal + ".")
    if f.sizes == "free size":
        lines.append("Free size.")
    elif f.sizes:
        lines.append(f"Sizes {f.sizes}{' ' + f.gender if f.gender else ''} available.")
    if f.stock:
        lines.append(f"{f.stock} na lang natitira!" if taglish else f"Only {f.stock} left.")
    if f.freebie:
        lines.append(f"With {f.freebie}.".replace("With free", "Free"))
    if not lines:
        lines.append(hook(f, category, taglish=taglish))
    text = " ".join(lines)
    if cta:
        text += " " + cta.rstrip(".") + "."
    return text


def build(text: str, category: str, cta: str, *, product_name: str = "", price: str = "", noun: str = "",
          offer: str = "", language: str = "English") -> dict:
    facts = extract(text, product_name=product_name, price=price, noun=noun, offer=offer)
    taglish = _is_taglish(text, language)
    return {
        "facts": facts,
        "title": title(facts, category),
        "hook": hook(facts, category, taglish=taglish),
        "caption": caption(facts, category, cta, taglish=taglish),
    }
