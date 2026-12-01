"""Job queue: enqueue de-duplication, execution, failures, retry, restart."""

from __future__ import annotations

import json

import pytest

from app.models import Clip, ClipStatus, JobStatus, ProcessingJob, Project, ProjectStatus, Transcript
from app.services import job_service


def _job(db, project, job_type="transcribe", **kw):
    return job_service.enqueue(db, project.id, job_type, **kw)


def test_enqueue_creates_pending_job(fresh_db, project):
    job = _job(fresh_db, project)
    assert job.status == JobStatus.PENDING
    assert job.progress == 0.0
    assert job.attempts == 0
    assert job.job_type == "transcribe"


def test_enqueue_does_not_duplicate_active_jobs(fresh_db, project):
    first = _job(fresh_db, project)
    second = _job(fresh_db, project)
    assert first.id == second.id
    assert fresh_db.query(ProcessingJob).count() == 1

    # a completed job does not block a new one
    first.status = JobStatus.COMPLETED
    fresh_db.commit()
    third = _job(fresh_db, project)
    assert third.id != first.id


def test_enqueue_distinguishes_clip_jobs(fresh_db, project):
    clip_a = Clip(project_id=project.id, start_time=0, end_time=20, title="A")
    clip_b = Clip(project_id=project.id, start_time=20, end_time=40, title="B")
    fresh_db.add_all([clip_a, clip_b])
    fresh_db.commit()

    job_a = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip_a.id)
    job_b = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip_b.id)
    assert job_a.id != job_b.id


def test_claim_moves_pending_to_running(fresh_db, project):
    job = _job(fresh_db, project)
    claimed = job_service.claim_next_job()
    assert claimed == job.id

    fresh_db.refresh(job)
    assert job.status == JobStatus.RUNNING
    assert job.attempts == 1
    assert job.started_at is not None


def test_only_one_job_is_claimed_at_a_time(fresh_db, project):
    _job(fresh_db, project, "transcribe")
    _job(fresh_db, project, "highlights")
    first = job_service.claim_next_job()
    second = job_service.claim_next_job()  # the first one is still RUNNING
    assert first is not None
    assert second is None


def test_stalled_running_job_is_failed_so_the_queue_moves(fresh_db, project):
    """A RUNNING job that never finishes must not block the queue forever."""
    from datetime import datetime, timedelta

    stuck = _job(fresh_db, project)
    stuck.status = JobStatus.RUNNING
    stuck.attempts = 1
    stuck.started_at = datetime.utcnow() - timedelta(seconds=job_service.STALL_TIMEOUT_SECONDS + 60)
    fresh_db.add(stuck)
    fresh_db.commit()

    # Nothing else is queued, so nothing gets claimed - but the wedged job is
    # failed with a real message instead of blocking the worker forever.
    assert job_service.claim_next_job() is None

    fresh_db.refresh(stuck)
    assert stuck.status == JobStatus.FAILED
    assert "stuck" in stuck.error_message
    assert stuck.completed_at is not None


def test_claim_returns_none_when_empty(fresh_db, project):
    assert job_service.claim_next_job() is None


def test_transcribe_job_fails_without_source(fresh_db, project):
    job = _job(fresh_db, project)
    fresh_db.query(Project).update({Project.source_video_path: ""})
    fresh_db.commit()

    job_service.run_job(job.id)
    fresh_db.refresh(job)
    assert job.status == JobStatus.FAILED
    assert "No recording uploaded" in job.error_message
    assert job.completed_at is not None


def test_highlights_job_fails_without_transcript(fresh_db, project):
    job = _job(fresh_db, project, "highlights")
    job_service.run_job(job.id)
    fresh_db.refresh(job)
    assert job.status == JobStatus.FAILED
    assert "Transcribe" in job.error_message


def test_analyze_job_creates_live_selling_candidates(fresh_db, project, transcript):
    job = _job(
        fresh_db, project, "analyze",
        payload={"quality_bar": 0, "use_llm": False, "max_candidates": 4},
    )
    job_service.run_job(job.id)

    fresh_db.refresh(job)
    fresh_db.refresh(project)
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert job.progress == 1.0
    clips = fresh_db.query(Clip).filter(Clip.origin == "analysis").all()
    assert clips
    assert all(clip.status == ClipStatus.CANDIDATE for clip in clips)
    assert json.loads(project.analysis_json)["candidate_count"] == len(clips)


def test_legacy_highlights_job_uses_the_same_analysis(fresh_db, project, transcript):
    job = _job(
        fresh_db, project, "highlights",
        payload={"quality_bar": 0, "use_llm": False, "max_candidates": 3},
    )
    job_service.run_job(job.id)
    fresh_db.refresh(job)
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert fresh_db.query(Clip).filter(Clip.origin == "analysis").count() >= 1


def test_unknown_job_type_fails_cleanly(fresh_db, project):
    job = ProcessingJob(project_id=project.id, job_type="does-not-exist")
    fresh_db.add(job)
    fresh_db.commit()
    job_service.run_job(job.id)
    fresh_db.refresh(job)
    assert job.status == JobStatus.FAILED
    assert "Unknown job type" in job.error_message


def test_render_job_marks_clip_failed(fresh_db, project, transcript):
    clip = Clip(project_id=project.id, start_time=0, end_time=30, title="Bad clip",
                status=ClipStatus.SELECTED)
    fresh_db.add(clip)
    fresh_db.commit()
    # the source path does not exist -> FFmpeg/render must fail honestly
    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)

    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    assert job.status == JobStatus.FAILED
    assert job.error_message
    assert clip.status == ClipStatus.FAILED
    assert clip.last_error


