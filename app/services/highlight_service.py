"""AI-assisted highlight detection via a *local* Ollama model, with a manual
fallback that always works.

Honesty rules enforced in code:
  * only timestamps inside the real recording are accepted
  * clip length is clamped to 15-45 seconds
  * fabricated "evidence" that cannot be found in the transcript is dropped
"""

from __future__ import annotations

import json
import re
from typing import Callable

from app import config
from app.deps import parse_timestamp

ALLOWED_CATEGORIES = list(config.CLIP_CATEGORIES)
MAX_SUGGESTIONS = 20
WINDOW_CHARS = 6000
# Local models on CPU need minutes, not seconds, for a full suggestion list.
OLLAMA_TIMEOUT = 600.0

_SYSTEM = (
    "You are a short-form video editor selecting highlight moments from a seller's "
    "livestream recording transcript. You may ONLY use information that is present in the "
    "transcript and in the product details given. Never invent prices, discounts, promos, "
    "testimonials, sales results, product claims or customer names. If something is not in "
    "the transcript, do not mention it. Return STRICT JSON only, no prose, no markdown."
)

_USER_TEMPLATE = """PRODUCT DETAILS
Category: {category}
Language: {language}
Product information given by the operator:
{product_details}

TRANSCRIPT SEGMENTS (id | start seconds | end seconds | text)
{segment_block}

TASK
Identify {count} candidate highlight clips for 9:16 vertical shorts.
Look for: {look_for}

REQUIREMENTS
- Each clip is between {min_dur} and {max_dur} seconds long and starts/ends inside the transcript timestamps.
- JSON shape: {{"suggestions":[{{"start":<number seconds>,"end":<number seconds>,
  "category":"one of {categories}","title":"max 70 chars","hook":"first spoken-style line shown on screen",
  "caption":"social caption text","cta":"call to action text","explanation":"why this moment works",
  "transcript_evidence":"verbatim quote from the transcript"}}]}}
- Categories must be exactly one of: {categories}.
- Do not overlap the same moment twice.
- Output JSON only."""


class HighlightsUnavailable(RuntimeError):
    """Ollama is not reachable - the operator continues manually."""


def available() -> dict:
    return config.ollama_check()


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def evidence_found(evidence: str, transcript: str) -> bool:
    """Return True when the quoted evidence really appears in the transcript."""
    ev = _normalise(evidence)
    tr = _normalise(transcript)
    if not ev:
        return True
    if ev in tr:
        return True
    # tolerate small transcription differences on a 40+ character prefix
    if len(ev) >= 40 and ev[:40] in tr:
        return True
    # tolerate missing punctuation/quotes
    ev2 = re.sub(r"[^a-z0-9 ]+", "", ev)
    tr2 = re.sub(r"[^a-z0-9 ]+", "", tr)
    return bool(ev2) and ev2 in tr2


def build_segments_block(segments: list[dict]) -> str:
    lines = []
    for idx, seg in enumerate(segments):
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        lines.append(f"{idx} | {float(seg.get('start', 0)):.1f} | {float(seg.get('end', 0)):.1f} | {text}")
    return "\n".join(lines)


