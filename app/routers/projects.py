"""Project + client management (create, edit, search, status, delete)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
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
    Product,
    Project,
    ProjectStatus,
    Transcript,
)
from app.schemas import ProjectIn, StatusChange, allowed_next_statuses
from app.services import (
    analysis_service,
    brand_service,
    chat_service,
    file_service,
    journey_service,
    status_service,
)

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
        "platform": str(form.get("platform", "TikTok Live") or "TikTok Live").strip(),
        "layout_default": str(form.get("layout_default", "crop") or "crop").strip().lower(),
        "deadline": _parse_deadline(str(form.get("deadline", "") or "")),
        "source_permission": form.get("source_permission") in ("on", "true", "1", "yes"),
        "music_rights_confirmed": form.get("music_rights_confirmed") in ("on", "true", "1", "yes"),
    }
    try:
        data["package_price"] = float(str(form.get("package_price", "1888") or "1888").replace(",", ""))
    except ValueError:
        data["package_price"] = config.DEFAULT_PACKAGE_PRICE
    raw_target = str(form.get("target_clip_count", "") or "").strip()
    if raw_target.isdigit():
        data["target_clip_count"] = max(1, min(50, int(raw_target)))
    if data["language"] not in config.LANGUAGES:
        data["language"] = "Other"
    if data["product_category"] not in config.PRODUCT_CATEGORIES:
        data["product_category"] = "Other"
    if data["platform"] not in config.PLATFORMS:
        data["platform"] = "Other"
    if data["layout_default"] not in config.CLIP_LAYOUTS:
        data["layout_default"] = "crop"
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
        "new_project.html",
        {
            "page_title": "New project",
            "clients": clients,
            "categories": config.PRODUCT_CATEGORIES,
            "languages": config.LANGUAGES,
            "platforms": config.PLATFORMS,
            "default_price": config.DEFAULT_PACKAGE_PRICE,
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
    analysis = analysis_service.summary(project)
    scores = [c.score for c in project.clips if c.score]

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
            "platforms": config.PLATFORMS,
            "layouts": config.CLIP_LAYOUTS,
            "products": sorted(project.products, key=lambda p: p.sort_order),
            "analysis": analysis,
            "min_delivery": config.MIN_DELIVERY_CLIPS,
            "target_count": config.clip_target(project.target_clip_count, project.source_duration),
            "avg_score": round(sum(scores) / len(scores), 1) if scores else 0.0,
            "thumb_exists": thumb.exists(),
            "transcript": transcript,
            "transcript_preview": (transcript.transcript_text[:1500] + "...")
            if transcript and len(transcript.transcript_text) > 1500
            else (transcript.transcript_text if transcript else ""),
            "next_statuses": status_service.next_statuses(project.status),
            "clips": sorted(project.clips, key=lambda c: (c.sort_order, c.start_time)),
            "ffmpeg": config.ffmpeg_info(),
            "journey": journey_service.build(db, project),
        },
    )


# ------------------------------------------------------------ CRUD actions --


@router.post("/projects")
async def create_project(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    data = _read_project_form(form)
    if not data["project_name"]:
        return redirect_with("/projects/new", err="Give the project a name.")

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
        f"/projects/{project.id}/upload",
        msg=f"Project '{project.project_name}' created. Now add the livestream video.",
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
    file_service.delete_path(config.CHAT_DIR / f"project_{project_id}")
    file_service.delete_path(config.PRODUCTS_DIR / f"project_{project_id}")
    file_service.delete_path(config.ANALYSIS_DIR / f"project_{project_id}.json")
    file_service.drop_proxy(project_id)
    for clip in list(project.clips):
        file_service.delete_path(config.CLIPS_DIR / f"clip_{clip.id}")
    for delivery in list(project.deliveries):
        file_service.delete_path(delivery.zip_path)

    db.delete(project)
    db.commit()
    return redirect_with("/projects", msg=f"Project '{name}' and its local files were deleted.")


# ------------------------------------------------------- product catalog ----
# The catalog gives the detector the real product name, price and offer, and
# (optional) a photo for the split layout. Everything stays under data/products.


def _product_fields(form) -> dict:
    def number(value):
        raw = str(value or "").strip()
        try:
            return max(0.0, float(raw)) if raw else None
        except ValueError:
            return None

    return {
        "name": str(form.get("name", "") or "").strip()[:160],
        "aliases": str(form.get("aliases", "") or "").strip()[:400],
        "price_text": str(form.get("price_text", "") or "").strip()[:80],
        "notes": str(form.get("notes", "") or "").strip()[:1000],
        "start_time": number(form.get("start_time")),
        "end_time": number(form.get("end_time")),
    }


async def _save_product_image(project: Project, product: Product, upload) -> None:
    if upload is None or not getattr(upload, "filename", ""):
        return
    name = file_service.safe_filename(upload.filename or "product.png")
    if not file_service.has_allowed_extension(name, config.ALLOWED_IMAGE_EXTENSIONS):
        return
    folder = config.PRODUCTS_DIR / f"project_{project.id}"
    folder.mkdir(parents=True, exist_ok=True)
    dest = file_service.unique_path(folder, f"product_{product.id}_{name}")
    temp = config.TEMP_DIR / f"product_{project.id}_{product.id}_{name}"
    try:
        await file_service.save_upload(upload, temp)
        if temp.exists() and temp.stat().st_size:
            if dest.exists():
                dest.unlink()
            temp.replace(dest)
            if product.image_path and Path(product.image_path) != dest:
                file_service.delete_path(product.image_path)
            product.image_path = str(dest)
    finally:
        await upload.close()
        file_service.delete_path(temp)


@router.post("/projects/{project_id}/products")
async def add_product(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    fields = _product_fields(form)
    if not fields["name"]:
        return redirect_with(f"/projects/{project_id}#products", err="Product name is required.")
    product = Product(project_id=project.id, sort_order=len(project.products) + 1, **fields)
    db.add(product)
    db.commit()
    db.refresh(product)
    upload: UploadFile | None = form.get("image_file")  # type: ignore[assignment]
    await _save_product_image(project, product, upload)
    db.add(product)
    db.commit()
    return redirect_with(
        f"/projects/{project_id}#products", msg=f"Product added: {product.name}."
    )


@router.post("/projects/{project_id}/products/{product_id}/update")
async def update_product(request: Request, project_id: int, product_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    product = db.get(Product, product_id)
    if product is None or product.project_id != project.id:
        return redirect_with(f"/projects/{project_id}#products", err="Product not found.")
    form = await request.form()
    for key, value in _product_fields(form).items():
        setattr(product, key, value)
    db.add(product)
    db.commit()
    upload: UploadFile | None = form.get("image_file")  # type: ignore[assignment]
    await _save_product_image(project, product, upload)
    db.add(product)
    db.commit()
    db.refresh(project)
    stale = [cid for cid, _ in brand_service.stale_clips(project).items()]
    if stale:
        return redirect_with(
            f"/projects/{project_id}/clips",
            msg=f"Product updated: {product.name}. {len(stale)} clip(s) still show the old price; "
            "press 'Update old prices'.",
        )
    return redirect_with(
        f"/projects/{project_id}#products", msg=f"Product updated: {product.name}."
    )


@router.post("/projects/{project_id}/products/{product_id}/delete")
def delete_product(request: Request, project_id: int, product_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    product = db.get(Product, product_id)
    if product is None or product.project_id != project.id:
        return redirect_with(f"/projects/{project_id}#products", err="Product not found.")
    file_service.delete_path(product.image_path)
    db.delete(product)
    db.commit()
    return redirect_with(f"/projects/{project_id}#products", msg="Product removed.")


# ------------------------------------------------------------- chat replay --


@router.post("/projects/{project_id}/chat")
async def upload_chat(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    upload: UploadFile | None = form.get("chat_file")  # type: ignore[assignment]
    if upload is None or not getattr(upload, "filename", ""):
        return redirect_with(f"/projects/{project_id}#chat", err="Choose a chat export first.")
    name = file_service.safe_filename(upload.filename or "chat.csv")
    if not file_service.has_allowed_extension(name, config.ALLOWED_CHAT_EXTENSIONS):
        return redirect_with(
            f"/projects/{project_id}#chat",
            err="Chat replay must be .csv, .txt, .json or .jsonl.",
        )
    folder = config.CHAT_DIR / f"project_{project.id}"
    folder.mkdir(parents=True, exist_ok=True)
    dest = file_service.unique_path(folder, name)
    try:
        await file_service.save_upload(upload, dest)
    finally:
        await upload.close()
    try:
        content = dest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    messages = chat_service.parse_chat(
        content, filename=dest.name, duration=float(project.source_duration or 0.0)
    )
    if not messages:
        file_service.delete_path(dest)
        return redirect_with(
            f"/projects/{project_id}#chat",
            err="No chat messages could be read from that file.",
        )
    if project.chat_path and Path(project.chat_path) != dest:
        file_service.delete_path(project.chat_path)
    project.chat_path = str(dest)
    project.chat_count = len(messages)
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    return redirect_with(
        f"/projects/{project_id}#chat", msg=f"Chat replay imported: {len(messages)} messages."
    )


@router.post("/projects/{project_id}/chat/delete")
def delete_chat(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    file_service.delete_path(project.chat_path)
    project.chat_path = ""
    project.chat_count = 0
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    return redirect_with(f"/projects/{project_id}#chat", msg="Chat replay removed.")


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
            "platform": p.platform,
            "layout": p.layout_default,
            "target_clip_count": p.target_clip_count,
            "package_price": p.package_price,
            "source_duration": p.source_duration,
            "chat_count": p.chat_count,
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
