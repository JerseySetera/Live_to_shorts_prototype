"""Clip selection, approval rules and clip API actions."""

from __future__ import annotations

import pytest

from app import config
from app.models import Clip, ClipStatus, Project, ProjectStatus
from app.services import status_service
from app.services.video_service import validate_clip_range

MAX = config.MAX_SELECTED_CLIPS


def _clip(project, start, end, status=ClipStatus.CANDIDATE, title="Clip", **kw):
    pid = project if isinstance(project, int) else (project.id if project is not None else 1)
    return Clip(project_id=pid, start_time=start, end_time=end,
                status=status, title=title, **kw)


def _post_clip(client, project, start, end, title="Manual clip"):
    return client.post(
        f"/projects/{project.id}/clips",
        data={"start_time": str(start), "end_time": str(end), "title": title,
              "category": "Product benefit", "hook": "hook", "caption": "cap", "cta": "cta"},
        follow_redirects=False,
    )


# ------------------------------------------------------------- candidates ---

def test_add_candidate_valid(client, fresh_db, project):
    resp = _post_clip(client, project, 0, 30)
    assert resp.status_code == 303
    clip = fresh_db.query(Clip).one()
    assert clip.start_time == 0 and clip.end_time == 30
    assert clip.status == ClipStatus.CANDIDATE
    assert clip.origin == "manual"


@pytest.mark.parametrize("start,end,expected", [
    (0, 10, "Minimum"),        # too short
    (0, 60, "Maximum"),        # too long
    (200, 230, "past the end"),  # outside the recording
    (50, 40, "after the start"),
])
def test_add_candidate_rejects_bad_range(client, fresh_db, project, start, end, expected):
    resp = _post_clip(client, project, start, end)
    assert "err=" in resp.headers["location"]
    assert expected.replace(" ", "+") in resp.headers["location"]
    assert fresh_db.query(Clip).count() == 0


def test_add_candidate_fills_evidence_from_transcript(client, fresh_db, project, transcript):
    _post_clip(client, project, 30, 60, title="Cotton")
    clip = fresh_db.query(Clip).one()
    assert "cotton" in clip.transcript_evidence.lower()


# ------------------------------------------------------------- selection ----

def _fill_selection(client, fresh_db, project, count=MAX):
    for i in range(count):
        # 20 s clips spaced 10 s apart so every one fits inside the 180 s source
        _post_clip(client, project, i * 10, i * 10 + 20, title=f"Clip {i}")


def test_select_exactly_ten(client, fresh_db, project, transcript):
    _fill_selection(client, fresh_db, project, 12)
    clips = fresh_db.query(Clip).all()
    assert len(clips) == 12

    for clip in clips[:10]:
        resp = client.post(f"/clips/{clip.id}/action", data={"action": "select"},
                           follow_redirects=False)
        assert resp.status_code == 303

    fresh_db.expire_all()  # selections happened in another session
    assert status_service.compute_status(project, list(project.clips)) == ProjectStatus.RENDERING
    assert len(status_service.selected_clips(list(project.clips))) == 10

    # the 11th selection is refused
    resp = client.post(f"/clips/{clips[10].id}/action", data={"action": "select"},
                       follow_redirects=False)
    assert "Deselect+one+first" in resp.headers["location"]
    fresh_db.expire_all()
    assert len(status_service.selected_clips(list(project.clips))) == 10


def test_deselect_frees_a_slot(client, fresh_db, project, transcript):
    _fill_selection(client, fresh_db, project, 11)
    clips = fresh_db.query(Clip).all()
    for clip in clips[:10]:
        client.post(f"/clips/{clip.id}/action", data={"action": "select"}, follow_redirects=False)

    resp = client.post(f"/clips/{clips[10].id}/action", data={"action": "select"},
                       follow_redirects=False)
    assert "Deselect+one+first" in resp.headers["location"]

    client.post(f"/clips/{clips[0].id}/action", data={"action": "deselect"}, follow_redirects=False)
    resp = client.post(f"/clips/{clips[10].id}/action", data={"action": "select"},
                       follow_redirects=False)
    assert "Deselect+one+first" not in resp.headers["location"]
    fresh_db.expire_all()
    assert len(status_service.selected_clips(list(project.clips))) == 10


