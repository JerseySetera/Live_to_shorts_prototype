"""Project status rules: valid transitions and automatic stage calculation."""

from __future__ import annotations

import pytest

from app.models import (
    ALLOWED_TRANSITIONS,
    PROJECT_STATUSES,
    Clip,
    ClipStatus,
    Project,
    ProjectStatus,
    Transcript,
)
from app.services import status_service
from app.services.status_service import InvalidTransition, can_transition, compute_status


def test_every_status_has_a_transition_entry():
    for status in PROJECT_STATUSES:
        assert status in ALLOWED_TRANSITIONS


def test_allowed_transitions():
    assert can_transition(ProjectStatus.DRAFT, ProjectStatus.WAITING_UPLOAD)
    assert can_transition(ProjectStatus.WAITING_UPLOAD, ProjectStatus.UPLOADED)
    assert can_transition(ProjectStatus.UPLOADED, ProjectStatus.PROCESSING)
    assert can_transition(ProjectStatus.PROCESSING, ProjectStatus.NEEDS_CLIP_SELECTION)
    assert can_transition(ProjectStatus.NEEDS_CLIP_SELECTION, ProjectStatus.RENDERING)
    assert can_transition(ProjectStatus.RENDERING, ProjectStatus.NEEDS_REVIEW)
    assert can_transition(ProjectStatus.NEEDS_REVIEW, ProjectStatus.READY_TO_DELIVER)
    assert can_transition(ProjectStatus.READY_TO_DELIVER, ProjectStatus.DELIVERED)


def test_invalid_transitions():
    assert not can_transition(ProjectStatus.DRAFT, ProjectStatus.DELIVERED)
    assert not can_transition(ProjectStatus.WAITING_UPLOAD, ProjectStatus.DELIVERED)
    assert not can_transition(ProjectStatus.ARCHIVED, ProjectStatus.DELIVERED)
    assert not can_transition(ProjectStatus.NEEDS_CLIP_SELECTION, ProjectStatus.DELIVERED)
    assert not can_transition(ProjectStatus.DELIVERED, ProjectStatus.RENDERING)
    assert not can_transition(ProjectStatus.DRAFT, None)
    assert not can_transition(None, ProjectStatus.DRAFT)
    assert not can_transition(ProjectStatus.DRAFT, "NOT_A_STATUS")


def test_same_status_is_a_noop():
    assert can_transition(ProjectStatus.DELIVERED, ProjectStatus.DELIVERED)


def test_transition_helper_rejects_illegal_moves(fresh_db, project):
    project.status = ProjectStatus.DRAFT
    fresh_db.commit()

    with pytest.raises(InvalidTransition, match="Cannot move from DRAFT to DELIVERED"):
        status_service.transition(fresh_db, project, ProjectStatus.DELIVERED)

    fresh_db.refresh(project)
    assert project.status == ProjectStatus.DRAFT

    with pytest.raises(InvalidTransition, match="Unknown status"):
        status_service.transition(fresh_db, project, "BANANA")

    status_service.transition(fresh_db, project, ProjectStatus.WAITING_UPLOAD)
    fresh_db.refresh(project)
    assert project.status == ProjectStatus.WAITING_UPLOAD


def test_next_statuses_list():
    # DRAFT only advances once the upload is confirmed (or is abandoned).
    assert status_service.next_statuses(ProjectStatus.DRAFT) == sorted(
        [ProjectStatus.WAITING_UPLOAD, ProjectStatus.ARCHIVED]
    )
    assert ProjectStatus.UPLOADED in status_service.next_statuses(ProjectStatus.WAITING_UPLOAD)
    assert ProjectStatus.ARCHIVED in status_service.next_statuses(ProjectStatus.DELIVERED)
    assert status_service.next_statuses(ProjectStatus.ARCHIVED) == [ProjectStatus.DRAFT]


# --------------------------------------------------- automatic calculation --


def _project(**kw):
    data = dict(
        project_name="P",
        status=ProjectStatus.UPLOADED,
        source_video_path="C:/data/x.mp4",
        source_duration=180.0,
        source_permission=True,
        music_rights_confirmed=True,
    )
    data.update(kw)
    return Project(**data)


def _clip(start, end, status):
    return Clip(project_id=1, start_time=start, end_time=end, status=status, title="t")


def test_compute_without_video():
    assert compute_status(_project(source_video_path=""), []) == ProjectStatus.WAITING_UPLOAD


