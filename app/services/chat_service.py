"""Live chat replay: import, parse and turn into an audience signal.

A live-selling chat is the most honest reaction signal there is: people type
"mine", "sold", "how much", "size M" in real time. But one spammer can produce
a wall of messages, so the score counts *unique chatters* per window, not raw
message volume - the same rule Clips Kitty uses for Twitch chat replay.

Supported input: the comment export a seller can download from TikTok,
Facebook, Shopee, Lazada or YouTube (CSV / TXT / JSON / JSONL). Parsing is
deliberately tolerant: it looks for timestamp, user and message columns by
name and falls back to positional columns.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime
from pathlib import Path

BIN_SECONDS = 1.0
CHAT_WINDOW_SECONDS = 30.0
_BUCKET_SECONDS = 5.0

_TIME_KEYS = ("time", "timestamp", "ts", "created_at", "createdat", "date", "seconds", "sec", "at")
_USER_KEYS = ("user", "username", "user_name", "author", "nickname", "sender", "from", "handle", "name")
_TEXT_KEYS = ("message", "text", "comment", "content", "body", "msg", "chat")

INTENT_TERMS = {
    "mine", "akin", "sold", "order", "checkout", "cart", "basket", "link", "avail",
    "available", "reserve", "size", "price", "magkano", "how much", "bilhin", "bili",
    "gcash", "cod", "ship", "dm", "pm", "claim", "gusto", "dalawa", "isa", "tatlo",
    "add", "ready", "interested", "sakin", "kuha", "kukunin", "order na", "pa order",
}
HYPE_TERMS = {
    "ganda", "ang ganda", "legit", "wow", "omg", "congrats", "haha", "love", "nice",
    "ang galing", "solid", "sulit", "worth it", "sana all", "🔥", "❤", "😍", "😱", "👏",
}
QUESTION_TERMS = {"how", "what", "magkano", "saan", "when", "may", "meron", "pwede", "size", "color", "?"}


def _norm(value) -> str:
    return str(value or "").strip()


def _find_key(row: dict, candidates: tuple[str, ...]) -> str | None:
    lowered = {str(k).strip().lower(): k for k in row.keys()}
    for candidate in candidates:
        if candidate in lowered:
            return lowered[candidate]
    for key, original in lowered.items():
        for candidate in candidates:
            if candidate in key:
                return original
    return None


def parse_time(value) -> float | None:
    """Parse a chat timestamp into seconds.

    Accepts ``12.5``, ``00:01:23``, ``1:23:45``, ``2026-11-28 20:15:01`` and
    ``[00:12:34]``. A full date/time keeps seconds-of-day; the caller offsets
    the first message so the timeline starts near zero.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number >= 0 else None
    text = str(value).strip().strip("[]")
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    date_match = re.search(r"(\d{4}-\d{1,2}-\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if date_match:
        try:
            h = int(date_match.group(2))
            m = int(date_match.group(3))
            s = int(date_match.group(4) or 0)
            return h * 3600 + m * 60 + s
        except ValueError:
            return None
    match = re.search(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?", text)
    if match and (":" in text):
        prefix = match.group(1)
        h = int(prefix) if prefix else 0
        m = int(match.group(2))
        s = int(match.group(3))
        ms = int((match.group(4) or "0").ljust(3, "0")[:3])
        return h * 3600 + m * 60 + s + ms / 1000.0
    return None


def _message(t: float | None, user: str, text: str) -> dict | None:
    text = _norm(text)
    if not text:
        return None
    return {"t": None if t is None else round(max(0.0, float(t)), 3), "user": _norm(user), "text": text}


def parse_csv(content: str) -> list[dict]:
    text = content.replace("\ufeff", "")
    sample = text[:2000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return []

    header = rows[0]
    looks_like_header = any(
        any(term in str(cell).strip().lower() for term in _TIME_KEYS + _USER_KEYS + _TEXT_KEYS)
        for cell in header
    )
    messages: list[dict] = []
    if looks_like_header:
        keys = [str(cell).strip() for cell in header]
        time_key = _find_key({k: k for k in keys}, _TIME_KEYS)
        user_key = _find_key({k: k for k in keys}, _USER_KEYS)
        text_key = _find_key({k: k for k in keys}, _TEXT_KEYS)
        for row in rows[1:]:
            record = {keys[i]: row[i] for i in range(min(len(keys), len(row)))}
            t = parse_time(record.get(time_key)) if time_key else None
            user = record.get(user_key, "") if user_key else ""
            body = record.get(text_key, "") if text_key else ""
            entry = _message(t, user, body)
            if entry:
                messages.append(entry)
        return messages

    # No header: assume (time, user, message) or (user, message).
    for row in rows:
        cells = [str(c).strip() for c in row if str(c).strip()]
        if not cells:
            continue
        if len(cells) >= 3:
            entry = _message(parse_time(cells[0]), cells[1], " ".join(cells[2:]))
        elif len(cells) == 2:
            entry = _message(parse_time(cells[0]), cells[0], cells[1])
        else:
            entry = _message(None, "", cells[0])
        if entry:
            messages.append(entry)
    return messages


def parse_txt(content: str) -> list[dict]:
    messages: list[dict] = []
    patterns = [
        re.compile(r"^\s*\[?(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?)\]?\s+(.+?)\s*[:|]\s*(.+)$"),
        re.compile(r"^\s*(\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+(.+?)\s*[:|]\s*(.+)$"),
        re.compile(r"^\s*(?:(\d{1,2}:\d{2}(?::\d{2})?))?\s*(?:\[(.*?)\])?\s*(.+?):\s*(.+)$"),
    ]
    for line in content.replace("\ufeff", "").splitlines():
        line = line.strip()
        if not line:
            continue
        matched = False
        for pattern in patterns:
            match = pattern.match(line)
            if not match:
                continue
            groups = match.groups()
            if len(groups) == 3:
                t_raw, user, body = groups
            else:
                t_raw, user, body = groups[0], groups[-2], groups[-1]
            entry = _message(parse_time(t_raw), user or "", body)
            if entry:
                messages.append(entry)
                matched = True
                break
        if not matched and ":" not in line[:8]:
            entry = _message(None, "", line)
            if entry:
                messages.append(entry)
    return messages


def parse_json(content: str) -> list[dict]:
    try:
        data = json.loads(content)
    except ValueError:
        messages = []
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                messages.extend(parse_json(json.dumps(json.loads(line))))
            except ValueError:
                continue
        return messages

    if isinstance(data, dict):
        for key in ("messages", "comments", "chat", "data", "items", "comments_list"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        return []

    messages: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        time_key = _find_key(item, _TIME_KEYS)
        user_key = _find_key(item, _USER_KEYS)
        text_key = _find_key(item, _TEXT_KEYS)
        entry = _message(
            parse_time(item.get(time_key)) if time_key else None,
            item.get(user_key, "") if user_key else "",
            item.get(text_key, "") if text_key else "",
        )
        if entry:
            messages.append(entry)
    return messages


def parse_chat(content: str, filename: str = "", duration: float = 0.0) -> list[dict]:
    """Parse any supported export into ``[{t, user, text}]`` sorted by time."""
    suffix = Path(filename or "").suffix.lower()
    if suffix in (".json", ".jsonl"):
        messages = parse_json(content)
    elif suffix in (".csv", ".tsv"):
        messages = parse_csv(content)
    else:
        messages = parse_txt(content) or parse_json(content) or parse_csv(content)

    timed = [m for m in messages if m.get("t") is not None]
    untimed = [m for m in messages if m.get("t") is None]

    if timed:
        first = min(float(m["t"]) for m in timed)
        if first > 60:
            # A clock-time export: subtract the first message's time.
            for message in timed:
                message["t"] = max(0.0, float(message["t"]) - first)
        if duration:
            for message in timed:
                message["t"] = min(float(duration), float(message["t"]))

    # Messages without a timestamp still count as audience volume; spread them
    # evenly so they nudge the timeline instead of being thrown away.
    if untimed and duration:
        step = float(duration) / max(1, len(untimed))
        for index, message in enumerate(untimed):
            message["t"] = round(index * step, 3)
    if untimed:
        for message in untimed:
            message["user"] = message.get("user") or ""

    timed = [m for m in messages if m.get("t") is not None]
    timed.sort(key=lambda m: float(m["t"]))
    return timed or untimed


def _term_hits(text: str, terms: set[str]) -> int:
    lowered = " " + re.sub(r"\s+", " ", text.lower()) + " "
    hits = 0
    for term in terms:
        if term in lowered:
            hits += 1
    return hits


def score_timeline(messages: list[dict], duration: float) -> dict:
    """Build per-second unique-chatter, intent and hype signals."""
    duration = max(1.0, float(duration or 0.0))
    expected = max(1, math.ceil(duration))
    if not messages:
        zeros = [0.0] * expected
        return {
            "available": False,
            "count": 0,
            "unique_users": 0,
            "timed": 0,
            "intent": zeros,
            "hype": zeros,
            "unique": zeros,
            "score": zeros,
        }

    buckets = int(duration // _BUCKET_SECONDS) + 1
    bucket_users: list[set[str]] = [set() for _ in range(buckets)]
    bucket_intent = [0] * buckets
    bucket_hype = [0] * buckets
    users: set[str] = set()
    for message in messages:
        t = float(message.get("t", 0.0))
        index = min(buckets - 1, max(0, int(t // _BUCKET_SECONDS)))
        user = str(message.get("user", "")).strip().lower() or "_anon"
        users.add(user)
        bucket_users[index].add(user)
        body = str(message.get("text", ""))
        bucket_intent[index] += _term_hits(body, INTENT_TERMS)
        bucket_hype[index] += _term_hits(body, HYPE_TERMS)

    window_buckets = max(1, int(round(CHAT_WINDOW_SECONDS / _BUCKET_SECONDS)))
    per_second_unique: list[float] = []
    per_second_intent: list[float] = []
    per_second_hype: list[float] = []
    for second in range(expected):
        index = min(buckets - 1, int(second // _BUCKET_SECONDS))
        lo = max(0, index - window_buckets // 2)
        hi = min(buckets, index + window_buckets // 2 + 1)
        rolling_users: set[str] = set()
        intent = 0
        hype = 0
        for bucket in range(lo, hi):
            rolling_users |= bucket_users[bucket]
            intent += bucket_intent[bucket]
            hype += bucket_hype[bucket]
        per_second_unique.append(float(len(rolling_users)))
        per_second_intent.append(float(intent))
        per_second_hype.append(float(hype))

    def normalise(values: list[float], percentile: float = 95.0) -> list[float]:
        import numpy as np

        array = np.asarray(values, dtype=np.float32)
        ceiling = float(np.percentile(array, percentile)) if array.size else 0.0
        if ceiling <= 1e-6:
            return [0.0] * len(values)
        return [round(float(min(1.0, max(0.0, v / ceiling))), 4) for v in array]

    unique = normalise(per_second_unique, 90)
    intent = normalise(per_second_intent, 98)
    hype = normalise(per_second_hype, 98)
    score = [round(0.5 * u + 0.35 * i + 0.15 * h, 4) for u, i, h in zip(unique, intent, hype)]
    return {
        "available": True,
        "count": len(messages),
        "unique_users": len(users),
        "timed": sum(1 for m in messages if m.get("t") is not None),
        "intent": intent,
        "hype": hype,
        "unique": unique,
        "score": score,
    }


def evidence_for_range(messages: list[dict], start: float, end: float, limit: int = 4) -> str:
    """A few representative chat lines inside a clip window."""
    rows = [
        m for m in messages
        if start <= float(m.get("t", 0)) <= end and str(m.get("text", "")).strip()
    ]
    if not rows:
        return ""
    scored = []
    for message in rows:
        body = str(message.get("text", ""))
        weight = _term_hits(body, INTENT_TERMS) * 2 + _term_hits(body, HYPE_TERMS)
        if weight:
            scored.append((weight, message))
    chosen = [m for _, m in sorted(scored, key=lambda pair: -pair[0])[:limit]] or rows[:limit]
    return " | ".join(f"{m.get('user') or 'viewer'}: {m.get('text')}" for m in chosen)[:600]


def summarize(messages: list[dict]) -> dict:
    users = {str(m.get("user", "")).strip().lower() for m in messages if str(m.get("user", "")).strip()}
    intent = sum(_term_hits(str(m.get("text", "")), INTENT_TERMS) for m in messages)
    hype = sum(_term_hits(str(m.get("text", "")), HYPE_TERMS) for m in messages)
    return {
        "count": len(messages),
        "unique_users": len(users),
        "timed": sum(1 for m in messages if m.get("t") is not None),
        "intent_hits": intent,
        "hype_hits": hype,
    }
