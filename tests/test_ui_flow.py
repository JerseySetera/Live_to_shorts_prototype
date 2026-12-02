"""Simplified UI: the 4-step journey, one-click Find clips, and page guards."""

from __future__ import annotations

import json

from app import config
from app.models import Clip, ClipStatus, Delivery, JobStatus, ProcessingJob, Project, ProjectStatus
from app.services import job_service, journey_service


def _states(db, project):
    db.refresh(project)
    j = journey_service.build(db, project)
    return [s.state for s in j.steps], j.action


def _clip(db, project, status, **kw):
    clip = Clip(project_id=project.id, start_time=0, end_time=20, title="c", status=status,
                origin="analysis", **kw)
    db.add(clip)
    db.commit()
    return clip


def test_journey_without_video_asks_for_it(fresh_db, project):
    project.source_video_path = ""
    fresh_db.commit()
    states, action = _states(fresh_db, project)
    assert states == ["current", "todo", "todo", "todo"]
    assert action.label == "Add the video" and action.url.endswith("/upload")


def test_journey_with_video_offers_find_clips(fresh_db, project):
    states, action = _states(fresh_db, project)
    assert states[:2] == ["done", "current"]
    assert action.label == "Find clips" and action.method == "post"


def test_journey_shows_running_work(fresh_db, project):
    job_service.enqueue(fresh_db, project.id, "transcribe")
    states, action = _states(fresh_db, project)
    assert states[1] == "running" and action.busy


def test_journey_review_then_deliver(fresh_db, project):
    _clip(fresh_db, project, ClipStatus.CANDIDATE)
    states, action = _states(fresh_db, project)
    assert states[:3] == ["done", "done", "current"] and action.label == "Choose clips"

    chosen = _clip(fresh_db, project, ClipStatus.SELECTED)
    assert _states(fresh_db, project)[1].label == "Review clips"

    chosen.status = ClipStatus.RENDERED
    fresh_db.commit()
    assert _states(fresh_db, project)[1].label == "Check rendered clips"

    chosen.status = ClipStatus.APPROVED
    fresh_db.commit()
    states, action = _states(fresh_db, project)
    assert states == ["done", "done", "done", "current"]
    assert action.label == "Build delivery ZIP" and action.method == "post"

    fresh_db.add(Delivery(project_id=project.id, zip_path="x.zip", zip_size=1, clip_count=1))
    project.status = ProjectStatus.DELIVERED
    fresh_db.commit()
    states, action = _states(fresh_db, project)
    assert states == ["done"] * 4 and action.url == "/deliveries"


def test_find_clips_chains_transcribe_into_analysis(client, fresh_db, project, monkeypatch):
    from app.services import transcription_service

    monkeypatch.setattr(transcription_service, "available", lambda: {"available": True})
    resp = client.post(f"/projects/{project.id}/find-clips", follow_redirects=False)
    assert resp.status_code == 303 and "msg=" in resp.headers["location"]
    job = fresh_db.query(ProcessingJob).one()
    assert job.job_type == "transcribe" and json.loads(job.payload_json)["then_analyze"] is True

    # when the transcription finishes, the analysis is queued by itself
    monkeypatch.setitem(job_service.HANDLERS, "transcribe", lambda job, db, progress: None)
    job_service.run_job(job_service.claim_next_job())
    types = [j.job_type for j in fresh_db.query(ProcessingJob).order_by(ProcessingJob.id).all()]
    assert types == ["transcribe", "analyze"]


def test_find_clips_with_transcript_goes_straight_to_analysis(client, fresh_db, project, transcript):
    client.post(f"/projects/{project.id}/find-clips", follow_redirects=False)
    assert [j.job_type for j in fresh_db.query(ProcessingJob).all()] == ["analyze"]


def test_find_clips_without_video_sends_you_to_upload(client, fresh_db, project):
    project.source_video_path = ""
    fresh_db.commit()
    resp = client.post(f"/projects/{project.id}/find-clips", follow_redirects=False)
    assert "/upload" in resp.headers["location"]


def test_new_project_goes_straight_to_adding_the_video(client, fresh_db):
    resp = client.post("/projects", data={"project_name": "Live 1", "source_permission": "on",
                                          "music_rights_confirmed": "on"}, follow_redirects=False)
    assert resp.headers["location"].startswith("/projects/1/upload")


def test_project_page_shows_one_next_step(client, fresh_db, project):
    page = client.get(f"/projects/{project.id}").text
    assert 'class="next-panel"' in page and "Find clips" in page
    assert page.count('class="track-step') == 4


def test_review_page_keeps_apostrophes_intact(client, fresh_db, project):
    _clip(fresh_db, project, ClipStatus.SELECTED, cta="We'll check stock & reply")
    page = client.get(f"/projects/{project.id}/clips").text
    assert "We&#39;ll check stock &amp; reply" in page or "We&#x27;ll check stock &amp; reply" in page
    assert "&amp;#" not in page  # never double-escaped


def test_settings_save_keeps_the_local_ai_switch(client):
    before = config.load_settings()
    try:
        page = client.get("/settings").text
        assert 'name="ollama_enabled"' in page
        client.post("/settings", data={"ollama_enabled": "on", "llm_rerank": "on"})
        assert config.load_settings()["ollama_enabled"] is True
    finally:
        config.save_settings(before)


def test_a_failing_page_shows_an_error_instead_of_looping(fresh_db, project, monkeypatch):
    """A GET that crashes used to redirect to itself with ?err=..., forever."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.routers import deliveries

    project.status = ProjectStatus.READY_TO_DELIVER
    fresh_db.commit()
    _clip(fresh_db, project, ClipStatus.APPROVED)
    monkeypatch.setattr(deliveries.status_service, "SELECTED_STATUSES", None)  # break the page
    with TestClient(app, raise_server_exceptions=False) as c:
        resp = c.get("/deliveries", follow_redirects=False)
    assert resp.status_code == 500
    assert "couldn't load" in resp.text and "href='/'" in resp.text
