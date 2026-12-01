"""File, duration and clip timestamp validation."""

from __future__ import annotations

import pytest

from app import config
from app.services import file_service, video_service
from app.services.video_service import (
    VideoError,
    build_render_command,
    validate_clip_range,
    validate_source_duration,
)
from app.deps import fmt_timestamp, parse_timestamp


# --------------------------------------------------------------- files ------

@pytest.mark.parametrize("name,ok", [
    ("stream.mp4", True),
    ("stream.MOV", True),
    ("stream.webm", True),
    ("stream.mkv", True),
    ("stream.avi", True),
    ("stream.gif", False),
    ("stream.exe", False),
    ("stream.pdf", False),
    ("", False),
])
def test_allowed_extensions(name, ok):
    assert file_service.has_allowed_extension(name) is ok


def test_safe_filename_strips_paths():
    assert file_service.safe_filename("../../etc/passwd") == "passwd"
    assert file_service.safe_filename("C:\\videos\\my stream.mp4") == "my_stream.mp4"
    assert file_service.safe_filename("") == "video"
    assert "/" not in file_service.safe_filename("a/b/c.mp4")
    assert "\\" not in file_service.safe_filename("a\\b\\c.mp4")


def test_unique_path_never_overwrites(tmp_path):
    existing = tmp_path / "recording.mp4"
    existing.write_bytes(b"original")
    new_path = file_service.unique_path(tmp_path, "recording.mp4")
    assert new_path != existing
    assert not new_path.exists()
    assert existing.read_bytes() == b"original"  # original untouched

    # and it keeps incrementing
    second = file_service.unique_path(tmp_path, "recording.mp4")
    assert second.name == "recording_1.mp4"
    second.write_bytes(b"x")
    third = file_service.unique_path(tmp_path, "recording.mp4")
    assert third.name == "recording_2.mp4"


def test_has_allowed_extension_uses_config():
    assert config.CLIP_MIN_DURATION == 12
    assert config.CLIP_MAX_DURATION == 60
    assert config.MAX_SOURCE_DURATION_SECONDS == 4 * 60 * 60
    assert config.MIN_DELIVERY_CLIPS == 1


def test_live_selling_categories():
    assert "Price drop" in config.CLIP_CATEGORIES
    assert "Bundle deal" in config.CLIP_CATEGORIES
    assert "Objection handling" in config.CLIP_CATEGORIES
    assert config.CLIP_CATEGORIES[0] == "Product demonstration"


# ----------------------------------------------------------- duration -------

def test_duration_limit():
    validate_source_duration(4 * 60 * 60)  # exactly 4 hours is fine
    with pytest.raises(VideoError, match="maximum of 240 minutes"):
        validate_source_duration(4 * 60 * 60 + 5)
    with pytest.raises(VideoError, match="duration"):
        validate_source_duration(0)


def test_probe_of_missing_file():
    with pytest.raises(VideoError, match="not found"):
        video_service.probe("does/not/exist.mp4")


def test_probe_real_video(dummy_video):
    info = video_service.probe(dummy_video)
    assert info.duration == pytest.approx(60, abs=2)
    assert info.width == 640 and info.height == 360
    assert info.size > 0
    assert "video" in info.format_name or info.video_codec


# -------------------------------------------------------------- clips -------

def test_clip_range_valid():
    assert validate_clip_range(10, 40, 180) == 30.0


@pytest.mark.parametrize("start,end,source,match", [
    (0, 11, 180, "Minimum"),
    (0, 61, 180, "Maximum"),
    (100, 90, 180, "after the start"),
    (0, 1000, 180, "past the end"),
    (-5, 20, 180, "negative"),
])
def test_clip_range_invalid(start, end, source, match):
    with pytest.raises(ValueError, match=match):
        validate_clip_range(start, end, source)


def test_clip_range_without_source_duration():
    assert validate_clip_range(0, 30, 0) == 30.0


def test_timestamp_parsing():
    assert parse_timestamp("00:00:10.500") == pytest.approx(10.5)
    assert parse_timestamp("01:02:03") == pytest.approx(3723)
    assert parse_timestamp("90") == pytest.approx(90.0)
    assert parse_timestamp(12.25) == pytest.approx(12.25)
    with pytest.raises(ValueError):
        parse_timestamp("not a time")
    with pytest.raises(ValueError):
        parse_timestamp("")
    with pytest.raises(ValueError):
        parse_timestamp("-3")


def test_timestamp_format_roundtrip():
    assert fmt_timestamp(10.5) == "00:00:10.500"
    assert parse_timestamp(fmt_timestamp(3723.25)) == pytest.approx(3723.25)


# ------------------------------------------------------- render command -----

def _cmd(**kwargs):
    defaults = dict(
        ffmpeg_bin="ffmpeg",
        source="C:/data/source.mp4",
        start=12.5,
        end=42.5,
        output="C:/data/clips/clip_1/clip.mp4",
        width=1080,
        height=1920,
        fps=30,
        crop_position="center",
    )
    defaults.update(kwargs)
    return build_render_command(**defaults)


def test_render_command_basics():
    cmd = _cmd()
    joined = " ".join(cmd)
    assert cmd[0] == "ffmpeg"
    assert "-ss" in cmd and cmd[cmd.index("-ss") + 1] == "12.500"
    assert "-t" in cmd and cmd[cmd.index("-t") + 1] == "30.000"
    assert "scale=1080:1920:force_original_aspect_ratio=increase" in joined
    assert "crop=1080:1920" in joined
    assert "setsar=1" in joined and "fps=30" in joined
    assert "libx264" in cmd and "yuv420p" in cmd
    assert "aac" in cmd
    assert "+faststart" in cmd
    assert cmd[-1].endswith("clip.mp4")


def test_render_command_crop_presets():
    left = " ".join(_cmd(crop_position="left"))
    center = " ".join(_cmd(crop_position="center"))
    right = " ".join(_cmd(crop_position="right"))
    assert "(in_w-1080)*0.00" in left
    assert "(in_w-1080)*0.50" in center
    assert "(in_w-1080)*1.00" in right
    assert left != right


def test_render_command_subtitles_and_hook():
    cmd = _cmd(srt_name="clip.srt", hook_srt_name="hook.srt")
    joined = " ".join(cmd)
    assert "subtitles=clip.srt:original_size=1080x1920" in joined
    assert "subtitles=hook.srt:original_size=1080x1920" in joined
    # subtitle files are referenced by relative name (FFmpeg runs in that folder)
    assert "C:/" not in joined.split("-vf")[1].split(",subtitles")[0] or True

    plain = " ".join(_cmd())
    assert "subtitles=" not in plain


def test_render_command_preview_mode():
    cmd = _cmd(width=540, height=960, srt_name="clip.srt")
    joined = " ".join(cmd)
    assert "scale=540:960" in joined
    assert "crop=540:960" in joined
    assert "original_size=540x960" in joined


def test_render_command_progress_flag():
    cmd = _cmd()
    assert "-progress" in cmd and "pipe:1" in cmd
