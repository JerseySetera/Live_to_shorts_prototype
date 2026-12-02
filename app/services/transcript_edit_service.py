"""Fix the words speech-to-text got wrong, then re-render the clips that use them.

Edits keep the timing: when a line keeps its number of words, each word keeps
its exact time; otherwise the line's time is shared out by word length. The
rendered clips that show a changed line are marked, so Review can offer a
one-click re-render.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import Clip, ClipStatus, Project, Transcript
from app.services import subtitle_service

_SPACE_RE = re.compile(r"\s+")


def _retime_words(segment: dict, text: str) -> list[dict]:
    new_words = text.split()
    old = [w for w in (segment.get("words") or []) if isinstance(w, dict)]
    if old and len(old) == len(new_words):
        return [{**w, "word": nw} for w, nw in zip(old, new_words)]
    start = float(old[0]["start"]) if old else float(segment["start"])
    end = float(old[-1]["end"]) if old else float(segment["end"])
    total = sum(len(w) + 1 for w in new_words) or 1
    out, t = [], start
    for word in new_words:
        span = (end - start) * (len(word) + 1) / total
        out.append({"word": word, "start": round(t, 3), "end": round(t + span, 3)})
        t += span
    return out


def apply_edits(segments: list[dict], edits: dict[int, str]) -> tuple[list[dict], list[tuple[float, float]]]:
    """New segments plus the time ranges that changed. Empty text deletes a line."""
    out: list[dict] = []
    changed: list[tuple[float, float]] = []
    for index, segment in enumerate(segments):
        if index not in edits:
            out.append(segment)
            continue
        text = _SPACE_RE.sub(" ", str(edits[index] or "")).strip()
        if text == str(segment.get("text", "")).strip():
            out.append(segment)
            continue
        changed.append((float(segment["start"]), float(segment["end"])))
        if not text:
            continue  # line removed (noise, wrong words)
        new = dict(segment)
        new["text"] = text
        if segment.get("words") is not None or text:
            new["words"] = _retime_words(segment, text)
        out.append(new)
    return out, changed


def replace_everywhere(segments: list[dict], find: str, replace: str, whole_word: bool = True
                       ) -> tuple[dict[int, str], int]:
    """{index: new text} for every line containing `find` (case-insensitive)."""
    find = (find or "").strip()
    if not find:
        return {}, 0
    pattern = re.compile((r"\b" + re.escape(find) + r"\b") if whole_word else re.escape(find), re.I)
    edits, count = {}, 0
    for index, segment in enumerate(segments):
        text = str(segment.get("text", ""))
        new, n = pattern.subn(replace, text)
        if n:
            edits[index] = new
            count += n
    return edits, count


def affected_clips(project: Project, changed: list[tuple[float, float]]) -> list[Clip]:
    """Clips with a finished video that show one of the changed lines."""
    out = []
    for clip in project.clips:
        if not clip.output_path or clip.status not in (ClipStatus.RENDERED, ClipStatus.APPROVED):
            continue
        if any(start < clip.end_time and end > clip.start_time for start, end in changed):
            out.append(clip)
    return out


def save(db: Session, project: Project, transcript: Transcript, segments: list[dict],
         changed: list[tuple[float, float]]) -> list[Clip]:
    transcript.segments_json = json.dumps(segments, ensure_ascii=False)
    transcript.transcript_text = subtitle_service.segments_to_text(segments)
    transcript.srt_path = str(subtitle_service.save_project_srt(project.id, segments))
    db.add(transcript)
    stale = affected_clips(project, changed)
    for clip in stale:
        clip.captions_stale = True
        clip.updated_at = datetime.utcnow()
        db.add(clip)
    db.commit()
    return stale


def stale_clips(project: Project) -> list[Clip]:
    return [c for c in project.clips if c.captions_stale and c.output_path]
