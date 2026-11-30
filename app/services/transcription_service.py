"""Local transcription (faster-whisper) with a full manual fallback.

The application never sends audio/video anywhere: everything stays on disk.

Audio decoding uses ffmpeg (a hard dependency that already works on this
machine) into a numpy array and passes that array to faster-whisper. This
avoids PyAV's `av.open(..., metadata_errors=...)` path, which newer PyAV
versions (>=14) no longer accept — without this workaround clicking
"Transcribe locally" raises a TypeError instead of transcribing.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable

import numpy as np

from app import config
from app.services import subtitle_service

WHISPER_LANGUAGES = {"English": "en", "Tagalog": "tl", "Taglish": None, "Other": None}

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def decode_audio_to_array(video_path: str | Path) -> np.ndarray:
    """Decode a media file to a mono 16 kHz float32 numpy array via ffmpeg.

    Passing a numpy array to faster-whisper skips PyAV's broken
    `av.open(..., metadata_errors=...)` path entirely.
    """
    ffmpeg = config.find_binary("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg not found - install FFmpeg and add it to PATH, or set "
            "LTS_FFMPEG_DIR, or paste/import the transcript manually."
        )
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32)


class TranscriptionUnavailable(RuntimeError):
    """faster-whisper is not installed - the operator must continue manually."""


def available() -> dict:
    return config.whisper_available()


def language_code(language: str) -> str | None:
    return WHISPER_LANGUAGES.get(language, None)


def text_to_segments(text: str, duration: float) -> list[dict]:
    """Manual fallback: split pasted text into sentences and spread them over
    the recording so subtitles still sync approximately.

    Timestamps are an *estimate* (origin = 'manual') - the UI says so.
    """
    text = " ".join(str(text or "").split())
    if not text:
        return []
    sentences = [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]
    if not sentences:
        sentences = [text]
    duration = max(1.0, float(duration or 1.0))

    weights = [max(1, len(s)) for s in sentences]
    total = float(sum(weights))
    segments: list[dict] = []
    cursor = 0.0
    for idx, sentence in enumerate(sentences):
        share = duration * weights[idx] / total
        start = round(cursor, 3)
        end = round(duration if idx == len(sentences) - 1 else min(duration, cursor + share), 3)
        if end <= start:
            end = round(min(duration, start + 0.5), 3)
        segments.append({"start": start, "end": end, "text": sentence})
        cursor = end
        if cursor >= duration:
            break
    return segments


def transcribe(
    video_path: str | Path,
    language: str = "English",
    progress_cb: Callable[[float], None] | None = None,
    project_id: int | None = None,
) -> tuple[str, list[dict], Path]:
    """Run faster-whisper locally.

    Returns (full_text, segments, srt_path). Raises TranscriptionUnavailable
    when the optional dependency is missing, or RuntimeError on any other
    problem so the job can store a real error message.
    """
    info = available()
    if not info.get("available"):
        raise TranscriptionUnavailable(info.get("message", "faster-whisper is not installed."))

    from faster_whisper import WhisperModel  # imported lazily on purpose

    settings = config.load_settings()
    model_size = settings.get("whisper_model") or "small"
    if progress_cb:
        progress_cb(0.02)

    try:
        model = WhisperModel(
            model_size,
            device=settings.get("whisper_device", "cpu"),
            compute_type=settings.get("whisper_compute_type", "int8"),
            download_root=str(config.DATA_DIR / "whisper_models"),
        )
    except Exception as exc:  # pragma: no cover - depends on local install
        raise RuntimeError(
            f"Could not load the Whisper model '{model_size}': {exc}. "
            "Check your faster-whisper install, or paste/import the transcript manually."
        ) from exc

    if progress_cb:
        progress_cb(0.1)

    code = language_code(language)
    try:
        # Decode with ffmpeg into a numpy array: this bypasses PyAV's
        # `av.open(..., metadata_errors=...)` path, which PyAV >=14 rejects.
        audio = decode_audio_to_array(video_path)
        raw_segments, meta = model.transcribe(
            audio,
            language=code,
            vad_filter=True,
            beam_size=5,
        )
    except Exception as exc:  # pragma: no cover - depends on local install
        raise RuntimeError(f"Transcription failed: {exc}") from exc

    total_guess = float(getattr(meta, "duration", 0) or 0)
    segments: list[dict] = []
    parts: list[str] = []
    for seg in raw_segments:
        text = str(seg.text or "").strip()
        if not text:
            continue
        entry = {
            "start": round(float(seg.start), 3),
            "end": round(float(seg.end), 3),
            "text": text,
        }
        segments.append(entry)
        parts.append(text)
        if progress_cb and total_guess:
            progress_cb(min(0.98, 0.1 + 0.88 * (entry["end"] / max(1.0, total_guess))))

    if not segments:
        raise RuntimeError(
            "Whisper returned no speech. Check that the recording has audible audio, "
            "or paste the transcript manually."
        )

    text = " ".join(parts)
    srt_path = subtitle_service.save_project_srt(project_id or 0, segments) if project_id else None
    if progress_cb:
        progress_cb(1.0)
    return text, segments, srt_path


def import_srt(content: str, project_id: int, duration: float) -> tuple[str, list[dict], Path]:
    """Manual alternative: import an existing .srt file."""
    segments = subtitle_service.parse_srt(content)
    if not segments:
        raise ValueError("That file does not look like a valid SRT (no 'HH:MM:SS,mmm -->' cues found).")
    text = subtitle_service.segments_to_text(segments)
    srt_path = subtitle_service.save_project_srt(project_id, segments)
    return text, segments, srt_path


def save_manual_transcript(
    text: str, project_id: int, duration: float, estimated: bool = True
) -> tuple[str, list[dict], Path]:
    """Manual alternative: paste plain text (segment timing is estimated)."""
    if not str(text or "").strip():
        raise ValueError("Transcript text is empty.")
    segments = text_to_segments(text, duration) if estimated else [{"start": 0.0, "end": duration, "text": text.strip()}]
    srt_path = subtitle_service.save_project_srt(project_id, segments)
    return subtitle_service.segments_to_text(segments), segments, srt_path


def replace_transcript(
    db,
    project,
    *,
    text: str,
    segments: list[dict] | None = None,
    srt_path: str | Path | None = None,
    origin: str = "manual",
):
    """Store a transcript on the project, replacing any previous one.

    The review UI shows one "current transcript", so re-running a step
    (paste, SRT import, Whisper re-run) swaps the row instead of piling up
    invisible versions. Original recordings are never touched.
    """
    import json

    from app.models import Transcript

    # Bulk delete + expire keeps the project.transcripts collection consistent
    # for this session (a plain db.delete() on a loaded child leaves a stale
    # object in the identity map).
    db.query(Transcript).filter(Transcript.project_id == project.id).delete(
        synchronize_session="fetch"
    )
    db.expire(project, ["transcripts"])
    transcript = Transcript(
        project_id=project.id,
        transcript_text=text,
        segments_json=json.dumps(segments or [], ensure_ascii=False),
        srt_path=str(srt_path or ""),
        origin=origin,
    )
    db.add(transcript)
    db.commit()
    db.refresh(transcript)
    return transcript


def transcript_file_path(project_id: int) -> Path:
    return config.TRANSCRIPTS_DIR / f"project_{project_id}.srt"


def read_transcript_file(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def ensure_dir() -> Path:
    config.TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    return config.TRANSCRIPTS_DIR
