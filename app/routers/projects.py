"""Project + client management (create, edit, search, status, delete)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render
from app.models import (
    Clip,
    ClipStatus,
    Client,
    Delivery,
    JobStatus,
    ProcessingJob,
    Project,
    ProjectStatus,
    Transcript,
)
from app.schemas import ProjectIn, StatusChange, allowed_next_statuses
from app.services import file_service, status_service

router = APIRouter()


# --------------------------------------------------------------- helpers ----


def _parse_deadline(value: str | None) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%m/%Y", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _read_project_form(form) -> dict:
    data = {
        "project_name": str(form.get("project_name", "") or "").strip(),
        "product_category": str(form.get("product_category", "Other") or "Other").strip(),
        "product_details": str(form.get("product_details", "") or "").strip(),
        "language": str(form.get("language", "English") or "English").strip(),
        "deadline": _parse_deadline(str(form.get("deadline", "") or "")),
        "source_permission": form.get("source_permission") in ("on", "true", "1", "yes"),
        "music_rights_confirmed": form.get("music_rights_confirmed") in ("on", "true", "1", "yes"),
    }
    try:
        data["package_price"] = float(str(form.get("package_price", "1888") or "1888").replace(",", ""))
    except ValueError:
        data["package_price"] = config.DEFAULT_PACKAGE_PRICE
    if data["language"] not in config.LANGUAGES:
        data["language"] = "Other"
    if data["product_category"] not in config.PRODUCT_CATEGORIES:
        data["product_category"] = "Other"
    return data


def _resolve_client(db: Session, form) -> Client | None:
    """Existing client from the select, or a brand new one from the text boxes."""
    new_name = str(form.get("new_client_name", "") or "").strip()
    if new_name:
        contact = str(form.get("new_client_contact", "") or "").strip()
        client = Client(name=new_name[:200], contact=contact[:200])
        db.add(client)
        db.commit()
        db.refresh(client)
        return client
    raw_id = str(form.get("client_id", "") or "").strip()
    if raw_id.isdigit():
        client = db.get(Client, int(raw_id))
        if client is not None:
            return client
    return None


def _project_stats(db: Session, project: Project) -> dict:
    clips = list(project.clips)
    return {
        "candidates": sum(1 for c in clips if c.status == ClipStatus.CANDIDATE),
        "selected": sum(1 for c in clips if c.status in status_service.SELECTED_STATUSES),
        "rendered": sum(1 for c in clips if c.status == ClipStatus.RENDERED),
        "approved": sum(1 for c in clips if c.status == ClipStatus.APPROVED),
        "rejected": sum(1 for c in clips if c.status == ClipStatus.REJECTED),
        "failed": sum(1 for c in clips if c.status == ClipStatus.FAILED),
        "total": len(clips),
        "has_transcript": len(project.transcripts) > 0,
        "jobs_active": db.query(func.count(ProcessingJob.id))
        .filter(
            ProcessingJob.project_id == project.id,
            ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
        )
        .scalar()
        or 0,
        "deliveries": db.query(Delivery).filter(Delivery.project_id == project.id)
        .order_by(Delivery.created_at.desc())
        .all(),
    }


# ----------------------------------------------------------------- pages ----


@router.get("/projects")
def projects_page(
    request: Request,
    q: str = "",
    status: str = "",
    db: Session = Depends(get_db),
):
    query = db.query(Project)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                Project.project_name.ilike(like),
                Project.product_category.ilike(like),
                Project.product_details.ilike(like),
            )
        )
    if status:
        query = query.filter(Project.status == status)
    projects = query.order_by(Project.updated_at.desc()).all()
    clients = db.query(Client).order_by(Client.name.asc()).all()

    return render(
        request,
        "projects.html",
        {
            "page_title": "Projects",
            "projects": projects,
            "clients": clients,
            "statuses": config_status_list(),
            "current_q": q,
            "current_status": status,
            "categories": config.PRODUCT_CATEGORIES,
            "languages": config.LANGUAGES,
            "default_price": config.DEFAULT_PACKAGE_PRICE,
        },
    )


def config_status_list():
    from app.models import PROJECT_STATUSES

    return PROJECT_STATUSES


@router.get("/projects/new")
def new_project_page(request: Request, db: Session = Depends(get_db)):
    clients = db.query(Client).order_by(Client.name.asc()).all()
    return render(
        request,
        "projects.html",
        {
            "page_title": "New project",
            "projects": [],
            "clients": clients,
            "statuses": config_status_list(),
            "current_q": "",
            "current_status": "",
            "categories": config.PRODUCT_CATEGORIES,
            "languages": config.LANGUAGES,
            "default_price": config.DEFAULT_PACKAGE_PRICE,
            "focus_new": True,
        },
    )


@router.get("/projects/{project_id}")
def project_detail(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    stats = _project_stats(db, project)
    jobs = (
        db.query(ProcessingJob)
        .filter(ProcessingJob.project_id == project.id)
        .order_by(ProcessingJob.created_at.desc())
        .limit(25)
        .all()
    )
    clients = db.query(Client).order_by(Client.name.asc()).all()
    thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
    transcript = project.transcript

    return render(
        request,
        "project_detail.html",
        {
            "page_title": project.project_name,
            "project": project,
            "stats": stats,
            "jobs": jobs,
            "clients": clients,
            "categories": config.PRODUCT_CATEGORIES,
            "languages": config.LANGUAGES,
            "thumb_exists": thumb.exists(),
            "transcript": transcript,
            "transcript_preview": (transcript.transcript_text[:1500] + "...")
            if transcript and len(transcript.transcript_text) > 1500
            else (transcript.transcript_text if transcript else ""),
            "next_statuses": status_service.next_statuses(project.status),
            "clips": sorted(project.clips, key=lambda c: (c.sort_order, c.start_time)),
            "ffmpeg": config.ffmpeg_info(),
        },
    )


# ------------------------------------------------------------ CRUD actions --


@router.post("/projects")
async def create_project(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    data = _read_project_form(form)
    if not data["project_name"]:
        return redirect_with("/projects", err="Project name is required.", anchor="new-project")

    client = _resolve_client(db, form)
    project = Project(
        client_id=client.id if client else None,
        status=ProjectStatus.DRAFT,
        **data,
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project.id}",
        msg=f"Project '{project.project_name}' created.",
    )


@router.post("/projects/{project_id}")
async def update_project(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    data = _read_project_form(form)
    if not data["project_name"]:
        return redirect_with(f"/projects/{project_id}", err="Project name cannot be empty.")

    client = _resolve_client(db, form)
    if client is not None:
        project.client_id = client.id
    elif str(form.get("client_id", "") or "").strip() == "clear":
        project.client_id = None
    elif str(form.get("client_id", "") or "").strip().isdigit():
        project.client_id = int(str(form.get("client_id")))

    for key, value in data.items():
        setattr(project, key, value)
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    status_service.sync_status(db, project)
    return redirect_with(f"/projects/{project_id}", msg="Project updated.")


@router.post("/projects/{project_id}/status")
async def change_status(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    target = str(form.get("status", "") or "")
    try:
        StatusChange(status=target)
        status_service.transition(db, project, target)
    except (ValueError, status_service.InvalidTransition) as exc:
        return redirect_with(f"/projects/{project_id}", err=str(exc))
    return redirect_with(f"/projects/{project_id}", msg=f"Status set to {target}.")


@router.post("/projects/{project_id}/delete")
async def delete_project(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    name = project.project_name

    # remove local files belonging to this project before deleting the row
    file_service.delete_path(config.UPLOADS_DIR / f"project_{project_id}")
    file_service.delete_path(config.THUMBNAILS_DIR / f"project_{project_id}.jpg")
    file_service.delete_path(config.TRANSCRIPTS_DIR / f"project_{project_id}.srt")
    for clip in list(project.clips):
        file_service.delete_path(config.CLIPS_DIR / f"clip_{clip.id}")
    for delivery in list(project.deliveries):
        file_service.delete_path(delivery.zip_path)

    db.delete(project)
    db.commit()
    return redirect_with("/projects", msg=f"Project '{name}' and its local files were deleted.")


# ----------------------------------------------------------------- API ------

@router.get("/api/projects")
def api_projects(db: Session = Depends(get_db)):
    rows = db.query(Project).order_by(Project.updated_at.desc()).all()
    return [
        {
            "id": p.id,
            "name": p.project_name,
            "status": p.status,
            "client": p.client.name if p.client else None,
            "language": p.language,
            "package_price": p.package_price,
            "source_duration": p.source_duration,
            "created_at": p.created_at.isoformat(),
        }
        for p in rows
    ]


@router.get("/api/projects/{project_id}")
def api_project(project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    return {
        "id": project.id,
        "name": project.project_name,
        "status": project.status,
        "allowed_transitions": allowed_next_statuses(project.status),
        "source_duration": project.source_duration,
        "has_source": bool(project.source_video_path),
        "has_transcript": bool(project.transcripts),
        "clips": [
            {
                "id": c.id,
                "start": c.start_time,
                "end": c.end_time,
                "status": c.status,
                "title": c.title,
                "crop": c.crop_position,
            }
            for c in project.clips
        ],
    }
