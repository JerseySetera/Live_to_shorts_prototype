"""Automatic pause removal ("jump cuts") for rendered clips.

Live sellers talk in bursts: product, pause, size, pause, price. On a short
video feed those pauses are where viewers swipe away. This module decides
which parts of a clip to keep; the renderer then plays only those parts back
to back, and the captions are moved onto the shortened timeline.

How a cut is chosen
  * Speech comes from Whisper's word timings (already in the transcript).
  * A gap between two words longer than the mode's threshold is shortened to
    a short breath (BREATH seconds kept on each side).
  * The gap is only cut when the room is actually quiet: if the audio in the
    gap is about as loud as the seller's speech (cheering, a shout, a product
    sound), it stays.
  * Every boundary is snapped to the video frame grid (1/fps), so audio and
    video are cut at exactly the same instants and stay in sync.
  * If cutting would leave the clip shorter than the minimum clip length, the
    gentler setting is tried, and failing that the clip is left untouched.

Times here are clip-relative (0 = clip start).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from app import config

MODES = ("off", "gentle", "tight")
# Pauses longer than this get shortened (seconds).
THRESHOLDS = {"gentle": 1.2, "tight": 0.6}
BREATH = 0.15  # kept after the last word and before the next one
TAIL = 0.35  # kept after the very last word of the clip
MIN_PIECE = 0.30  # never leave a sliver of video shorter than this
LOUD_GAP_RATIO = 0.7  # gap louder than 70% of speech level = keep it

Interval = tuple[float, float]


def _snap(t: float, fps: int) -> float:
    return round(round(float(t) * fps) / fps, 6)


def _words(segments: list[dict]) -> list[Interval]:
    words: list[Interval] = []
    for segment in segments:
        items = segment.get("words") or []
        if items:
            for word in items:
                start = float(word.get("start", 0.0))
                end = max(start + 0.05, float(word.get("end", start)))
                words.append((start, end))
        elif str(segment.get("text", "")).strip():
            words.append((float(segment.get("start", 0.0)), float(segment.get("end", 0.0))))
    words.sort()
    return words


def candidate_gaps(segments: list[dict], duration: float, threshold: float) -> list[Interval]:
    """Silent stretches between words that are long enough to shorten.

    Returned as the part to REMOVE (breath already kept on both sides).
    """
    words = _words(segments)
    gaps: list[Interval] = []
    if not words:
        return gaps
    # dead air before the first word
    if words[0][0] > threshold:
        gaps.append((0.0, words[0][0] - BREATH))
    cursor = words[0][1]
    for start, end in words[1:]:
        if start - cursor > threshold:
            gaps.append((cursor + BREATH, start - BREATH))
        cursor = max(cursor, end)
    # dead air after the last word
    if duration - cursor > threshold:
        gaps.append((cursor + TAIL, duration))
    return [(a, b) for a, b in gaps if b - a > 0.05]


def _rms_profile(source: str | Path, start: float, duration: float, rate: int = 8000) -> np.ndarray | None:
    """Per-10 ms loudness of the clip's audio (cheap: mono 8 kHz)."""
    ffmpeg = config.find_binary("ffmpeg")
    if not ffmpeg:
        return None
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start):.3f}", "-t", f"{max(0.1, duration):.3f}", "-i", str(source),
        "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    samples = np.frombuffer(raw[: len(raw) - len(raw) % 2], dtype=np.int16).astype(np.float32) / 32768.0
    hop = rate // 100
    count = samples.size // hop
    if count == 0:
        return None
    frames = samples[: count * hop].reshape(count, hop)
    return np.sqrt(np.mean(np.square(frames), axis=1))


def _level(profile: np.ndarray, a: float, b: float) -> float:
    lo, hi = int(a * 100), int(np.ceil(b * 100))
    window = profile[max(0, lo):max(lo + 1, hi)]
    return float(np.percentile(window, 90)) if window.size else 0.0


