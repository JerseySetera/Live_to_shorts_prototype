"""Local transcription (faster-whisper) with a full manual fallback.

The application never sends audio/video anywhere: everything stays on disk.

Audio decoding uses ffmpeg (a hard dependency that already works on this
machine) into a numpy array and passes that array to faster-whisper. This
avoids PyAV's `av.open(..., metadata_errors=...)` path, which newer PyAV
versions (>=14) no longer accept — without this workaround clicking
"Transcribe locally" raises a TypeError instead of transcribing.
"""

from __future__ import annotations

import gc
import os
import re
import subprocess
from pathlib import Path
from typing import Callable

import numpy as np

from app import config
from app.services import subtitle_service

WHISPER_LANGUAGES = {"English": "en", "Tagalog": "tl", "Taglish": None, "Other": None}

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def synthesize_words(text: str, start: float, end: float) -> list[dict]:
    """Spread words evenly across a segment when real word timing is missing.

    Burned-in captions still work without Whisper's word timestamps; the
    highlight just advances on an estimate instead of on the syllable.
    """
    words = [w for w in re.split(r"\s+", str(text or "").strip()) if w]
    if not words:
        return []
    start = max(0.0, float(start))
    end = max(start + 0.15, float(end))
    weights = [max(1, len(w)) for w in words]
    total = float(sum(weights))
    out: list[dict] = []
    cursor = start
    for word, weight in zip(words, weights):
        share = (end - start) * weight / total
        w_end = min(end, cursor + share)
        out.append({"start": round(cursor, 3), "end": round(max(cursor + 0.05, w_end), 3), "word": word})
        cursor = w_end
    return out



SAMPLE_RATE = 16000
# Whisper's memory use grows with the length of audio handed to it in one go
# (faster-whisper builds the mel spectrogram for the whole array at once):
# measured ~2.4 GB peak for a 40-minute stream, ~11 GB extrapolated for four
# hours. Feeding fixed-size windows keeps the peak flat (~1 GB) no matter how
# long the livestream is.
CHUNK_SECONDS = 600
# Each window is cut at the quietest 100 ms inside this look-ahead, so a word
# is almost never split between two windows.
CUT_SEARCH_SECONDS = 30
# Speech windows decoded at once in "fast" mode.
FAST_BATCH_SIZE = 8


def _ffmpeg_audio_cmd(video_path: str | Path) -> list[str]:
    ffmpeg = config.find_binary("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg not found - install FFmpeg and add it to PATH, or set "
            "LTS_FFMPEG_DIR, or paste/import the transcript manually."
        )
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-f", "f32le", "-",
    ]


def decode_audio_to_array(video_path: str | Path) -> np.ndarray:
    """Decode a whole file to mono 16 kHz float32 (short files / tests only).

    Long recordings go through iter_audio_chunks() instead, which never holds
    more than one window in memory.
    """
    proc = subprocess.run(_ffmpeg_audio_cmd(video_path), capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype=np.float32)


def _read_exact(stream, size: int) -> bytes:
    """Read up to `size` bytes from a pipe (pipes return short reads)."""
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        data = stream.read(remaining)
        if not data:
            break
        parts.append(data)
        remaining -= len(data)
    return b"".join(parts)


