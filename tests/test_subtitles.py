"""SRT parsing/writing, segment shifting and manual transcript fallback."""

from __future__ import annotations

import pytest

from app.services import highlight_service, subtitle_service, transcription_service

SRT_SAMPLE = """1
00:00:01,000 --> 00:00:04,500
Hello and welcome to the stream

2
00:00:04,500 --> 00:00:09,250
Today we are showing the new tee
"""


def test_parse_srt():
    segments = subtitle_service.parse_srt(SRT_SAMPLE)
    assert len(segments) == 2
    assert segments[0]["start"] == pytest.approx(1.0)
    assert segments[0]["end"] == pytest.approx(4.5)
    assert segments[1]["end"] == pytest.approx(9.25)
    assert "new tee" in segments[1]["text"]


def test_parse_srt_handles_bom_and_crlf():
    content = "\ufeff" + SRT_SAMPLE.replace("\n", "\r\n")
    segments = subtitle_service.parse_srt(content)
    assert len(segments) == 2


def test_parse_srt_rejects_garbage():
    assert subtitle_service.parse_srt("this is not a subtitle file") == []


def test_segments_to_srt_roundtrip():
    segments = subtitle_service.parse_srt(SRT_SAMPLE)
    written = subtitle_service.segments_to_srt(segments)
    back = subtitle_service.parse_srt(written)
    assert len(back) == len(segments)
    assert back[0]["start"] == pytest.approx(segments[0]["start"])
    assert back[1]["text"] == segments[1]["text"]


def test_srt_timestamp_format():
    assert subtitle_service.srt_timestamp(0) == "00:00:00,000"
    assert subtitle_service.srt_timestamp(3723.5) == "01:02:03,500"
    assert subtitle_service.parse_srt_timestamp("01:02:03,500") == pytest.approx(3723.5)
    assert subtitle_service.parse_srt_timestamp("00:00:00.250") == pytest.approx(0.25)


def test_shift_segments_to_clip_timeline():
    segments = [
        {"start": 0.0, "end": 20.0, "text": "before"},
        {"start": 20.0, "end": 45.0, "text": "inside"},
        {"start": 45.0, "end": 80.0, "text": "after"},
    ]
    shifted = subtitle_service.shift_segments(segments, 30.0, 20.0)
    assert len(shifted) == 2  # 'before' ends before the clip, 'after' starts after it
    assert shifted[0]["start"] == 0.0  # clamped to the clip start
    assert shifted[0]["end"] == pytest.approx(15.0)
    assert shifted[1]["start"] == pytest.approx(15.0)
    assert shifted[1]["end"] == pytest.approx(20.0)


def test_clip_segments_extracts_range():
    segments = subtitle_service.parse_srt(SRT_SAMPLE)
    inside = subtitle_service.clip_segments(segments, 2.0, 6.0)
    assert inside
    assert all(s["end"] > 0 for s in inside)
    assert all(s["start"] < 4.0 for s in inside)


def test_manual_text_becomes_segments():
    text = "First sentence here. Second sentence follows! Third one? Fourth."
    segments = transcription_service.text_to_segments(text, duration=100.0)
    assert len(segments) == 4
    assert segments[0]["start"] == 0.0
    assert segments[-1]["end"] == pytest.approx(100.0)
    # timestamps increase monotonically
    assert all(segments[i]["end"] <= segments[i + 1]["start"] + 1e-6 for i in range(len(segments) - 1))
    assert " ".join(s["text"] for s in segments).startswith("First sentence")


def test_manual_text_empty():
    assert transcription_service.text_to_segments("", 100) == []


def test_import_srt_validation():
    with pytest.raises(ValueError, match="valid SRT"):
        transcription_service.import_srt("nope", 1, 100)
    text, segments, _ = transcription_service.import_srt(SRT_SAMPLE, 1, 100)
    assert len(segments) == 2
    assert "Hello and welcome" in text


def test_evidence_found_checks_transcript():
    transcript = "Welcome to our live selling session. It is one hundred percent cotton."
    assert highlight_service.evidence_found("one hundred percent cotton", transcript)
    assert highlight_service.evidence_found("It is 100% cotton!", transcript) is False
    assert highlight_service.evidence_found("", transcript)  # empty evidence always passes
    assert highlight_service.evidence_found("made up claim about sales", transcript) is False


def test_normalise_suggestion_clamps_and_validates():
    raw = {
        "start": 10,
        "end": 200,           # longer than the 60 s maximum
        "category": "unknown category",
        "title": "A title",
        "transcript_evidence": "some quote",
    }
    norm = highlight_service.normalise_suggestion(raw, source_duration=180)
    assert norm is not None
    assert norm["end_time"] - norm["start_time"] == pytest.approx(60)
    assert norm["category"] == "Product demonstration"  # unknown categories fall back
    assert norm["start_time"] >= 0 and norm["end_time"] <= 180


def test_normalise_suggestion_rejects_bad_input():
    assert highlight_service.normalise_suggestion({"start": 50, "end": 10}, 180) is None
    assert highlight_service.normalise_suggestion({}, 180) is None
    assert highlight_service.normalise_suggestion({"start": "x", "end": "y"}, 180) is None
    assert highlight_service.normalise_suggestion("not a dict", 180) is None
    # a too-short suggestion is stretched to the 12 s minimum instead of dropped
    short = highlight_service.normalise_suggestion({"start": 0, "end": 5, "title": "T"}, 180)
    assert short is not None and short["end_time"] == pytest.approx(12.0)


def test_normalise_suggestion_parses_timestamps():
    norm = highlight_service.normalise_suggestion(
        {"start": "00:00:10.000", "end": "00:00:40.000", "title": "T"}, 180
    )
    assert norm["start_time"] == pytest.approx(10.0)
    assert norm["end_time"] == pytest.approx(40.0)


def test_segments_to_text():
    text = subtitle_service.segments_to_text([{"text": "a"}, {"text": ""}, {"text": "b"}])
    assert text == "a b"


def test_load_json_segments():
    assert subtitle_service.load_json_segments("") == []
    assert subtitle_service.load_json_segments("not json") == []
    assert subtitle_service.load_json_segments('[{"start":0,"end":1,"text":"x"}]')[0]["text"] == "x"
    assert subtitle_service.load_json_segments('{"a":1}') == []