def test_compute_without_transcript():
    p = _project()
    p.transcripts = []
    assert compute_status(p, []) == ProjectStatus.UPLOADED
    assert compute_status(p, [], has_active_job=True) == ProjectStatus.PROCESSING


def test_compute_with_transcript_but_no_selection():
    p = _project()
    p.transcripts = [Transcript(project_id=1, transcript_text="hello there")]
    assert compute_status(p, []) == ProjectStatus.NEEDS_CLIP_SELECTION
    assert compute_status(p, [], has_active_job=True) == ProjectStatus.PROCESSING


def test_compute_needs_review_and_ready():
    p = _project()
    p.transcripts = [Transcript(project_id=1, transcript_text="hello there")]
    selected = [_clip(i * 20, i * 20 + 18, ClipStatus.SELECTED) for i in range(10)]
    assert compute_status(p, selected) == ProjectStatus.RENDERING

    rendered = [_clip(i * 20, i * 20 + 18, ClipStatus.RENDERED) for i in range(10)]
    assert compute_status(p, rendered) == ProjectStatus.NEEDS_REVIEW

    approved = [_clip(i * 20, i * 20 + 18, ClipStatus.APPROVED) for i in range(10)]
    assert compute_status(p, approved) == ProjectStatus.READY_TO_DELIVER

    mixed = rendered[:3] + approved[:7]
    assert compute_status(p, mixed) == ProjectStatus.NEEDS_REVIEW


def test_compute_ready_when_remaining_clips_are_approved():
    """Only approved clips count, and one is enough: a rejected clip does not
    hold back the delivery set."""
    p = _project()
    p.transcripts = [Transcript(project_id=1, transcript_text="hello there")]
    clips = [_clip(i * 20, i * 20 + 18, ClipStatus.APPROVED) for i in range(9)]
    clips.append(_clip(180, 198, ClipStatus.REJECTED))
    assert compute_status(p, clips) == ProjectStatus.READY_TO_DELIVER


def test_compute_needs_selection_when_nothing_is_selected():
    p = _project()
    p.transcripts = [Transcript(project_id=1, transcript_text="hello there")]
    clips = [_clip(0, 18, ClipStatus.CANDIDATE), _clip(20, 38, ClipStatus.REJECTED)]
    assert compute_status(p, clips) == ProjectStatus.NEEDS_CLIP_SELECTION


def test_sync_skips_operator_owned_statuses(fresh_db, project):
    for manual in (ProjectStatus.ARCHIVED, ProjectStatus.FAILED, ProjectStatus.DELIVERED):
        project.status = manual
        fresh_db.commit()
        assert status_service.sync_status(fresh_db, project) == manual


def test_sync_promotes_draft_when_rights_confirmed(fresh_db, project):
    project.status = ProjectStatus.DRAFT
    project.source_permission = True
    project.music_rights_confirmed = True
    project.source_video_path = ""
    fresh_db.commit()
    assert status_service.sync_status(fresh_db, project) == ProjectStatus.WAITING_UPLOAD

    project.status = ProjectStatus.DRAFT
    project.source_permission = False
    fresh_db.commit()
    assert status_service.sync_status(fresh_db, project) == ProjectStatus.DRAFT


def test_sync_moves_pipeline_forward(fresh_db, project):
    project.status = ProjectStatus.WAITING_UPLOAD
    fresh_db.commit()
    assert status_service.sync_status(fresh_db, project) == ProjectStatus.UPLOADED


def test_sync_walks_to_clip_selection_when_a_transcript_exists(fresh_db, project, transcript):
    """WAITING_UPLOAD cannot jump straight to NEEDS_CLIP_SELECTION, so sync
    walks the legal hops instead of stalling."""
    project.status = ProjectStatus.WAITING_UPLOAD
    fresh_db.commit()
    assert status_service.sync_status(fresh_db, project) == ProjectStatus.NEEDS_CLIP_SELECTION


def test_selected_clips_helper():
    clips = [
        _clip(0, 20, ClipStatus.CANDIDATE),
        _clip(20, 40, ClipStatus.SELECTED),
        _clip(40, 60, ClipStatus.RENDERED),
        _clip(60, 80, ClipStatus.APPROVED),
        _clip(80, 100, ClipStatus.REJECTED),
    ]
    assert len(status_service.selected_clips(clips)) == 3