def quiet_cut_index(audio: np.ndarray, earliest: int, window: int = SAMPLE_RATE // 10) -> int:
    """Index of the quietest `window` (by RMS) at or after `earliest`."""
    tail = audio[earliest:]
    count = tail.size // window
    if count <= 1:
        return audio.size
    frames = tail[: count * window].reshape(count, window)
    rms = np.sqrt(np.mean(np.square(frames, dtype=np.float32), axis=1))
    best = int(np.argmin(rms))
    return earliest + best * window + window // 2


def iter_audio_chunks(
    video_path: str | Path,
    chunk_seconds: float = CHUNK_SECONDS,
    search_seconds: float = CUT_SEARCH_SECONDS,
):
    """Stream the soundtrack from FFmpeg and yield (offset_seconds, chunk).

    Only one chunk (+ look-ahead) is ever resident: ~40 MB for 10 minutes,
    whatever the recording length.
    """
    chunk_samples = max(SAMPLE_RATE, int(chunk_seconds * SAMPLE_RATE))
    search_samples = max(SAMPLE_RATE, int(search_seconds * SAMPLE_RATE))
    proc = subprocess.Popen(
        _ffmpeg_audio_cmd(video_path), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    offset = 0
    buffer = np.empty(0, dtype=np.float32)
    try:
        assert proc.stdout is not None
        while True:
            need = chunk_samples + search_samples - buffer.size
            raw = _read_exact(proc.stdout, need * 4)
            raw = raw[: len(raw) - (len(raw) % 4)]
            fresh = np.frombuffer(raw, dtype=np.float32)
            buffer = np.concatenate([buffer, fresh]) if buffer.size else fresh.copy()
            if fresh.size < need:  # end of stream
                if buffer.size:
                    yield offset / SAMPLE_RATE, buffer
                return
            cut = quiet_cut_index(buffer, chunk_samples)
            yield offset / SAMPLE_RATE, buffer[:cut]
            offset += cut
            buffer = buffer[cut:].copy()
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill()
        proc.wait()


SPLIT_PAUSE = 0.6     # a pause this long between words ends a sentence
SPLIT_MAX_SECONDS = 9.0
SPLIT_MAX_WORDS = 24


def split_into_sentences(segments: list[dict]) -> list[dict]:
    """Break long segments into sentence-sized ones using word timings.

    Fast (batched) decoding returns ~30 s blocks; clip boundaries, captions
    and moment scoring all work per sentence, so blocks are cut at sentence
    punctuation, natural pauses, or a length cap.
    """
    out: list[dict] = []
    for segment in segments:
        words = segment.get("words") or []
        if len(words) < 2 or float(segment["end"]) - float(segment["start"]) <= SPLIT_MAX_SECONDS:
            out.append(segment)
            continue
        current: list[dict] = []

        def flush() -> None:
            if current:
                out.append({
                    "start": current[0]["start"],
                    "end": current[-1]["end"],
                    "text": " ".join(w["word"] for w in current),
                    "words": list(current),
                })
                current.clear()

        for word in words:
            if current:
                gap = float(word["start"]) - float(current[-1]["end"])
                too_long = float(word["end"]) - float(current[0]["start"]) > SPLIT_MAX_SECONDS
                if gap >= SPLIT_PAUSE or too_long or len(current) >= SPLIT_MAX_WORDS:
                    flush()
            current.append(word)
            if str(word["word"]).rstrip("\"')]").endswith((".", "!", "?")):
                flush()
        flush()
    return out


def batch_size_for_memory() -> int:
    """Fewer windows at once on low-memory PCs (each adds ~60 MB)."""
    try:
        import psutil

        if psutil.virtual_memory().available / 1024 ** 3 < 4:
            return 4
    except Exception:  # noqa: BLE001
        pass
    return FAST_BATCH_SIZE


def chunk_seconds_for_memory() -> float:
    """Smaller windows when the machine is short on free RAM."""
    try:
        import psutil

        free_gb = psutil.virtual_memory().available / 1024 ** 3
    except Exception:  # noqa: BLE001 - psutil is optional
        return CHUNK_SECONDS
    if free_gb < 2.5:
        return 180
    if free_gb < 4:
        return 300
    return CHUNK_SECONDS


def whisper_cpu_threads() -> int:
    """Leave two cores free so the browser/UI stays responsive."""
    cores = os.cpu_count() or 4
    return max(1, min(8, cores - 2))


class TranscriptionUnavailable(RuntimeError):
    """faster-whisper is not installed - the operator must continue manually."""


def available() -> dict:
    return config.whisper_available()


# Approximate download size of each faster-whisper model (first use only).
MODEL_SIZES_MB = {"tiny": 75, "base": 145, "small": 465, "medium": 1500, "large-v3": 3100}


def model_is_downloaded(model_size: str | None = None) -> bool:
    """True when the speech model is already on this computer.

    The first transcription downloads it from Hugging Face; the UI uses this
    to explain a long first "getting ready" phase.
    """
    size = model_size or config.load_settings().get("whisper_model") or "small"
    folder = config.DATA_DIR / "whisper_models" / f"models--Systran--faster-whisper-{size}"
    return any(folder.glob("snapshots/*/model.bin"))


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
        segments[-1]["words"] = synthesize_words(sentence, start, end)
        cursor = end
        if cursor >= duration:
            break
    return segments


def transcribe(
    video_path: str | Path,
    language: str = "English",
    progress_cb: Callable[[float], None] | None = None,
    project_id: int | None = None,
    duration: float | None = None,
    hotwords: str = "",
) -> tuple[str, list[dict], Path]:
    """Run faster-whisper locally.

    Returns (full_text, segments, srt_path). Raises TranscriptionUnavailable
    when the optional dependency is missing, or RuntimeError on any other
    problem so the job can store a real error message.
    """
    info = available()
    if not info.get("available"):
        raise TranscriptionUnavailable(info.get("message", "faster-whisper is not installed."))

    from faster_whisper import BatchedInferencePipeline, WhisperModel  # imported lazily on purpose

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
            cpu_threads=whisper_cpu_threads(),
            num_workers=1,
        )
    except Exception as exc:  # pragma: no cover - depends on local install
        raise RuntimeError(
            f"Could not load the Whisper model '{model_size}': {exc}. "
            "Check your faster-whisper install, or paste/import the transcript manually."
        ) from exc

    if progress_cb:
        progress_cb(0.1)

    total = float(duration or 0.0)
    if total <= 0:
        try:
            from app.services import video_service

            total = float(video_service.probe(video_path).duration or 0.0)
        except Exception:  # noqa: BLE001 - progress is cosmetic
            total = 0.0

    code = language_code(language)
    word_timestamps = bool(settings.get("whisper_word_timestamps", True))
    fast = str(settings.get("speech_mode", "fast")).lower() != "accurate"
    pipeline = BatchedInferencePipeline(model=model) if fast else None
    segments: list[dict] = []
    parts: list[str] = []
    try:
        # Audio is decoded by FFmpeg (bypasses PyAV's `metadata_errors` bug in
        # PyAV >= 14) and streamed in windows so RAM stays flat.
        for offset, audio in iter_audio_chunks(video_path, chunk_seconds_for_memory()):
            chunk_len = audio.size / SAMPLE_RATE
            if pipeline is not None:
                # 8 speech windows decoded together, greedy search.
                raw_segments, meta = pipeline.transcribe(
                    audio,
                    language=code,
                    vad_filter=True,
                    beam_size=1,
                    batch_size=batch_size_for_memory(),
                    word_timestamps=word_timestamps,
                    hotwords=hotwords or None,
                )
            else:
                raw_segments, meta = model.transcribe(
                    audio,
                    language=code,
                    vad_filter=True,
                    beam_size=5,
                    word_timestamps=word_timestamps,
                    hotwords=hotwords or None,
                )
            for seg in raw_segments:
                text = str(seg.text or "").strip()
                if not text:
                    continue
                entry = {
                    "start": round(offset + float(seg.start), 3),
                    "end": round(offset + float(seg.end), 3),
                    "text": text,
                }
                words = []
                for word in (getattr(seg, "words", None) or []):
                    token = str(getattr(word, "word", "") or "").strip()
                    if not token:
                        continue
                    words.append(
                        {
                            "start": round(offset + float(getattr(word, "start", seg.start)), 3),
                            "end": round(offset + float(getattr(word, "end", seg.end)), 3),
                            "word": token,
                        }
                    )
                entry["words"] = words or synthesize_words(text, entry["start"], entry["end"])
                segments.append(entry)
                parts.append(text)
                if progress_cb and total:
                    progress_cb(min(0.98, 0.1 + 0.88 * (entry["end"] / max(1.0, total))))
            # Taglish/auto: keep the first confident detection for the rest of
            # the stream so windows do not flip-flop between languages.
            if code is None and float(getattr(meta, "language_probability", 0) or 0) >= 0.6:
                code = getattr(meta, "language", None)
            if progress_cb and total:
                progress_cb(min(0.98, 0.1 + 0.88 * ((offset + chunk_len) / max(1.0, total))))
            del audio, raw_segments
    except Exception as exc:
        if exc.__class__.__name__ == "JobCancelled":
            raise
        raise RuntimeError(f"Transcription failed: {exc}") from exc
    finally:
        # Release the model (~0.5-1.5 GB) right away instead of waiting for
        # the next garbage collection while renders start.
        del pipeline
        del model
        gc.collect()

    segments = split_into_sentences(segments)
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
    for seg in segments:
        if not seg.get("words"):
            seg["words"] = synthesize_words(str(seg.get("text", "")), float(seg.get("start", 0)), float(seg.get("end", 0)))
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
