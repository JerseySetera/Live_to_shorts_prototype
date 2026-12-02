"""Long-recording safety: bounded memory, fast seeking, stoppable jobs,
large-file intake. These guard the fixes that let a 4-hour 4K livestream run
on an ordinary 16 GB laptop."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from app import config
from app.models import Clip, ClipStatus, JobStatus, ProcessingJob, Project
from app.services import file_service, job_service, signal_service, transcription_service, video_service


# ------------------------------------------------------------ transcription --


def test_quiet_cut_picks_the_silent_gap():
    sr = transcription_service.SAMPLE_RATE
    audio = np.full(sr * 10, 0.5, dtype=np.float32)
    audio[int(sr * 7.0): int(sr * 7.3)] = 0.0  # a pause between words
    cut = transcription_service.quiet_cut_index(audio, earliest=sr * 5)
    assert sr * 7.0 <= cut <= sr * 7.3


def test_quiet_cut_with_no_room_returns_the_end():
    audio = np.ones(100, dtype=np.float32)
    assert transcription_service.quiet_cut_index(audio, earliest=90) == 100


def test_audio_chunks_cover_the_whole_recording_without_gaps(dummy_video):
    sr = transcription_service.SAMPLE_RATE
    chunks = list(transcription_service.iter_audio_chunks(dummy_video, chunk_seconds=15, search_seconds=3))
    assert len(chunks) >= 3  # 60 s recording, 15 s windows
    expected_offset = 0.0
    for offset, audio in chunks:
        assert offset == pytest.approx(expected_offset, abs=1e-6)
        # no window is longer than chunk + look-ahead: memory stays bounded
        assert audio.size <= (15 + 3) * sr
        expected_offset += audio.size / sr
    assert expected_offset == pytest.approx(60.0, abs=0.2)


import pytest as _pytest


@_pytest.mark.parametrize("mode, beam, batched", [("fast", 1, True), ("accurate", 5, False)])
def test_transcribe_offsets_each_window(monkeypatch, tmp_path, mode, beam, batched):
    """Segments from later windows land at their real position in the stream,
    in both speech modes (fast = batched greedy, accurate = beam search)."""
    monkeypatch.setattr(config, "load_settings", lambda: {**config.DEFAULT_SETTINGS, "speech_mode": mode})
    sr = transcription_service.SAMPLE_RATE

    def fake_chunks(_path, _seconds):
        yield 0.0, np.zeros(sr * 10, dtype=np.float32)
        yield 10.0, np.zeros(sr * 10, dtype=np.float32)

    class Word:
        def __init__(self, s, e, w):
            self.start, self.end, self.word = s, e, w

    class Seg:
        def __init__(self, s, e, t):
            self.start, self.end, self.text = s, e, t
            self.words = [Word(s, e, t)]

    class Meta:
        language = "tl"
        language_probability = 0.9
        duration = 10.0

    calls = []

    class FakeModel:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, audio, language=None, **kwargs):
            calls.append(language)
            used.append((kwargs.get("beam_size"), "batch_size" in kwargs))
            return iter([Seg(1.0, 2.0, "hello")]), Meta()

    used = []

    class FakeBatched:
        def __init__(self, model):
            self.model = model

        def transcribe(self, audio, **kwargs):
            return self.model.transcribe(audio, **kwargs)

    import faster_whisper

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    monkeypatch.setattr(faster_whisper, "BatchedInferencePipeline", FakeBatched)
    monkeypatch.setattr(transcription_service, "iter_audio_chunks", fake_chunks)
    monkeypatch.setattr(transcription_service, "available", lambda: {"available": True})

    _, segments, _ = transcription_service.transcribe(
        tmp_path / "x.mp4", language="Taglish", duration=20.0
    )
    assert [s["start"] for s in segments] == [1.0, 11.0]
    assert segments[1]["words"][0]["start"] == 11.0
    # Taglish auto-detects once, then stays on the confident language
    assert calls == [None, "tl"]
    assert used == [(beam, batched), (beam, batched)]


# ----------------------------------------------------------------- visual ---


def test_visual_command_skips_b_frames_and_caps_threads():
    cmd = signal_service.build_visual_command("ffmpeg", "in.mp4", threads=4)
    assert cmd[cmd.index("-skip_frame") + 1] == "bidir"
    assert cmd[cmd.index("-threads") + 1] == "4"
    assert cmd.index("-skip_frame") < cmd.index("-i")
    assert "-vf" in cmd and "-hwaccel" not in cmd


def test_visual_command_writes_a_review_proxy_in_the_same_pass():
    cmd = signal_service.build_visual_command("ffmpeg", "in.mp4", hwaccel="cuda", proxy_path="p.mp4")
    joined = " ".join(cmd)
    assert cmd[cmd.index("-hwaccel") + 1] == "cuda"
    assert "split=2" in joined and "[sig]" in joined and "[px]" in joined
    assert "libx264" in cmd and cmd[-1] == "p.mp4"


def test_visual_pass_produces_signals_and_proxy(dummy_video, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "hw_decode_accel", lambda: None)
    proxy = tmp_path / "proxy.mp4"
    result = signal_service.analyze_visual(dummy_video, 60.0, proxy_path=proxy)
    assert result["available"] is True
    assert len(result["motion"]) == 60
    assert result["proxy"] == str(proxy)
    info = video_service.probe(proxy)
    assert max(info.width, info.height) <= 960 and min(info.width, info.height) == 540
    assert not list(tmp_path.glob("*.partial.mp4"))


def test_visual_pass_falls_back_to_cpu_when_gpu_decode_fails(dummy_video, monkeypatch):
    monkeypatch.setattr(config, "hw_decode_accel", lambda: "no_such_hwaccel")
    result = signal_service.analyze_visual(dummy_video, 60.0)
    assert result["available"] is True


# ----------------------------------------------------------------- render ---


def _cmd(**kw):
    args = dict(ffmpeg_bin="ffmpeg", source="s.mp4", start=3600.0, end=3630.0, output="o.mp4")
    args.update(kw)
    return video_service.build_render_command(**args)


def test_render_seeks_on_the_input_not_the_output():
    cmd = _cmd()
    assert cmd.index("-ss") < cmd.index("-i"), "output seeking decodes the whole recording"


def test_render_caps_threads():
    cmd = _cmd(threads=6)
    assert cmd.count("-threads") == 2  # decoder + encoder
    assert cmd[cmd.index("-threads") + 1] == "6"


def test_preview_mode_scales_srt_fonts():
    joined = " ".join(_cmd(width=540, height=960, srt_name="clip.srt", subtitle_font_size=64))
    assert "FontSize=32" in joined


def _gray_frame(path: Path, at: float) -> np.ndarray:
    out = subprocess.run(
        [config.find_binary("ffmpeg"), "-v", "error", "-ss", str(at), "-i", str(path),
         "-frames:v", "1", "-vf", "scale=90:160,format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=120,
    ).stdout
    return np.frombuffer(out, dtype=np.uint8).astype(np.float32)


def test_captions_are_burned_for_clips_late_in_the_recording(dummy_video, tmp_path):
    """Regression: with output seeking, clip-relative captions never appeared."""
    srt = tmp_path / "clip.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:10,000\nWWWWWWWW WWWWWWWW WWWWWWWW\n", encoding="utf-8")
    plain = tmp_path / "plain.mp4"
    captioned = tmp_path / "captioned.mp4"
    common = dict(start=40.0, end=52.0, width=270, height=480, progress=False)
    ffmpeg = config.find_binary("ffmpeg")
    subprocess.run(video_service.build_render_command(ffmpeg, dummy_video, output=str(plain), **common),
                   cwd=tmp_path, check=True, capture_output=True, timeout=300)
    subprocess.run(video_service.build_render_command(ffmpeg, dummy_video, output=str(captioned),
                                                      srt_name="clip.srt", **common),
                   cwd=tmp_path, check=True, capture_output=True, timeout=300)
    diff = float(np.mean(np.abs(_gray_frame(plain, 2.0) - _gray_frame(captioned, 2.0))))
    assert diff > 1.0, "captions were not burned into the clip"


# ------------------------------------------------------------------- jobs ---


def test_running_job_can_be_stopped(fresh_db, project, monkeypatch):
    seen = {}

    def slow_handler(job, db, progress):
        job_service.cancel(db, db.get(ProcessingJob, job.id))  # operator presses Stop
        seen["reached"] = True
        progress(0.5)  # next tick stops the job
        seen["after"] = True

    monkeypatch.setitem(job_service.HANDLERS, "transcribe", slow_handler)
    job = job_service.enqueue(fresh_db, project.id, "transcribe")
    job_id = job_service.claim_next_job()
    job_service.run_job(job_id)
    fresh_db.refresh(job)
    assert seen == {"reached": True}
    assert job.status == JobStatus.CANCELLED
    assert job_service._cancel_reason(job.id) is None  # flag cleared


def test_stopped_render_puts_the_clip_back_to_selected(fresh_db, project, monkeypatch):
    clip = Clip(project_id=project.id, start_time=0, end_time=20, title="c", status=ClipStatus.SELECTED)
    fresh_db.add(clip)
    fresh_db.commit()

    def handler(job, db, progress):
        job_service.request_cancel(job.id)
        raise video_service.VideoError("FFmpeg failed (exit 1): killed")

    monkeypatch.setitem(job_service.HANDLERS, "render_clip", handler)
    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job_service.claim_next_job())
    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    assert job.status == JobStatus.CANCELLED
    assert clip.status == ClipStatus.SELECTED


def test_long_job_with_recent_heartbeat_is_not_stalled(fresh_db, project):
    job = job_service.enqueue(fresh_db, project.id, "transcribe")
    job.status = JobStatus.RUNNING
    job.attempts = 1
    job.started_at = datetime.utcnow() - timedelta(hours=3)  # a 4 h stream
    job.heartbeat_at = datetime.utcnow() - timedelta(seconds=20)
    fresh_db.add(job)
    fresh_db.commit()
    assert job_service.claim_next_job() is None
    fresh_db.refresh(job)
    assert job.status == JobStatus.RUNNING
    assert job_service.check_running_stall(datetime.utcnow()) is None


def test_watchdog_stops_a_job_without_heartbeat(fresh_db, project, monkeypatch):
    monkeypatch.setattr(job_service, "_kill_ffmpeg_children", lambda: 0)
    job = job_service.enqueue(fresh_db, project.id, "transcribe")
    job.status = JobStatus.RUNNING
    job.started_at = datetime.utcnow() - timedelta(hours=2)
    job.heartbeat_at = datetime.utcnow() - timedelta(seconds=job_service.STALL_TIMEOUT_SECONDS + 5)
    fresh_db.add(job)
    fresh_db.commit()
    try:
        assert job_service.check_running_stall(datetime.utcnow()) == job.id
        assert job_service._cancel_reason(job.id) == "stalled"
    finally:
        job_service._clear_cancel(job.id)


def test_progress_writes_a_heartbeat(fresh_db, project, monkeypatch):
    def handler(job, db, progress):
        progress(0.3)

    monkeypatch.setitem(job_service.HANDLERS, "transcribe", handler)
    job = job_service.enqueue(fresh_db, project.id, "transcribe")
    job_service.run_job(job_service.claim_next_job())
    fresh_db.refresh(job)
    assert job.heartbeat_at is not None


# ----------------------------------------------------------------- upload ---


def test_space_problem_messages(monkeypatch):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(file_service.shutil, "disk_usage", lambda _p: usage(100 * 2**30, 0, 10 * 2**30))
    assert file_service.space_problem(1 * 2**30, config.DATA_DIR) == ""
    assert "Not enough disk space" in file_service.space_problem(9 * 2**30, config.DATA_DIR)
    assert "upload limit" in file_service.space_problem(file_service.MAX_UPLOAD_BYTES + 1, config.DATA_DIR)


def test_stream_upload_refuses_when_disk_is_full(client, project, monkeypatch):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(file_service.shutil, "disk_usage", lambda _p: usage(100, 100, 0))
    resp = client.post(f"/projects/{project.id}/upload/stream?filename=a.mp4", content=b"x" * 1000,
                       follow_redirects=False)
    assert "Not+enough+disk+space" in resp.headers["location"]


def test_streaming_upload_stores_the_file_once(client, fresh_db, project, dummy_video):
    project.source_video_path = ""
    fresh_db.add(project)
    fresh_db.commit()
    body = dummy_video.read_bytes()
    resp = client.post(
        f"/projects/{project.id}/upload/stream?filename=My%20Live.mp4",
        content=body,
        headers={"Content-Type": "application/octet-stream"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "msg=" in resp.headers["location"], resp.headers["location"]
    fresh_db.expire_all()
    stored = Path(fresh_db.get(Project, project.id).source_video_path)
    assert stored.exists() and stored.stat().st_size == len(body)
    assert stored.parent == config.UPLOADS_DIR / f"project_{project.id}"
    assert not list(stored.parent.glob(".incoming_*"))


def test_streaming_upload_rejects_bad_video(client, fresh_db, project):
    resp = client.post(
        f"/projects/{project.id}/upload/stream?filename=x.mp4",
        content=b"not a video" * 100,
        follow_redirects=False,
    )
    assert resp.status_code == 303 and "err=" in resp.headers["location"]
    assert not list((config.UPLOADS_DIR / f"project_{project.id}").glob(".incoming_*"))


def test_link_local_file_uses_it_in_place(client, fresh_db, project, dummy_video):
    resp = client.post(
        f"/projects/{project.id}/upload/link",
        data={"local_path": f'"{dummy_video}"'},  # "Copy as path" adds quotes
        follow_redirects=False,
    )
    assert resp.status_code == 303 and "msg=" in resp.headers["location"], resp.headers["location"]
    fresh_db.expire_all()
    linked = fresh_db.get(Project, project.id)
    assert Path(linked.source_video_path) == dummy_video.resolve()
    assert linked.source_duration == pytest.approx(60.0, abs=0.5)

    # The review endpoint can stream a file outside the data folder, with seeking.
    resp = client.get(f"/projects/{project.id}/source-video", headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206 and len(resp.content) == 100

    # Removing it from the project must never delete the operator's original.
    client.post(f"/projects/{project.id}/upload/remove", follow_redirects=False)
    assert dummy_video.exists()


def test_link_rejects_missing_and_relative_paths(client, project):
    for value in ("C:/definitely/not/here.mp4", "relative.mp4"):
        resp = client.post(f"/projects/{project.id}/upload/link", data={"local_path": value},
                           follow_redirects=False)
        assert "err=" in resp.headers["location"]


def test_replacing_a_linked_file_does_not_rename_it(client, fresh_db, project, dummy_video, tmp_path):
    other = tmp_path / "second.mp4"
    other.write_bytes(dummy_video.read_bytes())
    client.post(f"/projects/{project.id}/upload/link", data={"local_path": str(dummy_video)})
    client.post(f"/projects/{project.id}/upload/link", data={"local_path": str(other)})
    assert dummy_video.exists(), "a linked original must never be renamed"


def test_review_video_prefers_the_proxy(fresh_db, project, tmp_path):
    from app.deps import review_video_url

    source = tmp_path / "src.mp4"
    source.write_bytes(b"x")
    project.source_video_path = str(source)
    assert review_video_url(project) == f"/projects/{project.id}/source-video"
    proxy = file_service.proxy_path(project.id)
    proxy.write_bytes(b"x")
    try:
        # A proxy without a matching stamp (e.g. left over from the previous
        # recording because the browser had it open) is never used.
        assert review_video_url(project) == f"/projects/{project.id}/source-video"
        file_service.mark_proxy_current(project.id, source)
        assert review_video_url(project).startswith("/media/proxies/")
        # Replacing the source invalidates it, even if the file is older.
        other = tmp_path / "other.mp4"
        other.write_bytes(b"yy")
        project.source_video_path = str(other)
        assert review_video_url(project) == f"/projects/{project.id}/source-video"
    finally:
        file_service.drop_proxy(project.id)


def test_long_fast_mode_blocks_are_split_into_sentences():
    """Batched decoding returns ~30 s blocks; clips and captions need sentences."""
    words, t = [], 0.0
    for i, w in enumerate("next style guys. original 195 po. if you buy six pairs 600 lang".split()):
        words.append({"word": w, "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.35 if i != 5 else 1.5  # a long pause after "po."
    block = {"start": 0.0, "end": words[-1]["end"] + 20, "text": "x", "words": words}
    out = transcription_service.split_into_sentences([block])
    assert [s["text"] for s in out] == ["next style guys.", "original 195 po.", "if you buy six pairs 600 lang"]
    assert out[1]["start"] == words[3]["start"] and out[2]["words"][0]["word"] == "if"
    short = {"start": 0, "end": 3, "text": "hi there", "words": words[:2]}
    assert transcription_service.split_into_sentences([short]) == [short]
