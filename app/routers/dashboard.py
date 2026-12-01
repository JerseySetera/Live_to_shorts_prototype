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
def dashboard(request: Request, db: Session = Depends(get_db)):
    total_projects = db.query(func.count(Project.id)).scalar() or 0
    active_projects = (
        db.query(func.count(Project.id)).filter(Project.status.in_(ACTIVE_STATUSES)).scalar() or 0
    )
    videos_generated = (
        db.query(func.count(Clip.id))
        .filter(Clip.status.in_([ClipStatus.RENDERED, ClipStatus.APPROVED]))
        .scalar()
        or 0
    )
    awaiting_approval = (
        db.query(func.count(Clip.id)).filter(Clip.status == ClipStatus.RENDERED).scalar() or 0
    )
    approved_clips = db.query(func.count(Clip.id)).filter(Clip.status == ClipStatus.APPROVED).scalar() or 0
    deliveries = db.query(func.count(Delivery.id)).scalar() or 0
    delivered_projects = (
        db.query(func.count(Project.id)).filter(Project.status == ProjectStatus.DELIVERED).scalar() or 0
    )

    recent_projects = (
        db.query(Project).order_by(Project.updated_at.desc()).limit(6).all()
    )
    pending_jobs = (
        db.query(ProcessingJob)
        .filter(ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
        .order_by(ProcessingJob.created_at.asc())
        .limit(8)
        .all()
    )
    recent_jobs = (
        db.query(ProcessingJob)
        .filter(ProcessingJob.status.in_([JobStatus.FAILED, JobStatus.COMPLETED]))
        .order_by(ProcessingJob.completed_at.desc())
        .limit(5)
        .all()
    )

    stats = {
        "total_projects": total_projects,
        "active_projects": active_projects,
        "videos_generated": videos_generated,
        "awaiting_approval": awaiting_approval,
        "approved_clips": approved_clips,
        "deliveries": deliveries,
        "delivered_projects": delivered_projects,
    }

    return render(
        request,
        "dashboard.html",
        {
            "stats": stats,
            "recent_projects": recent_projects,
            "pending_jobs": pending_jobs,
            "recent_jobs": recent_jobs,
            "page_title": "Dashboard",
            "min_delivery": config.MIN_DELIVERY_CLIPS,
            "target_count": config.CLIP_TARGET_COUNT,
            "quality_bar": config.quality_bar(),
        },
    )
