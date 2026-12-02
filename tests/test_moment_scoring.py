"""Moment scoring v3 (Clips Kitty-style, tuned for live selling).

Phrases are taken from a real Taglish sneaker livestream transcript.
"""

from __future__ import annotations

import pytest

from app.models import Clip, ClipStatus, Project
from app.services import analysis_service, livesell_service as ls


# --------------------------------------------------------------- prices -----


@pytest.mark.parametrize(
    "text, price",
    [
        ("Court is the code. 190 po yung price niya.", "₱190"),
        ("Active is 240. Retail. Right now.", "₱240"),
        ("6 piece, 600 lang.", "₱600"),
        ("This is retail price right now for 195.", "₱195"),
        ("Only ₱1,299 today", "₱1,299"),
        # the deal price comes after the reference price
        ("This is original price, 190. If you buy six pairs, it's only 100 dollars each.", "₱100"),
        # sizes and countdowns are not prices
        ("Men size 9, 9.5, 10, 10.5, 11.", ""),
        ("54321, 54321, 9.5 confirm.", ""),
        ("5 for 321, 5 for 321.", ""),
    ],
)
def test_spoken_prices(text, price):
    assert ls.extract_price(text) == price


def test_misheard_countdown_is_urgency_not_a_bundle():
    cues = ls.detect_cues("5 for 321, 5 for 321.")
    assert "Scarcity / urgency" in cues
    assert ls.extract_offer("5 for 321") == ""
    assert ls.extract_offer("2 for 499") == "2 For 499"


def test_deal_phrases_are_offers():
    assert ls.extract_offer("if you buy six pairs for today") == "If You Buy Six Pairs"
    assert ls.extract_offer("100 dollars off each shoes") == "100 Dollars Off"


def test_size_talk_is_not_objection_handling():
    cues = ls.detect_cues("Size nine. Size ten. Men's size 11.")
    assert "Objection handling" not in cues
    assert cues["Try-on / sizing"]["hits"]


def test_cue_hits_are_readable_words_not_tuples():
    hits = ls.detect_cues("190 po yung price niya")["Price drop"]["hits"]
    assert all(isinstance(h, str) and not h.startswith("(") for h in hits)


# ---------------------------------------------------------- the stream ------


def _stream():
    """~6 minutes: lots of size roll-call, one product intro with a price and
    deal, a repeated pitch, and a stretch of dead air."""
    segments = []
    t = 0.0

    def say(text, length=2.0, gap=0.4):
        nonlocal t
        segments.append({"start": round(t, 2), "end": round(t + length, 2), "text": text})
        t += length + gap

    for i in range(40):  # roll-call filler
        say(f"Ate {i} confirm size {6 + i % 6}.", 1.6, 0.5)
    say("Next style tayo. Next style, guys.")
    say("This is code court, ang ganda nito.")
    say("Original price 195.")
    say("If you buy six pairs for today, 600 lang.")
    say("Comment mine, code court!")
    for i in range(20):
        say(f"Size {6 + i % 5} women's, confirm.", 1.6, 0.5)
    t += 25.0  # dead air
    say("Okay.", 0.6, 9.0)
    say("Ganda.", 0.6, 9.0)
    for i in range(20):
        say(f"Kuya {i} confirm size {7 + i % 4}.", 1.6, 0.5)
    say("Next style tayo. Next style, guys.")
    say("This is code court, ang ganda nito.")
    say("Original price 195.")
    say("If you buy six pairs for today, 600 lang.")
    say("Comment mine, code court!")
    return segments, t


@pytest.fixture()
def stream():
    return _stream()


def test_price_moment_beats_size_rollcall(stream):
    segments, duration = stream
    found = ls.find_candidates(segments, duration, quality_bar=0)
    assert found
    best = found[0]
    assert best["category"] in ("Price drop", "Bundle deal", "Call to action")
    assert best["price_text"] == "₱600"
    assert "six pairs" in best["transcript_evidence"]


def test_window_opens_on_the_hook_and_closes_on_the_payoff(stream):
    segments, duration = stream
    best = ls.find_candidates(segments, duration, quality_bar=0)[0]
    inside = [s for s in segments if s["end"] > best["start_time"] and s["start"] < best["end_time"]]
    # opens on a fresh sentence (never mid-segment) ...
    assert any(abs(best["start_time"] - (s["start"] - 0.15)) < 0.01 or best["start_time"] == 0 for s in segments)
    # ... and the deal and CTA are inside, with the hook before them
    texts = [s["text"] for s in inside]
    assert any("six pairs" in x for x in texts)
    assert best["score_breakdown"]["story_arc"] > 0


def test_repeated_pitch_is_deduplicated(stream):
    segments, duration = stream
    found = ls.find_candidates(segments, duration, quality_bar=0)
    deals = [c for c in found if "six pairs" in c["transcript_evidence"]]
    assert len(deals) == 1, [c["start_time"] for c in deals]


