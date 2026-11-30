"""FFmpeg video work: probe, thumbnail metadata, vertical reframe + burn-in.

Everything runs locally with the FFmpeg binary installed on this machine.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from app import config

CROP_OFFSET = {"left": 0.0, "center": 0.5, "right": 1.0}


class VideoError(RuntimeError):
    """Raised for FFmpeg / FFprobe problems with a human readable message."""


# ----------------------------------------------------------------- probing ---


@dataclass
class VideoInfo:
    path: str = ""
    duration: float = 0.0
    width: int = 0
    height: int = 0
    size: float = 0.0
    format_name: str = ""
    video_codec: str = ""
    audio_codec: str = ""
    fps: float = 0.0
    raw: dict = field(default_factory=dict)

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width else "unknown"

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "duration": round(self.duration, 3),
            "width": self.width,
            "height": self.height,
            "size": self.size,
            "format": self.format_name,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "fps": self.fps,
            "resolution": self.resolution,
        }


def _ffprobe() -> str:
    binary = config.find_binary("ffprobe")
    if not binary:
        raise VideoError(
            "FFprobe was not found. Install FFmpeg and add it to your PATH "
            "(Windows: winget install Gyan.FFmpeg), or set LTS_FFMPEG_DIR. See README.md."
        )
    return binary


def _ffmpeg() -> str:
    binary = config.find_binary("ffmpeg")
    if not binary:
        raise VideoError(
            "FFmpeg was not found. Install FFmpeg and add it to your PATH "
            "(Windows: winget install Gyan.FFmpeg), or set LTS_FFMPEG_DIR. See README.md."
        )
    return binary


def probe(path: str | Path) -> VideoInfo:
    """Read duration/resolution/codec information with FFprobe."""
    path = Path(path)
    if not path.exists():
        raise VideoError(f"File not found: {path}")
    cmd = [
        _ffprobe(),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise VideoError("FFprobe timed out while reading this file.") from exc
    if proc.returncode != 0:
        raise VideoError(f"FFprobe could not read this file: {(proc.stderr or '').strip()[:400]}")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise VideoError("FFprobe returned unreadable output.") from exc

    fmt = data.get("format", {}) or {}
    duration = float(fmt.get("duration", 0) or 0)
    width = height = 0
    video_codec = audio_codec = ""
    fps = 0.0
    for stream in data.get("streams", []) or []:
        if stream.get("codec_type") == "video" and not video_codec:
            width = int(stream.get("width", 0) or 0)
            height = int(stream.get("height", 0) or 0)
            video_codec = stream.get("codec_name", "")
            rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
            try:
                num, den = rate.split("/")
                fps = round(float(num) / float(den), 3) if float(den) else 0.0
            except (ValueError, ZeroDivisionError):
                fps = 0.0
            if not duration:
                duration = float(stream.get("duration", 0) or 0)
        elif stream.get("codec_type") == "audio" and not audio_codec:
            audio_codec = stream.get("codec_name", "")

    return VideoInfo(
        path=str(path),
        duration=round(duration, 3),
        width=width,
        height=height,
        size=file_size(path),
        format_name=str(fmt.get("format_name", "")),
        video_codec=video_codec,
        audio_codec=audio_codec,
        fps=fps,
        raw=data,
    )


def file_size(path: Path) -> float:
    try:
        return float(Path(path).stat().st_size)
    except OSError:
        return 0.0


def validate_source_duration(duration: float) -> None:
    if duration <= 0:
        raise VideoError("Could not detect a duration for this file. Is it a valid video?")
    if duration > config.MAX_SOURCE_DURATION_SECONDS + 1:
        raise VideoError(
            f"Recording is {duration/60:.1f} minutes long. The package allows a maximum of "
            f"{config.MAX_SOURCE_DURATION_SECONDS // 60} minutes."
        )


# ------------------------------------------------------------ clip rules -----


def validate_clip_range(
    start: float,
    end: float,
    source_duration: float,
    min_duration: float = config.CLIP_MIN_DURATION,
    max_duration: float = config.CLIP_MAX_DURATION,
) -> float:
    """Validate a clip selection and return its duration.

    Raises ValueError with an operator-readable message.
    """
    try:
        start = float(start)
        end = float(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("Start and end must be numbers (seconds).") from exc
    if start < 0:
        raise ValueError("Start time cannot be negative.")
    if end <= start:
        raise ValueError("End time must be after the start time.")
    if source_duration and end > source_duration + 0.5:
        raise ValueError(
            f"End time {end:.1f}s is past the end of the recording ({source_duration:.1f}s)."
        )
    duration = end - start
    if duration < min_duration:
        raise ValueError(f"Clip is {duration:.1f}s long. Minimum clip length is {int(min_duration)}s.")
    if duration > max_duration:
        raise ValueError(f"Clip is {duration:.1f}s long. Maximum clip length is {int(max_duration)}s.")
    return round(duration, 3)


# ------------------------------------------------------- command building ----


def clip_dir_for(clip_id: int) -> Path:
    folder = config.CLIPS_DIR / f"clip_{clip_id}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def build_render_command(
    ffmpeg_bin: str,
    source: str | Path,
    start: float,
    end: float,
    output: str | Path,
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    crop_position: str = "center",
    srt_name: str | None = None,
    hook_srt_name: str | None = None,
    subtitle_font_size: int = 54,
    hook_font_size: int = 58,
    preset: str = "veryfast",
    crf: str = "20",
    audio: bool = True,
    progress: bool = True,
) -> list[str]:
    """Build the FFmpeg argv used to render one vertical clip (pure function).

    Subtitle files are referenced by *relative* file name, so the caller runs
    FFmpeg with cwd set to the clip folder. That avoids every Windows path
    escaping problem in the filtergraph parser.
    """
    start = max(0.0, float(start))
    duration = max(0.1, float(end) - start)
    frac = CROP_OFFSET.get(str(crop_position).lower(), 0.5)

    filters = [
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={width}:{height}:x='(in_w-{width})*{frac:.2f}':y='(in_h-{height})/2'",
        "setsar=1",
        f"fps={fps}",
    ]
    if srt_name:
        filters.append(
            f"subtitles={srt_name}:original_size={width}x{height}:"
            f"force_style='FontName=Arial,FontSize={subtitle_font_size},Bold=1,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00101010,BorderStyle=1,Outline=3,Shadow=0,Alignment=2,"
            "MarginV=90,MarginL=70,MarginR=70'"
        )
    if hook_srt_name:
        filters.append(
            f"subtitles={hook_srt_name}:original_size={width}x{height}:"
            f"force_style='FontName=Arial,FontSize={hook_font_size},Bold=1,PrimaryColour=&H00FFE500,"
            "OutlineColour=&H00000000,BorderStyle=3,BackColour=&HA0000000,Outline=2,Shadow=0,"
            "Alignment=1,MarginV=120,MarginL=60,MarginR=60'"
        )

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
    ]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += [
        "-i", str(source),
        "-ss", f"{start:.3f}",
        "-t", f"{duration:.3f}",
        "-map", "0:v:0?",
    ]
    if audio:
        cmd += ["-map", "0:a:0?"]
    cmd += [
        "-vf", ",".join(filters),
        "-r", str(fps),
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", str(crf),
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
        "-movflags", "+faststart",
    ]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
    cmd += [str(output)]
    return cmd


def render_clip(
    source: str | Path,
    output: str | Path,
    *,
    start: float,
    end: float,
    crop_position: str = "center",
    srt_path: Path | None = None,
    hook_srt_path: Path | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: int = config.OUTPUT_FPS,
    preset: str = "veryfast",
    crf: str = "20",
    burn_subtitles: bool = True,
    add_hook: bool = True,
    progress_cb: Callable[[float], None] | None = None,
) -> Path:
    """Render one vertical clip, reporting progress 0.0 -> 1.0.

    Raises VideoError on failure with the FFmpeg stderr tail attached.
    """
    width = width or config.OUTPUT_WIDTH
    height = height or config.OUTPUT_HEIGHT
    source = Path(source)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    if not source.exists():
        raise VideoError(f"Source recording is missing: {source}")

    srt_ok = bool(srt_path and Path(srt_path).exists())
    hook_ok = bool(hook_srt_path and Path(hook_srt_path).exists())
    # FFmpeg runs inside the folder that holds the relative .srt filenames.
    cwd = Path(srt_path).parent if (burn_subtitles and srt_ok) else output.parent
    srt_name = Path(srt_path).name if (burn_subtitles and srt_ok) else None
    hook_name = Path(hook_srt_path).name if (add_hook and hook_ok) else None

    settings = config.load_settings()
    sub_size = int(settings.get("subtitle_font_size", 54))
    hook_size = int(settings.get("hook_font_size", 58))

    cmd = build_render_command(
        config.find_binary("ffmpeg") or "ffmpeg",
        source,
        start,
        end,
        str(output),
        width=width,
        height=height,
        fps=fps,
        crop_position=crop_position,
        srt_name=srt_name,
        hook_srt_name=hook_name,
        subtitle_font_size=sub_size,
        hook_font_size=hook_size,
        preset=preset,
        crf=crf,
        progress=True,
    )

    total = max(0.1, float(end) - float(start))
    err_file = config.TEMP_DIR / f"ffmpeg_{output.stem}_{abs(hash(output)) % 99999}.log"
    err_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        with err_file.open("w", encoding="utf-8", errors="replace") as err_handle:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=err_handle,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line.startswith("out_time_ms=") or line.startswith("out_time_us="):
                    try:
                        elapsed = int(line.split("=", 1)[1]) / 1_000_000.0
                    except ValueError:
                        continue
                    if progress_cb:
                        progress_cb(min(0.99, max(0.0, elapsed / total)))
            proc.wait()
        if proc.returncode != 0:
            tail = ""
            try:
                tail = err_file.read_text(encoding="utf-8", errors="replace")[-800:].strip()
            except OSError:
                pass
            raise VideoError(f"FFmpeg failed (exit {proc.returncode}): {tail or 'no error output'}")
        if not output.exists() or output.stat().st_size == 0:
            raise VideoError("FFmpeg reported success but no video file was written.")
        if progress_cb:
            progress_cb(1.0)
        return output
    finally:
        err_file.unlink(missing_ok=True)


def render_command_for_preview(**kwargs) -> str:  # pragma: no cover - helper for Settings page
    return " ".join(build_render_command("ffmpeg", **kwargs))