def test_render_job_succeeds_with_real_video(fresh_db, project, transcript, dummy_video):
    project.source_video_path = str(dummy_video)
    project.source_duration = 60.0
    clip = Clip(project_id=project.id, start_time=5, end_time=25, title="Real clip",
                status=ClipStatus.SELECTED, subtitle_enabled=True, hook="Big hook",
                crop_position="center")
    fresh_db.add(clip)
    fresh_db.commit()

    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)

    from pathlib import Path

    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert clip.status == ClipStatus.RENDERED
    out = Path(clip.output_path)
    assert out.exists() and out.stat().st_size > 1000
    assert (out.with_suffix(".srt")).exists()  # subtitles were written


def test_retry_resets_failed_job(fresh_db, project):
    job = _job(fresh_db, project)
    job.status = JobStatus.FAILED
    job.error_message = "boom"
    job.attempts = 3
    fresh_db.commit()

    job_service.retry(fresh_db, job)
    fresh_db.refresh(job)
    assert job.status == JobStatus.PENDING
    assert job.error_message == ""
    assert job.completed_at is None


def test_recover_interrupted_jobs_on_restart(fresh_db, project):
    running = ProcessingJob(project_id=project.id, job_type="transcribe",
                            status=JobStatus.RUNNING, attempts=1)
    tired = ProcessingJob(project_id=project.id, job_type="highlights",
                          status=JobStatus.RUNNING, attempts=3)
    fresh_db.add_all([running, tired])
    fresh_db.commit()

    recovered = job_service.recover_interrupted(fresh_db)
    assert recovered == 2

    fresh_db.refresh(running)
    fresh_db.refresh(tired)
    assert running.status == JobStatus.PENDING          # requeued
    assert "restart" in running.error_message
    assert tired.status == JobStatus.FAILED             # attempt limit reached
    assert "attempt limit" in tired.error_message.lower()


def test_cancel_pending_job(fresh_db, project):
    job = _job(fresh_db, project)
    job_service.cancel(fresh_db, job)
    fresh_db.refresh(job)
    assert job.status == JobStatus.CANCELLED


def test_jobs_api(fresh_db, project, client):
    _job(fresh_db, project)
    payload = client.get("/api/jobs", params={"project_id": project.id}).json()
    assert len(payload) == 1
    assert payload[0]["status"] == "PENDING"
    assert payload[0]["job_type"] == "transcribe"

    job_id = payload[0]["id"]
    single = client.get(f"/api/jobs/{job_id}").json()
    assert single["id"] == job_id
    assert client.get("/api/jobs/999999").status_code == 404


def test_transcribe_job_saves_manual_segments(fresh_db, project, transcript, client):
    """Simulates the full transcript write path used by the whisper handler."""
    payload = {
        "text": transcript.transcript_text,
        "segments": json.loads(transcript.segments_json),
    }
    assert payload["segments"][0]["start"] == 0.0
    resp = client.post(f"/projects/{project.id}/transcript/manual",
                       data={"transcript_text": "Hello there. This is a test transcript."},
                       follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.refresh(project)
    assert project.transcript is not None
    assert project.transcript.origin == "manual"
    assert fresh_db.query(Transcript).count() == 1


def test_retranscribe_replaces_previous_transcript(fresh_db, project, client):
    for text in ("First version.", "Second version."):
        client.post(f"/projects/{project.id}/transcript/manual",
                    data={"transcript_text": text}, follow_redirects=False)
    fresh_db.refresh(project)
    assert fresh_db.query(Transcript).count() == 1
    assert "Second version" in project.transcript.transcript_text


def test_delete_transcript_removes_row_without_500(fresh_db, project, client):
    """Regression: deleting a transcript used to crash with
    InvalidRequestError ("Instance has been deleted") because the status sync
    re-added the just-deleted child object through the loaded relationship."""
    client.post(f"/projects/{project.id}/transcript/manual",
                data={"transcript_text": "Hello there. This is a test."},
                follow_redirects=False)
    fresh_db.refresh(project)
    assert project.transcript is not None

    resp = client.post(f"/projects/{project.id}/transcript/delete", follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.expire_all()
    assert fresh_db.query(Transcript).count() == 0
    assert fresh_db.get(Project, project.id) is not None  # project survives the sync


def test_discard_candidates_removes_only_unselected(fresh_db, project, client):
    """Same identity-map pitfall as transcript delete, on the clips relation."""
    fresh_db.add_all([
        Clip(project_id=project.id, start_time=0.0, end_time=20.0, category="Product benefit",
             title="Candidate A", status=ClipStatus.CANDIDATE, origin="manual", sort_order=1),
        Clip(project_id=project.id, start_time=30.0, end_time=50.0, category="Product benefit",
             title="Keep me", status=ClipStatus.SELECTED, origin="manual", sort_order=2),
    ])
    fresh_db.commit()

    resp = client.post(f"/projects/{project.id}/highlights/discard", follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.expire_all()
    remaining = [c.title for c in fresh_db.query(Clip).all()]
    assert remaining == ["Keep me"]


def test_transcribe_endpoint_blocks_without_whisper(fresh_db, project, client, monkeypatch):
    from app.services import transcription_service

    monkeypatch.setattr(
        transcription_service, "available",
        lambda: {"available": False, "message": "faster-whisper not installed (Test)."},
    )
    resp = client.post(f"/projects/{project.id}/transcribe", follow_redirects=False)
    assert "err=" in resp.headers["location"]
    assert fresh_db.query(ProcessingJob).count() == 0  # nothing queued on failure