def plan_keep(
    segments: list[dict],
    duration: float,
    *,
    mode: str = "gentle",
    fps: int = config.OUTPUT_FPS,
    min_duration: float | None = None,
    audio_profile: np.ndarray | None = None,
) -> list[Interval] | None:
    """Return the clip-relative ranges to keep, or None for "no cuts".

    ``audio_profile`` (10 ms RMS of the clip) enables the loud-gap guard.
    """
    mode = mode if mode in MODES else "off"
    duration = float(duration)
    if mode == "off" or duration <= 0:
        return None
    minimum = float(min_duration if min_duration is not None else config.clip_limits()[0])

    order = ["tight", "gentle"] if mode == "tight" else ["gentle"]
    for attempt in order:
        gaps = candidate_gaps(segments, duration, THRESHOLDS[attempt])
        if audio_profile is not None and audio_profile.size and gaps:
            speech_level = _speech_level(segments, audio_profile)
            if speech_level > 0:
                gaps = [g for g in gaps if _level(audio_profile, *g) < LOUD_GAP_RATIO * speech_level]
        keep = _complement(gaps, duration, fps)
        if not keep:
            continue
        kept = sum(b - a for a, b in keep)
        if kept >= duration - 1.0 / fps:
            return None  # nothing worth cutting
        if kept >= minimum:
            return keep
    return None


def _speech_level(segments: list[dict], profile: np.ndarray) -> float:
    levels = [_level(profile, a, b) for a, b in _words(segments)]
    levels = [v for v in levels if v > 0]
    return float(np.median(levels)) if levels else 0.0


def _complement(gaps: list[Interval], duration: float, fps: int) -> list[Interval]:
    """Keep-ranges = clip minus gaps, snapped to frames, slivers merged."""
    keep: list[Interval] = []
    cursor = 0.0
    for a, b in sorted(gaps):
        a, b = _snap(a, fps), _snap(b, fps)
        if b <= a:
            continue
        if a > cursor:
            keep.append((cursor, a))
        cursor = max(cursor, b)
    end = _snap(duration, fps)
    if end > cursor:
        keep.append((cursor, end))
    merged: list[Interval] = []
    for a, b in keep:
        if merged and (b - a < MIN_PIECE or a - merged[-1][1] < MIN_PIECE):
            # a sliver: fold it (and the tiny cut before it) into the previous piece
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    if len(merged) > 1 and merged[0][1] - merged[0][0] < MIN_PIECE:
        merged[1] = (merged[0][0], merged[1][1])
        merged.pop(0)
    return [(round(a, 6), round(b, 6)) for a, b in merged if b - a > 0]


def kept_duration(keep: list[Interval] | None, duration: float) -> float:
    if not keep:
        return float(duration)
    return round(sum(b - a for a, b in keep), 6)


def remap_time(t: float, keep: list[Interval] | None) -> float:
    """Original clip time -> time in the shortened clip.

    A time inside a removed gap lands on the cut point.
    """
    if not keep:
        return float(t)
    out = 0.0
    for a, b in keep:
        if t <= a:
            return out
        if t <= b:
            return out + (t - a)
        out += b - a
    return out


def remap_segments(segments: list[dict], keep: list[Interval] | None) -> list[dict]:
    """Move clip-relative segments (and word timings) onto the new timeline."""
    if not keep:
        return segments
    out: list[dict] = []
    for segment in segments:
        start = remap_time(float(segment.get("start", 0.0)), keep)
        end = remap_time(float(segment.get("end", 0.0)), keep)
        if end - start <= 0.02:
            continue
        entry = dict(segment)
        entry["start"], entry["end"] = round(start, 3), round(end, 3)
        words = []
        for word in segment.get("words") or []:
            w_start = remap_time(float(word.get("start", 0.0)), keep)
            w_end = remap_time(float(word.get("end", 0.0)), keep)
            if w_end - w_start <= 0.0:
                continue
            words.append({**word, "start": round(w_start, 3), "end": round(w_end, 3)})
        if words:
            entry["words"] = words
        elif "words" in entry:
            entry.pop("words")
        out.append(entry)
    return out


def select_expression(keep: list[Interval]) -> str:
    """FFmpeg select/aselect expression keeping exactly these ranges.

    Ranges sit on the frame grid; the tiny epsilon keeps a frame that starts
    exactly on a boundary on the correct side despite float rounding.
    """
    eps = 0.0005
    return "+".join(f"between(t,{a - eps:.4f},{b - eps:.4f})" for a, b in keep)
