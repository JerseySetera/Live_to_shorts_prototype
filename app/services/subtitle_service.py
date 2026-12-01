"""SRT helpers: build, parse, shift and write subtitle files."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.services import file_service

_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def srt_timestamp(seconds: float) -> str:
    ms = int(round(max(0.0, float(seconds)) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt_timestamp(value: str) -> float:
    h, m, rest = value.strip().split(":")
    s = rest.replace(",", ".").split(".")
    seconds = int(h) * 3600 + int(m) * 60 + int(s[0])
    fraction = s[1].ljust(3, "0")[:3] if len(s) > 1 else "000"
    return seconds + int(fraction) / 1000.0


def parse_srt(content: str) -> list[dict]:
    """Parse an SRT file into [{'start': float, 'end': float, 'text': str}]."""
    content = content.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    segments: list[dict] = []
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = [line for line in block.split("\n") if line.strip() != ""]
        if not lines:
            continue
        time_idx = None
        for idx, line in enumerate(lines):
            if "-->" in line:
                time_idx = idx
                break
        if time_idx is None:
            continue
        match = _TIME_RE.search(lines[time_idx])
        if not match:
            continue
        g = match.groups()
        start = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000.0
        end = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0
        text = "\n".join(lines[time_idx + 1:]).strip()
        if not text:
            continue
        segments.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    return segments


def segments_to_srt(segments: list[dict]) -> str:
    blocks = []
    for idx, seg in enumerate(segments, start=1):
        start = srt_timestamp(float(seg.get("start", 0)))
        end = srt_timestamp(float(seg.get("end", 0)))
        text = str(seg.get("text", "")).strip()
        blocks.append(f"{idx}\n{start} --> {end}\n{text}\n")
    return "\n".join(blocks)


def segments_to_text(segments: list[dict]) -> str:
    return " ".join(str(s.get("text", "")).strip() for s in segments if str(s.get("text", "")).strip())


def shift_segments(segments: list[dict], offset: float, duration: float) -> list[dict]:
    """Move a range of segments so they start at 0 inside the generated clip."""
    out: list[dict] = []
    for seg in segments:
        start = float(seg.get("start", 0)) - offset
        end = float(seg.get("end", 0)) - offset
        if end <= 0 or start >= duration:
            continue
        start = max(0.0, start)
        end = min(duration, end)
        if end - start <= 0.02:
            continue
        entry = {"start": round(start, 3), "end": round(end, 3), "text": str(seg.get("text", "")).strip()}
        words = []
        for word in seg.get("words") or []:
            w_start = float(word.get("start", 0)) - offset
            w_end = float(word.get("end", 0)) - offset
            if w_end <= 0 or w_start >= duration:
                continue
            words.append(
                {
                    "start": round(max(0.0, w_start), 3),
                    "end": round(min(duration, w_end), 3),
                    "word": str(word.get("word", "")).strip(),
                }
            )
        if words:
            entry["words"] = words
        out.append(entry)
    return out


def clip_segments(project_segments: list[dict], start: float, end: float) -> list[dict]:
    return shift_segments(project_segments, start, end - start)


def write_clip_subtitles(clip_dir: Path, segments: list[dict], duration: float) -> Path | None:
    """Write data/clips/clip_<id>/clip.srt (relative filename used by FFmpeg)."""
    if not segments:
        return None
    path = clip_dir / "clip.srt"
    file_service.write_text(path, segments_to_srt(segments))
    return path


def write_hook_subtitle(clip_dir: Path, hook: str, duration: float) -> Path | None:
    """Hook text rendered as the first top-positioned subtitle cue."""
    hook = (hook or "").strip()
    if not hook:
        return None
    visible = min(4.0, max(2.0, duration * 0.25))
    path = clip_dir / "hook.srt"
    file_service.write_text(path, segments_to_srt([{"start": 0.0, "end": visible, "text": hook}]))
    return path


def save_project_srt(project_id: int, segments: list[dict]) -> Path:
    path = config_transcripts_dir() / f"project_{project_id}.srt"
    file_service.write_text(path, segments_to_srt(segments))
    return path


def config_transcripts_dir() -> Path:
    from app import config

    config.TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    return config.TRANSCRIPTS_DIR


def load_json_segments(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [s for s in data if isinstance(s, dict)]
