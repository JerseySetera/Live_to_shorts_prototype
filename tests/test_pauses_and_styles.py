"""Pause removal (jump cuts) and caption/CTA style presets."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

from app import config
from app.models import Clip, ClipStatus, JobStatus, Transcript
from app.services import ass_service, job_service, pause_service, video_service


def _seg(start, end, words):
    step = (end - start) / len(words)
    return {"start": start, "end": end, "text": " ".join(words),
            "words": [{"word": w, "start": start + i * step, "end": start + (i + 1) * step}
                      for i, w in enumerate(words)]}


# A 20 s clip: speech, a 3 s pause, speech, a 0.9 s pause, speech, dead air.
CLIP = [
    _seg(0.5, 4.0, ["Next", "style", "tayo"]),
    _seg(7.0, 10.0, ["original", "price", "195"]),
    _seg(10.9, 14.0, ["six", "pairs", "600", "lang"]),
]
DURATION = 20.0


# ---------------------------------------------------------------- planning --


def test_gentle_cuts_long_pauses_only():
    keep = pause_service.plan_keep(CLIP, DURATION, mode="gentle", min_duration=5)
    assert keep is not None
    removed = DURATION - pause_service.kept_duration(keep, DURATION)
    # 3 s pause -> ~2.7 s removed, 0.9 s pause kept (< 1.2 s), tail trimmed
    assert 7.5 < removed < 9.0
    assert any(a <= 10.5 <= b for a, b in keep), "the short pause must stay"


def test_tight_also_cuts_shorter_pauses():
    gentle = pause_service.kept_duration(pause_service.plan_keep(CLIP, DURATION, mode="gentle", min_duration=5), DURATION)
    tight = pause_service.kept_duration(pause_service.plan_keep(CLIP, DURATION, mode="tight", min_duration=5), DURATION)
    assert tight < gentle


def test_breath_is_kept_around_words():
    keep = pause_service.plan_keep(CLIP, DURATION, mode="gentle", min_duration=5)
    # the word ending at 4.0 keeps ~0.15 s after it; the word at 7.0 ~0.15 s before
    assert any(abs(b - 4.15) < 0.04 for _, b in keep)
    assert any(abs(a - 6.85) < 0.04 for a, _ in keep)


def test_cut_points_sit_on_the_frame_grid():
    keep = pause_service.plan_keep(CLIP, DURATION, mode="tight", fps=30, min_duration=5)
    for a, b in keep:
        # within 1 ms of a frame boundary (select uses a 0.5 ms guard band)
        assert abs(a * 30 - round(a * 30)) < 0.03 and abs(b * 30 - round(b * 30)) < 0.03


def test_off_mode_and_no_speech_mean_no_cuts():
    assert pause_service.plan_keep(CLIP, DURATION, mode="off") is None
    assert pause_service.plan_keep([], DURATION, mode="tight") is None


def test_never_cuts_below_the_minimum_clip_length():
    assert pause_service.plan_keep(CLIP, DURATION, mode="tight", min_duration=19) is None


def test_loud_gap_is_kept():
    """A shout/cheer with no words in the pause is not dead air."""
    profile = np.full(int(DURATION * 100), 0.01, dtype=np.float32)
    for seg in CLIP:
        profile[int(seg["start"] * 100):int(seg["end"] * 100)] = 0.2
    quiet = pause_service.plan_keep(CLIP, DURATION, mode="gentle", min_duration=5, audio_profile=profile)
    profile[int(4.5 * 100):int(6.5 * 100)] = 0.3  # crowd cheering in the 3 s gap
    loud = pause_service.plan_keep(CLIP, DURATION, mode="gentle", min_duration=5, audio_profile=profile)
    assert pause_service.kept_duration(loud, DURATION) > pause_service.kept_duration(quiet, DURATION) + 2


# ----------------------------------------------------------------- remapping --


def test_remap_time_and_segments():
    keep = [(0.0, 4.0), (7.0, 10.0)]
    assert pause_service.remap_time(2.0, keep) == 2.0
    assert pause_service.remap_time(5.5, keep) == 4.0  # inside the cut -> cut point
    assert pause_service.remap_time(8.0, keep) == 5.0
    moved = pause_service.remap_segments([_seg(7.0, 10.0, ["a", "b", "c"])], keep)
    assert moved[0]["start"] == 4.0 and moved[0]["end"] == 7.0
    assert moved[0]["words"][1]["start"] == 5.0


def test_render_command_cuts_video_and_audio_identically():
    keep = [(0.0, 4.0), (7.0, 10.0)]
    cmd = video_service.build_render_command("ffmpeg", "s.mp4", 100.0, 120.0, "o.mp4", keep_ranges=keep)
    vf = cmd[cmd.index("-vf") + 1]
    af = cmd[cmd.index("-af") + 1]
    expr = pause_service.select_expression(keep)
    assert f"select='{expr}'" in vf and f"aselect='{expr}'" in af
    assert "asetnsamples=n=1600" in af  # 1/30 s audio frames at 48 kHz
    assert cmd.index("-t") < cmd.index("-i"), "read only the clip range"


# ------------------------------------------------------------- real renders --


def _probe_streams(path: Path) -> dict:
    out = subprocess.run(
        [config.find_binary("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type,duration",
         "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
    return {s["codec_type"]: float(s["duration"]) for s in json.loads(out)["streams"]}


def _render(fresh_db, project, dummy_video, *, remove_pauses=True, mode="gentle", preset=""):
    config.save_settings({"pause_removal": mode})
    project.source_video_path = str(dummy_video)
    project.source_duration = 60.0
    spoken = CLIP + [_seg(16.0, 20.0, ["comment", "mine", "na", "guys"])]
    segments = [_seg(s["start"] + 10, s["end"] + 10, [w["word"] for w in s["words"]]) for s in spoken]
    fresh_db.add(Transcript(project_id=project.id, transcript_text="x",
                            segments_json=json.dumps(segments), origin="whisper"))
    # 25 s of source: long enough to stay over the 12 s minimum after cuts
    clip = Clip(project_id=project.id, start_time=10.0, end_time=35.0, title="Deal", hook="Six pairs 600",
                price_text="₱600", offer_text="Buy 6", cta="Comment MINE", status=ClipStatus.SELECTED,
                subtitle_enabled=True, remove_pauses=remove_pauses, caption_preset=preset)
    fresh_db.add(clip)
    fresh_db.commit()
    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)
    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    return job, clip


def test_render_removes_pauses_and_keeps_av_in_sync(fresh_db, project, dummy_video, monkeypatch):
    # The test video's audio is a constant tone, which the loud-gap guard
    # (tested above) would rightly refuse to cut; test the render path alone.
    monkeypatch.setattr(pause_service, "_rms_profile", lambda *a, **k: None)
    try:
        job, clip = _render(fresh_db, project, dummy_video)
    finally:
        config.save_settings({"pause_removal": "gentle"})
    assert job.status == JobStatus.COMPLETED, job.error_message
    streams = _probe_streams(Path(clip.output_path))
    assert streams["video"] < 19.0  # 25 s of source, ~11 s of pauses removed
    assert abs(streams["video"] - streams["audio"]) < 0.05, streams
    assert abs(clip.rendered_duration - streams["video"]) < 0.1
    # captions were moved onto the shortened timeline
    srt = (Path(clip.output_path).parent / "clip.srt").read_text(encoding="utf-8")
    last = srt.strip().split("\n\n")[-1].splitlines()[1]
    end = last.split(" --> ")[1]
    h, m, rest = end.split(":")
    assert int(h) * 3600 + int(m) * 60 + float(rest.replace(",", ".")) <= clip.rendered_duration + 0.05


def test_per_clip_switch_keeps_the_original_timing(fresh_db, project, dummy_video):
    job, clip = _render(fresh_db, project, dummy_video, remove_pauses=False, preset="neon_sale")
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert abs(_probe_streams(Path(clip.output_path))["video"] - 25.0) < 0.2
    assert "Impact" in (Path(clip.output_path).parent / "clip.ass").read_text(encoding="utf-8")


# ------------------------------------------------------------------ presets --


@pytest.mark.parametrize("preset", list(ass_service.PRESETS))
def test_every_preset_builds_a_full_overlay(preset):
    doc = ass_service.build_clip_ass(CLIP, 20.0, hook="Hook 👀", price_badge="₱600",
                                     offer_text="Buy 6", cta="Comment MINE", style=preset)
    for style in ("Caption", "Hook", "Badge", "CTA"):
        assert f"Style: {style}," in doc
    assert "👀" not in doc  # emoji would burn in as empty boxes
    assert doc.upper().count("COMMENT MINE") == 1


def test_price_sticker_follows_the_hook_in_the_header():
    doc = ass_service.build_clip_ass(CLIP, 20.0, hook="Hook", price_badge="₱600")
    hook = next(l for l in doc.splitlines() if ",Hook," in l)
    badge = next(l for l in doc.splitlines() if ",Badge," in l)
    assert badge.split(",")[1] > "0:00:01.50"  # appears as the hook fades
    assert f"\\pos({ass_service.SIDE_L + 10},{ass_service.BADGE_Y})" in badge


def test_legacy_style_names_map_to_presets():
    assert ass_service.resolve_preset("karaoke") == "bold_pop"
    assert ass_service.resolve_preset("clean") == "clean_box"
    assert ass_service.resolve_preset("nope") == ass_service.DEFAULT_PRESET


def test_style_preview_endpoint_renders_png(client):
    resp = client.get("/settings/style-preview/bold_pop.png")
    if not config.find_binary("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    assert resp.status_code == 200 and resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    missing = client.get("/settings/style-preview/unknown.png", follow_redirects=False)
    assert missing.status_code in (303, 404)  # pages redirect to the dashboard on 404


def test_settings_save_style_and_pause_mode(client):
    # The form treats unticked checkboxes as "off", so restore everything after.
    before = config.load_settings()
    try:
        client.post("/settings", data={"caption_style": "clean", "pause_removal": "tight"})
        saved = config.load_settings()
        assert saved["caption_style"] == "clean_box" and saved["pause_removal"] == "tight"
        client.post("/settings", data={"pause_removal": "bogus"})
        assert config.load_settings()["pause_removal"] == "tight"
    finally:
        config.save_settings(before)


def test_clip_editor_saves_preset_and_pause_switch(client, fresh_db, project):
    clip = Clip(project_id=project.id, start_time=0, end_time=20, title="c", status=ClipStatus.CANDIDATE)
    fresh_db.add(clip)
    fresh_db.commit()
    client.post(f"/clips/{clip.id}/update", data={
        "start_time": "00:00:00.000", "end_time": "00:00:20.000", "caption_preset": "minimal",
    })
    fresh_db.refresh(clip)
    assert clip.caption_preset == "minimal" and clip.remove_pauses is False
    page = client.get(f"/projects/{project.id}/clips").text
    assert 'id="f-preset"' in page and 'data-preset="minimal"' in page
