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


def _crop_chain(width: int, height: int, frac: float) -> str:
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height}:x='(in_w-{width})*{frac:.2f}':y='(in_h-{height})/2',"
        "setsar=1"
    )


def _blur_pad_chain(width: int, height: int) -> str:
    """Full frame on a blurred copy of itself (keeps a held-up product intact)."""
    return (
        "split=2[bg][fg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height},boxblur=luma_radius=40:luma_power=2[bg2];"
        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos[fg2];"
        "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1"
    )


def _video_chain(layout: str, width: int, height: int, frac: float) -> str:
    layout = str(layout or "crop").lower()
    if layout == "vertical":
        return _crop_chain(width, height, 0.5)
    if layout == "blur_pad":
        return _blur_pad_chain(width, height)
    return _crop_chain(width, height, frac)


def _subtitle_filters(
    *,
    width: int,
    height: int,
    ass_name: str | None,
    srt_name: str | None,
    hook_srt_name: str | None,
    subtitle_font_size: int,
    hook_font_size: int,
) -> list[str]:
    """ASS wins over SRT; both stay supported so old renders keep working."""
    filters: list[str] = []
    if ass_name:
        filters.append(f"ass={ass_name}")
        return filters
    # Font sizes in Settings are for 1080x1920; keep them proportional in
    # 540x960 preview mode instead of covering half the frame.
    factor = max(0.25, min(1.0, float(height) / 1920.0))
    subtitle_font_size = max(10, int(round(subtitle_font_size * factor)))
    hook_font_size = max(10, int(round(hook_font_size * factor)))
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
    return filters


def _logo_overlay(logo_name: str | None, width: int) -> tuple[str, str]:
    """(source chain, overlay) for the brand logo, top-right, or ('', '').

    The logo is loaded with the ``movie`` source by relative file name (FFmpeg
    runs inside the clip folder), so no extra input or Windows path escaping.
    """
    if not logo_name:
        return "", ""
    logo_w = max(40, int(width * 0.13))
    margin = max(12, int(width * 0.037))
    top = max(30, int(width * 0.13))
    source = f"movie={logo_name},scale={logo_w}:-1,format=rgba[lg]"
    overlay = f"overlay=W-w-{margin}:{top}"
    return source, overlay


