"""Project status bookkeeping: compute, sync and validated transitions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app import config
from app.models import (
    ALLOWED_TRANSITIONS,
    Clip,
    ClipStatus,
    JobStatus,
    PROJECT_STATUSES,
    ProcessingJob,
    Project,
    ProjectStatus,
)

ACTIVE_JOB_STATUSES = (JobStatus.PENDING, JobStatus.RUNNING)
RENDERABLE = (ClipStatus.RENDERED, ClipStatus.APPROVED)
SELECTED_STATUSES = (ClipStatus.SELECTED, ClipStatus.RENDERED, ClipStatus.APPROVED)

# Statuses the operator set on purpose - automatic sync leaves them alone.
MANUAL_STATUSES = {
    ProjectStatus.ARCHIVED,
    ProjectStatus.FAILED,
    ProjectStatus.DELIVERED,
}

# Canonical forward order of the automated part of the pipeline. Used when the
# computed stage cannot be reached in a single legal hop (e.g. a project that
# already has a transcript while it is still WAITING_UPLOAD): sync then walks
# forward one legal hop at a time instead of stalling.
PIPELINE_ORDER = [
    ProjectStatus.DRAFT,
    ProjectStatus.WAITING_UPLOAD,
    ProjectStatus.UPLOADED,
    ProjectStatus.PROCESSING,
    ProjectStatus.NEEDS_CLIP_SELECTION,
    ProjectStatus.RENDERING,
    ProjectStatus.NEEDS_REVIEW,
    ProjectStatus.READY_TO_DELIVER,
    ProjectStatus.DELIVERED,
    ProjectStatus.REVISION_REQUESTED,
]


class InvalidTransition(ValueError):
    pass


def selected_clips(clips: list[Clip]) -> list[Clip]:
    return [c for c in clips if c.status in SELECTED_STATUSES]


def active_jobs(db: Session, project_id: int, job_types: tuple[str, ...] | None = None) -> list[ProcessingJob]:
    query = db.query(ProcessingJob).filter(
        ProcessingJob.project_id == project_id,
        ProcessingJob.status.in_(ACTIVE_JOB_STATUSES),
    )
    if job_types:
        query = query.filter(ProcessingJob.job_type.in_(job_types))
    return query.order_by(ProcessingJob.created_at.asc()).all()


def compute_status(project: Project, clips: list[Clip], has_active_job: bool = False) -> str:
    """Pure rule function: where is this project in the pipeline right now?

    The Clips Kitty model keeps every clip that clears the quality bar, so the
    pipeline no longer demands an exact count. Selecting any number of clips
    moves the project forward; the delivery check enforces at least
    ``config.MIN_DELIVERY_CLIPS`` approved renders.
    """
    if not project.source_video_path:
        return ProjectStatus.WAITING_UPLOAD
    if not project.transcripts:
        return ProjectStatus.PROCESSING if has_active_job else ProjectStatus.UPLOADED

    chosen = selected_clips(clips)
    if len(chosen) < max(1, config.MIN_DELIVERY_CLIPS):
        return ProjectStatus.PROCESSING if has_active_job else ProjectStatus.NEEDS_CLIP_SELECTION

    if all(c.status == ClipStatus.APPROVED for c in chosen):
        return ProjectStatus.READY_TO_DELIVER
    if all(c.status in RENDERABLE for c in chosen):
        return ProjectStatus.NEEDS_REVIEW
    return ProjectStatus.RENDERING


def _next_forward(current: str, target: str) -> str | None:
    """First legal hop that moves `current` toward `target` in pipeline order."""
    order = {name: idx for idx, name in enumerate(PIPELINE_ORDER)}
    if current not in order or target not in order:
        return None
    current_idx, target_idx = order[current], order[target]
    for idx in range(current_idx + 1, target_idx + 1):
        candidate = PIPELINE_ORDER[idx]
        if candidate in ALLOWED_TRANSITIONS.get(current, set()):
            return candidate
    return None


def sync_status(db: Session, project: Project) -> str:
    """Recompute and store the status (skips operator-owned statuses).

    The computed stage is reached through legal transitions only: a direct hop
    when the rules allow it, otherwise a walk forward along the pipeline.
    """
    if project.status in MANUAL_STATUSES:
        return project.status

    changed = False
    # DRAFT means "not started yet": it only advances once the operator has
    # confirmed both rights questions.
    if project.status == ProjectStatus.DRAFT:
        if not (project.source_permission and project.music_rights_confirmed):
            return project.status
        project.status = ProjectStatus.WAITING_UPLOAD  # DRAFT -> WAITING_UPLOAD is valid
        changed = True

    has_job = bool(active_jobs(db, project.id))
    target = compute_status(project, list(project.clips), has_job)

    for _ in range(len(PROJECT_STATUSES) + 1):  # bounded: one hop per status at most
        if project.status == target:
            break
        if can_transition(project.status, target):
            project.status = target
            changed = True
            break
        nxt = _next_forward(project.status, target)
        if nxt is None:
            break
        project.status = nxt
        changed = True

    if changed:
        project.updated_at = datetime.utcnow()
        db.add(project)
        db.commit()
    return project.status


def transition(db: Session, project: Project, target: str) -> str:
    """Explicit, validated status change (raises InvalidTransition)."""
    if target not in PROJECT_STATUSES:
        raise InvalidTransition(f"Unknown status '{target}'.")
    if not can_transition(project.status, target):
        raise InvalidTransition(
            f"Cannot move from {project.status} to {target}. "
            f"Allowed: {', '.join(sorted(ALLOWED_TRANSITIONS.get(project.status, set()))) or 'none'}"
        )
    project.status = target
    db.add(project)
    db.commit()
    return project.status


def can_transition(current: str | None, target: str | None) -> bool:
    if not current or not target:
        return False
    if current == target:
        return True
    if target not in PROJECT_STATUSES:
        return False
    return target in ALLOWED_TRANSITIONS.get(current, set())


def next_statuses(current: str) -> list[str]:
    return sorted(ALLOWED_TRANSITIONS.get(current, set()))
