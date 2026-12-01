"""ASS caption / overlay generation for burned-in clip text."""

from __future__ import annotations

from app.services import ass_service


# -------------------------------------------------------------- timestamps ---

def test_ass_timestamp_formats_centiseconds():
    assert ass_service.ass_timestamp(0) == "0:00:00.00"
    assert ass_service.ass_timestamp(1.234) == "0:00:01.23"
    assert ass_service.ass_timestamp(3723.45) == "1:02:03.45"
    assert ass_service.ass_timestamp(-10) == "0:00:00.00"


def test_escape_text_strips_breaking_characters():
    assert ass_service.escape_text("  hello\n\nworld  ") == "hello world"
    assert ass_service.escape_text("{tag}") == "\\{tag\\}"
    assert ass_service.escape_text(None) == ""


# ------------------------------------------------------------------ words ---

def test_words_for_segment_evenly_splits_plain_text():
    words = ass_service.words_for_segment({"start": 0, "end": 4, "text": "buy one take one"})
    assert [w["word"] for w in words] == ["buy", "one", "take", "one"]
    assert words[0]["start"] == 0
    assert abs(words[-1]["end"] - 4) < 1e-6


def test_words_for_segment_keeps_real_word_timings():
    segment = {
        "start": 0,
        "end": 3,
        "text": "ignored",
        "words": [
            {"start": 0.2, "end": 0.9, "word": "mine"},
            {"start": 1.0, "end": 1.8, "word": "po"},
        ],
    }
    words = ass_service.words_for_segment(segment)
    assert [w["word"] for w in words] == ["mine", "po"]
    assert words[0]["start"] == 0.2


def test_chunk_words_respects_word_limit_and_gaps():
    words = [
        {"word": f"w{i}", "start": i * 0.4, "end": i * 0.4 + 0.3}
        for i in range(9)
    ]
    chunks = ass_service.chunk_words(words, max_words=4)
    assert len(chunks) == 3
    assert all(len(chunk["words"]) <= 4 for chunk in chunks)

    gapped = [
        {"word": "one", "start": 0, "end": 0.3},
        {"word": "two", "start": 5, "end": 5.3},
    ]
    assert len(ass_service.chunk_words(gapped, max_gap=1.0)) == 2


# ------------------------------------------------------------------- build ---

SEGMENTS = [
    {"start": 0, "end": 3, "text": "This cotton tee is two hundred pesos"},
    {"start": 3, "end": 6, "text": "Comment mine to order today"},
]


def test_build_clip_ass_includes_caption_hook_badge_cta_and_watermark():
    document = ass_service.build_clip_ass(
        SEGMENTS,
        6.0,
        hook="The price just dropped",
        price_badge="₱299",
        offer_text="Buy 1 Take 1",
        cta="Comment MINE",
        watermark="@maxlin",
    )
    assert "[Script Info]" in document
    assert "PlayResX: 1080" in document
    assert "PlayResY: 1920" in document
    assert "Style: Caption" in document
    # default preset (Bold Pop) is all caps with the spoken word highlighted
    assert "THE PRICE JUST DROPPED" in document
    assert r"₱299\N{\fs40}BUY 1 TAKE 1" in document  # price over offer, one sticker
    assert "COMMENT MINE" in document
    assert "@maxlin" in document
    assert r"\c&H00E5FF&" in document  # yellow active word
    assert document.count("Dialogue:") >= 4


def test_build_clip_ass_clean_style_keeps_sentence_case():
    document = ass_service.build_clip_ass(SEGMENTS, 6.0, style="clean")
    assert r"{\k" not in document
    assert "Segoe UI Semibold" in document  # legacy 'clean' -> Clean Box preset
    assert "cotton tee" in document


def test_classic_karaoke_preset_still_fills_words():
    document = ass_service.build_clip_ass(SEGMENTS, 6.0, style="karaoke_fill")
    assert r"{\k" in document


def test_build_clip_ass_ignores_unknown_style_and_empty_overlays():
    document = ass_service.build_clip_ass(SEGMENTS, 6.0, style="does-not-exist")
    assert "Arial Black" in document  # falls back to the default preset
    # active mode: one event per spoken word, nothing else when overlays are empty
    words = sum(len(ass_service.words_for_segment(s)) for s in SEGMENTS)
    assert document.count("Dialogue:") == words


def _dialogue_ranges(document: str) -> list[tuple[float, float]]:
    def seconds(stamp: str) -> float:
        h, m, rest = stamp.split(":")
        return int(h) * 3600 + int(m) * 60 + float(rest)

    ranges = []
    for line in document.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",")
        ranges.append((seconds(parts[1]), seconds(parts[2])))
    return ranges


def test_build_clip_ass_clamps_events_inside_duration():
    document = ass_service.build_clip_ass(
        [{"start": 0, "end": 12, "text": "hello there friend"}],
        1.0,
        hook="hook",
        cta="cta",
        watermark="mark",
    )
    ranges = _dialogue_ranges(document)
    assert ranges
    assert all(0.0 <= start < end <= 1.0 for start, end in ranges)


def test_write_clip_ass_creates_file(tmp_path):
    path = ass_service.write_clip_ass(tmp_path, SEGMENTS, 6.0, hook="Hook")
    assert path.name == "clip.ass"
    assert path.exists()
    assert "Hook" in path.read_text(encoding="utf-8")