def test_auto_select(client, fresh_db, project, transcript):
    for i in range(12):
        _post_clip(client, project, i * 14, i * 14 + 16, title=f"C{i}")
    resp = client.post(f"/projects/{project.id}/clips/auto-select", follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.refresh(project)
    assert len(status_service.selected_clips(list(project.clips))) == 10


def test_reject_removes_from_delivery_set(client, fresh_db, project, transcript):
    _fill_selection(client, fresh_db, project, 10)
    clips = fresh_db.query(Clip).all()
    for clip in clips[:10]:
        client.post(f"/clips/{clip.id}/action", data={"action": "select"}, follow_redirects=False)

    resp = client.post(f"/clips/{clips[0].id}/action", data={"action": "reject"},
                       follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.expire_all()
    assert clips[0].status == ClipStatus.REJECTED
    assert len(status_service.selected_clips(list(project.clips))) == 9
    assert status_service.compute_status(project, list(project.clips)) == ProjectStatus.NEEDS_CLIP_SELECTION


# -------------------------------------------------------------- approval ----

def test_cannot_approve_before_render(client, fresh_db, project, transcript):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    client.post(f"/clips/{clip.id}/action", data={"action": "select"}, follow_redirects=False)

    resp = client.post(f"/clips/{clip.id}/action", data={"action": "approve"},
                       follow_redirects=False)
    assert "Render+this+clip+first" in resp.headers["location"]
    fresh_db.refresh(clip)
    assert clip.status == ClipStatus.SELECTED


def test_approve_requires_existing_file(client, fresh_db, project, transcript):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    clip.status = ClipStatus.RENDERED
    clip.output_path = str(config.CLIPS_DIR / "clip_999" / "missing.mp4")
    fresh_db.commit()

    resp = client.post(f"/clips/{clip.id}/action", data={"action": "approve"},
                       follow_redirects=False)
    assert "missing" in resp.headers["location"] or "Render+again" in resp.headers["location"]
    fresh_db.refresh(clip)
    assert clip.status == ClipStatus.FAILED


def test_approve_happy_path(client, fresh_db, project, transcript, tmp_path):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    out = tmp_path / "clip.mp4"
    out.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    clip.status = ClipStatus.RENDERED
    clip.output_path = str(out)
    fresh_db.commit()

    resp = client.post(f"/clips/{clip.id}/action", data={"action": "approve"},
                       follow_redirects=False)
    assert resp.status_code == 303
    fresh_db.refresh(clip)
    assert clip.status == ClipStatus.APPROVED


def test_editing_a_rendered_clip_sends_it_back_to_selected(client, fresh_db, project, transcript, tmp_path):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    out = tmp_path / "clip.mp4"
    out.write_bytes(b"data")
    clip.status = ClipStatus.APPROVED
    clip.output_path = str(out)
    fresh_db.commit()

    resp = client.post(
        f"/clips/{clip.id}/update",
        data={"start_time": "00:00:05.000", "end_time": "00:00:35.000", "title": "New title",
              "hook": "h", "caption": "c", "cta": "c", "category": "Product benefit",
              "crop_position": "left", "subtitle_enabled": "on"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    fresh_db.refresh(clip)
    assert clip.title == "New title"
    assert clip.crop_position == "left"
    assert clip.status == ClipStatus.SELECTED  # must be re-rendered and re-approved


def test_invalid_crop_is_rejected(client, fresh_db, project, transcript):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    client.post(f"/clips/{clip.id}/update",
                data={"start_time": "0", "end_time": "30", "title": "x",
                      "crop_position": "diagonal"},
                follow_redirects=False)
    fresh_db.refresh(clip)
    assert clip.crop_position == "center"


def test_delete_clip(client, fresh_db, project, transcript):
    _post_clip(client, project, 0, 30)
    clip = fresh_db.query(Clip).one()
    client.post(f"/clips/{clip.id}/delete", follow_redirects=False)
    assert fresh_db.query(Clip).count() == 0


def test_render_requires_exactly_ten(client, fresh_db, project, transcript):
    _fill_selection(client, fresh_db, project, 3)
    resp = client.post(f"/projects/{project.id}/clips/render", follow_redirects=False)
    assert "Select+exactly+10" in resp.headers["location"]


def test_selection_count_validation_is_pure():
    clips = [_clip(None, i * 45, i * 45 + 30, status=ClipStatus.SELECTED) for i in range(10)]
    assert len(status_service.selected_clips(clips)) == 10
    assert validate_clip_range(0, 30, 180) == 30.0
