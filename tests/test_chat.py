"""Chat replay parsing and audience-signal scoring."""

from __future__ import annotations

import json

from app.services import chat_service


# ------------------------------------------------------------- timestamps ---

def test_parse_time_accepts_common_formats():
    assert chat_service.parse_time("12.5") == 12.5
    assert chat_service.parse_time(42) == 42.0
    assert chat_service.parse_time("00:01:23") == 83.0
    assert chat_service.parse_time("[00:12:34]") == 754.0
    assert chat_service.parse_time("1:02:03.500") == 3723.5
    assert chat_service.parse_time("2026-11-28 20:15:01") == 20 * 3600 + 15 * 60 + 1


def test_parse_time_rejects_junk():
    assert chat_service.parse_time(None) is None
    assert chat_service.parse_time("") is None
    assert chat_service.parse_time("not a time") is None
    assert chat_service.parse_time(-5) is None


# ----------------------------------------------------------------- parsers ---

def test_parse_csv_with_header_finds_named_columns():
    content = (
        "Time,User,Comment\n"
        "00:00:05,ana,mine po size M\n"
        "00:00:12,ben,how much po?\n"
    )
    messages = chat_service.parse_csv(content)
    assert len(messages) == 2
    assert messages[0] == {"t": 5.0, "user": "ana", "text": "mine po size M"}
    assert messages[1]["user"] == "ben"


def test_parse_csv_without_header_uses_positions():
    content = "00:00:03,ana,mine\n00:00:09,ben,sold\n"
    messages = chat_service.parse_csv(content)
    assert [m["user"] for m in messages] == ["ana", "ben"]
    assert messages[0]["t"] == 3.0


def test_parse_txt_timestamped_lines():
    content = "[00:05] alice: mine\n00:09 bob: magkano?\n"
    messages = chat_service.parse_txt(content)
    assert len(messages) == 2
    assert messages[0]["t"] == 5.0
    assert messages[0]["user"] == "alice"
    assert messages[1]["text"] == "magkano?"


def test_parse_json_nested_messages_key():
    payload = {"messages": [
        {"time": "00:00:04", "user": "ana", "message": "mine"},
        {"time": "00:00:11", "user": "ben", "message": "size L"},
    ]}
    messages = chat_service.parse_json(json.dumps(payload))
    assert len(messages) == 2
    assert messages[1]["t"] == 11.0


def test_parse_chat_rebases_clock_times():
    # A full day-clock export starts at 20:15; the first message should sit at 0.
    content = (
        "2026-11-28 20:15:01,ana,mine\n"
        "2026-11-28 20:15:31,ben,sold\n"
    )
    messages = chat_service.parse_chat(content, filename="chat.csv", duration=120)
    assert messages[0]["t"] == 0.0
    assert messages[1]["t"] == 30.0


def test_parse_chat_spreads_untimed_messages_when_duration_known():
    messages = chat_service.parse_chat("mine\nsold\n", filename="chat.txt", duration=100)
    assert len(messages) == 2
    assert all(m["t"] is not None for m in messages)


# ----------------------------------------------------------------- scoring ---

def test_score_timeline_without_messages_is_unavailable_and_zeroed():
    timeline = chat_service.score_timeline([], 10)
    assert timeline["available"] is False
    assert timeline["count"] == 0
    assert len(timeline["score"]) == 10
    assert set(timeline["score"]) == {0.0}


def test_score_timeline_counts_unique_chatters_not_raw_volume():
    messages = [
        {"t": 1.0, "user": "spammer", "text": "mine mine mine"},
        {"t": 1.5, "user": "spammer", "text": "mine mine mine"},
        {"t": 2.0, "user": "spammer", "text": "mine mine mine"},
        {"t": 3.0, "user": "ana", "text": "mine"},
        {"t": 4.0, "user": "ben", "text": "sold"},
        {"t": 5.0, "user": "cara", "text": "how much"},
    ]
    timeline = chat_service.score_timeline(messages, 30)
    assert timeline["available"] is True
    assert timeline["count"] == 6
    assert timeline["unique_users"] == 4  # spammer collapses to one chatter
    assert len(timeline["score"]) == 30
    assert any(value > 0 for value in timeline["score"])


def test_evidence_for_range_prefers_intent_lines():
    messages = [
        {"t": 10.0, "user": "ana", "text": "ang ganda"},
        {"t": 12.0, "user": "ben", "text": "mine po, checkout"},
        {"t": 40.0, "user": "zoe", "text": "mine"},
    ]
    evidence = chat_service.evidence_for_range(messages, 5, 20)
    assert "ben" in evidence
    assert "zoe" not in evidence


def test_summarize_counts_users_and_hits():
    messages = [
        {"t": 1.0, "user": "ana", "text": "mine po"},
        {"t": 2.0, "user": "ana", "text": "sold"},
        {"t": 3.0, "user": "ben", "text": "ang ganda"},
    ]
    summary = chat_service.summarize(messages)
    assert summary["count"] == 3
    assert summary["unique_users"] == 2
    assert summary["timed"] == 3
    assert summary["intent_hits"] >= 1
    assert summary["hype_hits"] >= 1