def _call_ollama(prompt: str, model: str, system: str) -> dict:
    settings = config.load_settings()
    url = str(settings.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/")
    import httpx

    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        # Local CPU inference for a 7B model is slow (~9 tok/s here), and a full
        # suggestion list is a long answer: give it room, but never unbounded.
        "options": {"temperature": 0.2, "num_predict": 3000},
        # Unload the model (~5 GB RAM for a 7B) a minute after the analysis
        # instead of Ollama's default five, so renders get the memory back.
        "keep_alive": "1m",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        resp = httpx.post(f"{url}/api/chat", json=payload, timeout=OLLAMA_TIMEOUT)
    except Exception as exc:
        raise HighlightsUnavailable(
            f"Ollama is not reachable at {url} ({exc.__class__.__name__}). "
            "Start Ollama, or add the highlights manually."
        ) from exc
    if resp.status_code >= 400:
        raise HighlightsUnavailable(f"Ollama returned HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise HighlightsUnavailable("Ollama returned a non-JSON response.") from exc
    content = (data.get("message") or {}).get("content", "")
    try:
        parsed = json.loads(content)
    except ValueError:
        # some models wrap the JSON in prose - strip to the first {...}
        match = re.search(r"\{.*\}", content or "", re.S)
        if not match:
            raise HighlightsUnavailable("The local model did not return JSON. Try another model or add clips manually.")
        parsed = json.loads(match.group(0))
    if isinstance(parsed, list):
        parsed = {"suggestions": parsed}
    if not isinstance(parsed, dict):
        raise HighlightsUnavailable("Unexpected JSON shape from the local model.")
    return parsed


def normalise_suggestion(raw: dict, source_duration: float) -> dict | None:
    """Validate + clamp one model suggestion. Returns None when unusable."""
    if not isinstance(raw, dict):
        return None
    try:
        start = parse_timestamp(raw.get("start", raw.get("start_time")))
        end = parse_timestamp(raw.get("end", raw.get("end_time")))
    except (ValueError, TypeError):
        return None
    if source_duration:
        start = max(0.0, min(start, max(0.0, source_duration - 1)))
        end = min(end, source_duration)
    if end <= start:
        return None
    duration = end - start
    if duration < config.CLIP_MIN_DURATION:
        end = start + config.CLIP_MIN_DURATION
        if source_duration and end > source_duration:
            start = max(0.0, source_duration - config.CLIP_MIN_DURATION)
            end = source_duration
    if end - start > config.CLIP_MAX_DURATION:
        end = start + config.CLIP_MAX_DURATION
    if end - start < config.CLIP_MIN_DURATION:
        return None

    category_raw = str(raw.get("category", "")).strip()
    category = next((c for c in ALLOWED_CATEGORIES if c.lower() == category_raw.lower()), None)
    if category is None:
        lowered = category_raw.lower()
        category = next(
            (c for c in ALLOWED_CATEGORIES if lowered and (lowered in c.lower() or c.lower() in lowered)),
            config.CLIP_CATEGORIES[0],
        )

    title = str(raw.get("title") or "").strip()[:255]
    hook = str(raw.get("hook") or "").strip()
    caption = str(raw.get("caption") or "").strip()
    cta = str(raw.get("cta") or "").strip()
    explanation = str(raw.get("explanation") or "").strip()
    evidence = str(raw.get("transcript_evidence") or raw.get("evidence") or "").strip()
    if not title and evidence:
        title = evidence[:70]
    if not title:
        return None
    return {
        "start_time": round(start, 3),
        "end_time": round(end, 3),
        "category": category,
        "title": title,
        "hook": hook,
        "caption": caption,
        "cta": cta,
        "explanation": explanation,
        "transcript_evidence": evidence,
    }


def suggest(
    segments: list[dict],
    product_details: str,
    category: str,
    language: str,
    source_duration: float,
    transcript_text: str,
    progress_cb: Callable[[float], None] | None = None,
) -> list[dict]:
    """Ask the local Ollama model for 15-20 candidate clips.

    Raises HighlightsUnavailable when Ollama cannot be used; the caller keeps
    the manual path open.
    """
    info = available()
    if not info.get("available"):
        raise HighlightsUnavailable(info.get("message", "Ollama is not reachable."))

    settings = config.load_settings()
    model = str(settings.get("ollama_model") or "llama3.2")
    if not info.get("model_ready") and info.get("models"):
        # Selected model is not pulled - fall back to the first one that exists.
        model = info["models"][0]

    # Split long transcripts into windows so a small context window still works.
    blocks: list[str] = []
    current: list[str] = []
    size = 0
    segment_block_all = build_segments_block(segments)
    for line in segment_block_all.split("\n"):
        if size + len(line) > WINDOW_CHARS and current:
            blocks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        blocks.append("\n".join(current))
    if not blocks:
        raise HighlightsUnavailable("There is no transcript to analyse yet.")

    suggestions: list[dict] = []
    seen_ranges: list[tuple[float, float]] = []
    for idx, block in enumerate(blocks):
        prompt = _USER_TEMPLATE.format(
            category=category or "Other",
            language=language or "English",
            product_details=(product_details or "(none provided)").strip()[:4000],
            segment_block=block,
            # 12 leaves margin over the 10 clips we need, without making the
            # single background worker sit on one job for many minutes.
            count=min(MAX_SUGGESTIONS, 12 if len(blocks) == 1 else 8),
            look_for=", ".join(ALLOWED_CATEGORIES),
            min_dur=config.CLIP_MIN_DURATION,
            max_dur=config.CLIP_MAX_DURATION,
            categories=", ".join(ALLOWED_CATEGORIES),
        )
        if progress_cb:
            progress_cb(0.1 + 0.7 * (idx / max(1, len(blocks))))
        data = _call_ollama(prompt, model, _SYSTEM)
        raw_list = data.get("suggestions") or data.get("clips") or []
        if isinstance(raw_list, dict):
            raw_list = list(raw_list.values())
        for raw in raw_list:
            if len(suggestions) >= MAX_SUGGESTIONS:
                break
            norm = normalise_suggestion(raw, source_duration)
            if not norm:
                continue
            rng = (norm["start_time"], norm["end_time"])
            # reject exact duplicates
            if any(abs(rng[0] - s[0]) < 0.5 and abs(rng[1] - s[1]) < 0.5 for s in seen_ranges):
                continue
            # never let one model re-suggest a moment it already gave us
            if any(not (rng[1] <= s[0] or rng[0] >= s[1]) for s in seen_ranges):
                continue
            if norm["transcript_evidence"] and not evidence_found(norm["transcript_evidence"], transcript_text):
                # Do not keep a quote the transcript does not support.
                norm["explanation"] = (
                    (norm["explanation"] + " ").strip()
                    + "[Note: the suggested quote was not found verbatim in the transcript - verify before use.]"
                ).strip()
                norm["transcript_evidence"] = ""
            suggestions.append(norm)
            seen_ranges.append(rng)

    if not suggestions:
        raise HighlightsUnavailable(
            "The local model returned no usable suggestions. "
            "Try another model, or select the timestamps manually."
        )
    if progress_cb:
        progress_cb(1.0)
    return suggestions


def manual_suggestion(payload: dict, source_duration: float) -> dict:
    """Build a candidate from the manual 'add clip' form (validation included)."""
    from app.services.video_service import validate_clip_range

    start = parse_timestamp(payload.get("start_time"))
    end = parse_timestamp(payload.get("end_time"))
    validate_clip_range(start, end, source_duration)
    title = str(payload.get("title") or "").strip() or "Untitled clip"
    return {
        "start_time": round(start, 3),
        "end_time": round(end, 3),
        "category": str(payload.get("category") or "Product benefit").strip(),
        "title": title[:255],
        "hook": str(payload.get("hook") or "").strip(),
        "caption": str(payload.get("caption") or "").strip(),
        "cta": str(payload.get("cta") or "").strip(),
        "explanation": str(payload.get("explanation") or "").strip(),
        "transcript_evidence": str(payload.get("transcript_evidence") or "").strip(),
    }


def evidence_for_range(segments: list[dict], start: float, end: float) -> str:
    """Pull the transcript text inside a range (used when adding clips manually)."""
    return " ".join(
        str(s.get("text", ""))
        for s in segments
        if float(s.get("end", 0)) > start and float(s.get("start", 0)) < end
    ).strip()