def test_rollcall_and_dead_air_are_penalised(stream):
    segments, duration = stream
    found = ls.find_candidates(segments, duration, quality_bar=0)
    worst = max(found, key=lambda c: c["score_breakdown"]["rollcall_penalty"])
    assert worst["score_breakdown"]["rollcall_penalty"] > 0
    assert worst["score"] < found[0]["score"]


def test_scores_spread_instead_of_saturating(stream):
    segments, duration = stream
    scores = [c["score"] for c in ls.find_candidates(segments, duration, quality_bar=0)]
    assert max(scores) < 100
    assert max(scores) - min(scores) > 5


def test_caller_segments_are_not_modified(stream):
    segments, duration = stream
    before = [dict(s) for s in segments]
    ls.find_candidates(segments, duration, quality_bar=0)
    assert segments == before


def test_learned_bias_shifts_a_category(stream):
    segments, duration = stream
    plain = ls.find_candidates(segments, duration, quality_bar=0)
    category = plain[0]["category"]
    nudged = ls.find_candidates(segments, duration, quality_bar=0, category_bias={category: 6.0})
    assert nudged[0]["score"] == pytest.approx(min(100.0, plain[0]["score"] + 6.0), abs=0.11)
    assert nudged[0]["score_breakdown"]["learned"] == 6.0


# ------------------------------------------------------------ learning ------


def _clip(db, project, category, status):
    clip = Clip(project_id=project.id, start_time=0, end_time=20, title="c",
                category=category, status=status, origin="analysis")
    db.add(clip)
    return clip


def test_learning_is_inert_without_enough_decisions(fresh_db, project):
    for _ in range(5):
        _clip(fresh_db, project, "Price drop", ClipStatus.APPROVED)
    fresh_db.commit()
    assert analysis_service.learned_category_bias(fresh_db) == ({}, 0)


def test_learning_favours_what_the_operator_keeps(fresh_db, project):
    for _ in range(8):
        _clip(fresh_db, project, "Price drop", ClipStatus.APPROVED)
    for _ in range(8):
        _clip(fresh_db, project, "Social proof", ClipStatus.REJECTED)
    fresh_db.commit()
    bias, decisions = analysis_service.learned_category_bias(fresh_db)
    assert decisions == 16
    assert bias["Price drop"] > 0 > bias["Social proof"]
    assert all(abs(v) <= analysis_service.LEARN_MAX_POINTS for v in bias.values())


# -------------------------------------------------------------- rerank ------


def _cands(n=5):
    return [{"score": 80.0 - i, "start_time": i * 30.0, "score_breakdown": {}} for i in range(n)]


def test_rerank_adds_bounded_bonus_by_rank():
    cands = _cands()
    assert analysis_service._apply_rerank(cands, [4, 0, 1, 2, 3])
    by_start = {c["start_time"]: c for c in cands}
    assert by_start[120.0]["score_breakdown"]["llm_rerank"] == analysis_service.RERANK_MAX_BONUS
    assert by_start[90.0]["score_breakdown"]["llm_rerank"] == 0.0
    assert all(c["score_breakdown"]["llm_rerank"] >= 0 for c in cands)  # never lowers
    assert [c["sort_order"] for c in cands] == [1, 2, 3, 4, 5]


def test_rerank_rejects_garbage_orders():
    cands = _cands()
    assert not analysis_service._apply_rerank(cands, ["x", 99])
    assert [c["score"] for c in cands] == [80.0, 79.0, 78.0, 77.0, 76.0]


def test_rerank_with_llm_uses_ollama_when_available(monkeypatch):
    from app import config
    from app.services import highlight_service

    monkeypatch.setattr(config, "ollama_check", lambda: {"available": True, "model_ready": True, "models": ["m"]})
    monkeypatch.setattr(highlight_service, "_call_ollama", lambda *a, **k: {"order": [1, 0, 2, 3, 4]})
    cands = _cands()
    warnings = []
    analysis_service._rerank_with_llm(cands, {"llm_rerank": True, "ollama_model": "m"}, warnings)
    assert cands[0]["start_time"] == 30.0 and not warnings


def test_rerank_failure_keeps_the_signal_order(monkeypatch):
    from app import config
    from app.services import highlight_service

    def boom(*a, **k):
        raise RuntimeError("Ollama timed out")

    monkeypatch.setattr(config, "ollama_check", lambda: {"available": True, "model_ready": True, "models": ["m"]})
    monkeypatch.setattr(highlight_service, "_call_ollama", boom)
    cands = _cands()
    warnings = []
    analysis_service._rerank_with_llm(cands, {"llm_rerank": True}, warnings)
    assert [c["start_time"] for c in cands] == [0.0, 30.0, 60.0, 90.0, 120.0]
    assert "skipped" in warnings[0]
