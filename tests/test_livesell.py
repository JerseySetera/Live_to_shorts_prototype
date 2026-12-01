"""Live-selling cue detection, product matching and candidate finding."""

from __future__ import annotations

from app import config
from app.services import livesell_service

SEGMENTS = [
    {"start": 0, "end": 20, "text": "Welcome everyone, tonight we have a huge live sale."},
    {"start": 20, "end": 40, "text": "Look at this cotton tee, tingnan niyo ang fabric, quality stitch."},
    {"start": 40, "end": 60, "text": "The price is only 299 pesos, 50% off today, sobrang mura."},
    {"start": 60, "end": 80, "text": "This is a bundle deal, buy 1 take 1, two for 499."},
    {"start": 80, "end": 100, "text": "Last 5 pieces na lang, sold out na ang ibang sizes, hurry."},
    {"start": 100, "end": 120, "text": "A lot of you asked does it shrink, here is the answer, no it does not."},
    {"start": 120, "end": 140, "text": "Comment MINE to order, checkout now, link in bio."},
    {"start": 140, "end": 160, "text": "Thank you sa mga nag order, congrats, sold na ang medium."},
    {"start": 160, "end": 180, "text": "We are giving away one free shirt, join the raffle, follow us."},
]


class FakeProduct:
    def __init__(self, id, name, price_text="", aliases=None, start_time=None, end_time=None):
        self.id = id
        self.name = name
        self.price_text = price_text
        self._aliases = aliases or []
        self.start_time = start_time
        self.end_time = end_time

    def alias_list(self):
        return self._aliases


# -------------------------------------------------------------------- cues ---

def test_detect_cues_finds_price_drop():
    cues = livesell_service.detect_cues("The price is only 299 pesos, 50% off today.")
    assert "Price drop" in cues
    assert cues["Price drop"]["score"] > 0


def test_detect_cues_finds_scarcity_and_tags():
    cues = livesell_service.detect_cues("Last 5 pieces na lang, sold out na, bilisan!")
    assert "Scarcity / urgency" in cues
    assert cues["Scarcity / urgency"]["hits"]


def test_detect_cues_finds_taglish_demonstration():
    cues = livesell_service.detect_cues("Tingnan niyo ang fabric, up close ang quality ng stitch.")
    assert "Product demonstration" in cues


def test_detect_cues_returns_empty_for_plain_speech():
    assert livesell_service.detect_cues("Hello everyone and welcome back.") == {}


def test_dominant_category_picks_highest_score_or_falls_back():
    cues = livesell_service.detect_cues("This is a giveaway, join the raffle, one winner gets a prize.")
    assert livesell_service.dominant_category(cues) == "Giveaway"
    assert livesell_service.dominant_category({}) == "Product demonstration"


# ----------------------------------------------------------- price / offers ---

def test_extract_price_normalises_currency():
    assert livesell_service.extract_price("Only ₱1,299 today") == "₱1,299"
    assert livesell_service.extract_price("just PHP 299 each") == "₱299"
    assert livesell_service.extract_price("no price here") == ""


def test_extract_offer_title_cases_the_deal():
    assert livesell_service.extract_offer("buy 1 take 1 today") == "Buy 1 Take 1"
    assert livesell_service.extract_offer("that is 50% off") == "50% Off"
    assert livesell_service.extract_offer("nothing special") == ""


# ---------------------------------------------------------------- products ---

def test_match_products_scores_name_and_time_overlap():
    product = FakeProduct(
        7, "Cotton Tee", price_text="₱299", aliases=["cotton t-shirt"],
        start_time=15, end_time=45,
    )
    matches = livesell_service.match_products(
        "Look at this cotton tee, the fabric is soft.", [product], 20, 40
    )
    assert matches
    assert matches[0]["product"] is product
    assert matches[0]["score"] >= 3  # name hit + overlap bonus


def test_match_products_ignores_unmentioned_products():
    products = [FakeProduct(1, "Leather Bag"), FakeProduct(2, "Denim Jacket")]
    assert livesell_service.match_products("This cotton tee is soft.", products, 0, 30) == []


# -------------------------------------------------------------- candidates ---

def test_find_candidates_returns_scored_live_selling_moments():
    candidates = livesell_service.find_candidates(
        SEGMENTS, 180, platform="TikTok Live", layout="crop",
        max_candidates=10, quality_bar=0,
    )
    assert candidates
    assert len(candidates) <= 10

    for item in candidates:
        assert item["category"] in config.CLIP_CATEGORIES
        assert config.CLIP_MIN_DURATION <= item["end_time"] - item["start_time"] <= config.CLIP_MAX_DURATION
        assert item["start_time"] >= 0
        assert item["end_time"] <= 180.5
        assert 0 <= item["score"] <= 100
        assert item["origin"] == "analysis"
        assert item["title"] and item["hook"] and item["caption"] and item["cta"]
        assert item["hashtags"].startswith("#LiveSelling")
        assert item["score_breakdown"]["category"] == item["category"]

    scores = [item["score"] for item in candidates]
    assert scores == sorted(scores, reverse=True)
    assert [item["sort_order"] for item in candidates] == list(range(1, len(candidates) + 1))


def test_find_candidates_picks_up_price_and_product():
    product = FakeProduct(7, "Cotton Tee", price_text="₱299", start_time=15, end_time=45)
    candidates = livesell_service.find_candidates(
        SEGMENTS, 180, products=[product], quality_bar=0, max_candidates=10,
    )
    matched = [c for c in candidates if c["product_id"] == 7]
    assert matched
    assert matched[0]["product_name"] == "Cotton Tee"
    assert matched[0]["price_text"].startswith("₱")
    assert matched[0]["badge_text"]


def test_find_candidates_honours_the_quality_bar():
    assert livesell_service.find_candidates(SEGMENTS, 180, quality_bar=0) != []
    # 100 is the maximum possible score, so nothing can clear it in practice.
    assert livesell_service.find_candidates(SEGMENTS, 180, quality_bar=100) == []


def test_find_candidates_without_segments_returns_empty():
    assert livesell_service.find_candidates([], 180, quality_bar=0) == []


def test_find_candidates_uses_chat_signal():
    chat = {
        "score": [0.5] * 180,
        "available": True,
        "count": 10,
        "unique_users": 4,
        "timed": 10,
        "intent": [],
        "hype": [],
        "unique": [],
    }
    quiet = livesell_service.find_candidates(SEGMENTS, 180, quality_bar=0, max_candidates=5)
    noisy = livesell_service.find_candidates(
        SEGMENTS, 180, chat=chat, quality_bar=0, max_candidates=5,
    )
    assert quiet and noisy
    assert quiet[0]["score_breakdown"]["chat"] == 0
    assert noisy[0]["score_breakdown"]["chat"] > 0
    assert noisy[0]["score"] > quiet[0]["score"]


# ------------------------------------------------------------------ layout ---

def test_best_layout_keeps_vertical_streams_vertical():
    assert livesell_service.best_layout("crop", 720, 1280) == "crop"
    assert livesell_service.best_layout("", 720, 1280) == "vertical"
    assert livesell_service.best_layout("", 1920, 1080) == "crop"


def test_copy_prompt_mentions_product_and_language():
    prompt = livesell_service.copy_prompt({"title": "x"}, "Cotton Tee", "Taglish")
    assert "Cotton Tee" in prompt
    assert "Taglish" in prompt