def _split_filter_complex(
    *,
    width: int,
    height: int,
    fps: int,
    extras: list[str],
    cut: str = "",
    logo_name: str | None = None,
) -> str:
    """Seller on top, product card below. Used only when an image is supplied."""
    top_h = max(2, int(round(height * 0.62 / 2.0)) * 2)
    bottom_h = max(2, height - top_h)
    logo_src, logo_overlay = _logo_overlay(logo_name, width)
    if logo_src:
        tail = ",".join([logo_overlay] + extras)
        return (
            f"[0:v]{cut}scale={width}:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={width}:{top_h},setsar=1[top];"
            f"[1:v]scale={width}:{bottom_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={width}:{bottom_h}:(ow-iw)/2:(oh-ih)/2:color=0x101010,setsar=1[bot];"
            f"[top][bot]vstack=inputs=2,fps={fps}[base];{logo_src};"
            f"[base][lg]{tail}[vout]"
        )
    tail = ",".join(["fps=%d" % fps] + extras)
    return (
        f"[0:v]{cut}scale={width}:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{top_h},setsar=1[top];"
        f"[1:v]scale={width}:{bottom_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={width}:{bottom_h}:(ow-iw)/2:(oh-ih)/2:color=0x101010,setsar=1[bot];"
        f"[top][bot]vstack=inputs=2[vstack];"
        f"[vstack]{tail}[vout]"
    )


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
    ass_name: str | None = None,
    subtitle_font_size: int = 54,
    hook_font_size: int = 58,
    preset: str = "veryfast",
    crf: str = "20",
    audio: bool = True,
    progress: bool = True,
    layout: str = "crop",
    product_image: str | None = None,
    threads: int | None = None,
    keep_ranges: list[tuple[float, float]] | None = None,
    logo_name: str | None = None,
) -> list[str]:
    """Build the FFmpeg argv used to render one vertical clip (pure function).

    Subtitle/ASS files and the split-layout product image are referenced by
    *relative* file name, so the caller runs FFmpeg with cwd set to the clip
    folder. That avoids every Windows path escaping problem in the filtergraph
    parser.
    """
    start = max(0.0, float(start))
    duration = max(0.1, float(end) - start)
    frac = CROP_OFFSET.get(str(crop_position).lower(), 0.5)
    layout = str(layout or "crop").lower()
    if layout not in ("crop", "blur_pad", "split", "vertical"):
        layout = "crop"

    extras = _subtitle_filters(
        width=width,
        height=height,
        ass_name=ass_name,
        srt_name=srt_name,
        hook_srt_name=hook_srt_name,
        subtitle_font_size=subtitle_font_size,
        hook_font_size=hook_font_size,
    )
    use_complex = layout == "split" and bool(product_image)

    # Pause removal: keep only these clip-relative ranges, back to back.
    # Video runs on the fps grid and audio is regrouped into frames of exactly
    # 1/fps (48 kHz / fps samples), so one select expression cuts both
    # streams at identical instants and lip sync cannot drift.
    cut_video = cut_audio = ""
    out_duration = duration
    if keep_ranges:
        from app.services import pause_service

        expr = pause_service.select_expression(keep_ranges)
        cut_video = f"fps={fps},select='{expr}',setpts=N/{fps}/TB,"
        samples = 48000 // fps
        cut_audio = (
            f"aresample=48000:first_pts=0,asetnsamples=n={samples}:p=0,"
            f"aselect='{expr}',asetpts=N/SR/TB"
        )
        out_duration = max(0.1, pause_service.kept_duration(keep_ranges, duration))

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
    ]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    if threads:
        # Caps decoder/encoder threads: a 4K source decoded on every core
        # holds a full set of reference frames per thread.
        cmd += ["-threads", str(int(threads))]

    if use_complex:
        # Input seek so the still image can start at 0 and loop for the clip.
        cmd += ["-ss", f"{start:.3f}", "-i", str(source), "-loop", "1", "-i", str(product_image)]
        graph = _split_filter_complex(width=width, height=height, fps=fps, extras=extras,
                                      cut=cut_video, logo_name=logo_name)
        cmd += ["-filter_complex", graph, "-map", "[vout]", "-t", f"{out_duration:.3f}"]
    else:
        # Input seeking (-ss before -i): FFmpeg jumps to the nearest keyframe
        # instead of decoding the whole recording up to the clip, and the
        # filter graph sees clip-relative timestamps, so the clip-relative
        # ASS/SRT captions line up. (Output seeking took minutes per clip on
        # a 4K source and burned captions against the source timeline.)
        # -t before -i limits what is *read*, so FFmpeg stops at the clip end
        # (with pauses removed the output is shorter than the input range).
        cmd += [
            "-ss", f"{start:.3f}",
            "-t", f"{duration:.3f}",
            "-i", str(source),
            "-map", "0:v:0?",
        ]
        chain = _video_chain(layout, width, height, frac)
        logo_src, logo_overlay = _logo_overlay(logo_name, width)
        if logo_src:
            # brand logo sits under the captions, above the video
            vf = (f"[in]{cut_video}{chain},fps={fps}[base];{logo_src};"
                  f"[base][lg]" + ",".join([logo_overlay] + extras) + "[out]")
        else:
            vf = cut_video + ",".join([chain, f"fps={fps}"] + extras)
        cmd += ["-vf", vf]

    if audio:
        cmd += ["-map", "0:a:0?"]
        if cut_audio:
            cmd += ["-af", cut_audio]
    if threads:
        # -threads before -i only covers the decoder; this one is for x264.
        cmd += ["-threads", str(int(threads))]
    cmd += [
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
    ass_path: Path | None = None,
    product_image: Path | None = None,
    layout: str = "crop",
    width: int | None = None,
    height: int | None = None,
    fps: int = config.OUTPUT_FPS,
    preset: str = "veryfast",
    crf: str = "20",
    burn_subtitles: bool = True,
    add_hook: bool = True,
    progress_cb: Callable[[float], None] | None = None,
    keep_ranges: list[tuple[float, float]] | None = None,
    logo_image: Path | None = None,
) -> Path:
    """Render one vertical clip, reporting progress 0.0 -> 1.0.

    The optional ASS file carries captions, hook, price badge, CTA and
    watermark in one overlay. SRT files remain supported for older clips.
    Raises VideoError on failure with the FFmpeg stderr tail attached.
    """
    width = width or config.OUTPUT_WIDTH
    height = height or config.OUTPUT_HEIGHT
    source = Path(source)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    if not source.exists():
        raise VideoError(f"Source recording is missing: {source}")

    ass_ok = bool(ass_path and Path(ass_path).exists())
    srt_ok = bool(srt_path and Path(srt_path).exists())
    hook_ok = bool(hook_srt_path and Path(hook_srt_path).exists())
    image_ok = bool(product_image and Path(product_image).exists())

    # FFmpeg runs inside the folder that holds the relative overlay filenames.
    if ass_ok:
        cwd = Path(ass_path).parent
    elif burn_subtitles and srt_ok:
        cwd = Path(srt_path).parent
    else:
        cwd = output.parent

    ass_name = Path(ass_path).name if ass_ok else None
    # The ASS document already contains captions/hook/badge/CTA, so SRT is
    # skipped when it is present (the .srt is still written for packaging).
    srt_name = Path(srt_path).name if (not ass_ok and burn_subtitles and srt_ok) else None
    hook_name = Path(hook_srt_path).name if (not ass_ok and add_hook and hook_ok) else None
    image_name = Path(product_image).name if image_ok else None

    settings = config.load_settings()
    sub_size = int(settings.get("subtitle_font_size", 64))
    hook_size = int(settings.get("hook_font_size", 70))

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
        ass_name=ass_name,
        product_image=image_name,
        layout=layout,
        subtitle_font_size=sub_size,
        hook_font_size=hook_size,
        preset=preset,
        crf=crf,
        progress=True,
        threads=config.worker_threads(),
        keep_ranges=keep_ranges,
        logo_name=Path(logo_image).name if logo_image and Path(logo_image).exists() else None,
    )

    total = max(0.1, float(end) - float(start))
    if keep_ranges:
        total = max(0.1, sum(b - a for a, b in keep_ranges))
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
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if line.startswith("out_time_ms=") or line.startswith("out_time_us="):
                        try:
                            elapsed = int(line.split("=", 1)[1]) / 1_000_000.0
                        except ValueError:
                            continue
                        if progress_cb:
                            progress_cb(min(0.99, max(0.0, elapsed / total)))
            except BaseException:
                # Cancelled mid-render: stop FFmpeg and drop the half file.
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                output.unlink(missing_ok=True)
                raise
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
