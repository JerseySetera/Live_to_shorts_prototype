"""Dashboard: real counts taken from the local SQLite database."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import render
from app.models import (
    Clip,
    ClipStatus,
    Delivery,
    JobStatus,
    ProcessingJob,
    Project,
    ProjectStatus,
)

router = APIRouter()

ACTIVE_STATUSES = [
    ProjectStatus.WAITING_UPLOAD,
    ProjectStatus.UPLOADED,
    ProjectStatus.PROCESSING,
    ProjectStatus.NEEDS_CLIP_SELECTION,
    ProjectStatus.RENDERING,
    ProjectStatus.NEEDS_REVIEW,
    ProjectStatus.READY_TO_DELIVER,
    ProjectStatus.REVISION_REQUESTED,
    ProjectStatus.FAILED,
]


@router.get("/")
def dashboard(request: Request, brand: int | None = None, db: Session = Depends(get_db)):
    """Home: every live project as a card with its next step."""
    from sqlalchemy.orm import selectinload

    from app.services import journey_service

    # A handful of queries for all cards, not several per card.
    projects = (
        db.query(Project)
        .options(selectinload(Project.clips), selectinload(Project.transcripts), selectinload(Project.client))
        .filter(Project.status != ProjectStatus.ARCHIVED)
        .filter(Project.client_id == brand if brand else True)
        .order_by(Project.updated_at.desc())
        .limit(24)
        .all()
    )
    ids = [p.id for p in projects]
    from app.models import Client

    brands = db.query(Client).order_by(Client.name.asc()).all()
    delivery_counts = dict(
        db.query(Delivery.project_id, func.count(Delivery.id))
        .filter(Delivery.project_id.in_(ids))
        .group_by(Delivery.project_id)
        .all()
    ) if ids else {}
    active: dict[int, list] = {}
    if ids:
        for job in (
            db.query(ProcessingJob)
            .filter(
                ProcessingJob.project_id.in_(ids),
                ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .order_by(ProcessingJob.created_at.asc())
        ):
            active.setdefault(job.project_id, []).append(job)
    cards = []
    for project in projects:
        thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
        cards.append({
            "project": project,
            "journey": journey_service.build(
                db, project,
                delivery_count=delivery_counts.get(project.id, 0),
                active_jobs=active.get(project.id, []),
            ),
            "thumb": int(thumb.stat().st_mtime) if thumb.exists() else 0,
        })
    # Unfinished work first, delivered projects after.
    cards.sort(key=lambda c: c["project"].status == ProjectStatus.DELIVERED)

    running = []
    jobs = (
        db.query(ProcessingJob)
        .filter(ProcessingJob.status == JobStatus.RUNNING)
        .order_by(ProcessingJob.started_at.asc())
        .limit(3)
        .all()
    )
    for job in jobs:
        project = db.get(Project, job.project_id)
        running.append({
            "project_id": job.project_id,
            "project": project.project_name if project else "Project",
            "label": journey_service.JOB_LABELS.get(job.job_type, job.job_type),
            "progress": int(round(float(job.progress or 0) * 100)),
        })

    recent_deliveries = db.query(Delivery).order_by(Delivery.created_at.desc()).limit(5).all()

    return render(
        request,
        "dashboard.html",
        {
            "page_title": "Projects",
            "cards": cards,
            "brands": brands,
            "current_brand": brand,
            "running": running,
            "recent_deliveries": recent_deliveries,
        },
    )
