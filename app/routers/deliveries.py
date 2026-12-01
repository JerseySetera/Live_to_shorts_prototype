"""Delivery: ZIP packaging, download link and delivery history."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render
from app.models import Clip, ClipStatus, Delivery, Project, ProjectStatus
from app.services import packaging_service, status_service

router = APIRouter()


@router.get("/deliveries")
def deliveries_page(request: Request, db: Session = Depends(get_db)):
    ready = (
        db.query(Project)
        .filter(Project.status.in_([ProjectStatus.READY_TO_DELIVER, ProjectStatus.DELIVERED]))
        .order_by(Project.updated_at.desc())
        .all()
    )
    in_progress = (
        db.query(Project)
        .filter(
            Project.status.notin_(
                [
                    ProjectStatus.DRAFT,
                    ProjectStatus.ARCHIVED,
                    ProjectStatus.READY_TO_DELIVER,
                    ProjectStatus.DELIVERED,
                ]
            )
        )
        .order_by(Project.updated_at.desc())
        .all()
    )
    deliveries = db.query(Delivery).order_by(Delivery.created_at.desc()).limit(50).all()

    rows = []
    for project in ready:
        selected = [c for c in project.clips if c.status in status_service.SELECTED_STATUSES]
        approved = [c for c in selected if c.status == ClipStatus.APPROVED]
        rows.append(
            {
                "project": project,
                "selected": len(selected),
                "approved": len(approved),
                "can_deliver": (
                    project.status == ProjectStatus.READY_TO_DELIVER
                    and len(approved) >= config.MIN_DELIVERY_CLIPS
                ),
            }
        )

    progress_rows = []
    for project in in_progress:
        selected = [c for c in project.clips if c.status in status_service.SELECTED_STATUSES]
        approved = [c for c in selected if c.status == ClipStatus.APPROVED]
        progress_rows.append({"project": project, "selected": len(selected), "approved": len(approved)})

    return render(
        request,
        "deliveries.html",
        {
            "page_title": "Deliveries",
            "rows": rows,
            "progress_rows": progress_rows,
            "deliveries": deliveries,
            "min_delivery": config.MIN_DELIVERY_CLIPS,
            "target_count": config.CLIP_TARGET_COUNT,
            "total_deliveries": db.query(func.count(Delivery.id)).scalar() or 0,
        },
    )


@router.post("/projects/{project_id}/deliver")
async def create_delivery(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    note = str(form.get("notes", "") or "").strip()[:500]
    try:
        delivery = packaging_service.build_package(project, note=note)
    except packaging_service.DeliveryError as exc:
        return redirect_with("/deliveries", err=str(exc))

    db.add(delivery)
    packaging_service.mark_delivered(project, delivery)
    db.add(project)
    db.commit()
    return redirect_with(
        "/deliveries",
        msg=f"Packaged {delivery.clip_count} approved clips into {Path(delivery.zip_path).name} "
        f"({delivery.zip_size / 1024 / 1024:.1f} MB).",
    )


@router.get("/deliveries/{delivery_id}/download")
def download_delivery(delivery_id: int, db: Session = Depends(get_db)):
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    path = Path(delivery.zip_path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="This ZIP file no longer exists on disk.")
    return FileResponse(
        path,
        media_type="application/zip",
        filename=path.name,
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


@router.post("/deliveries/{delivery_id}/delete")
def delete_delivery(delivery_id: int, db: Session = Depends(get_db)):
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    project_id = delivery.project_id
    packaging_service.delete_package(delivery)
    db.delete(delivery)
    db.flush()  # the row must be gone before we count what is left

    project = db.get(Project, project_id)
    if project is not None:
        remaining = db.query(func.count(Delivery.id)).filter(Delivery.project_id == project_id).scalar() or 0
        if remaining == 0:
            project.delivered_at = None
            if project.status == ProjectStatus.DELIVERED:
                project.status = ProjectStatus.READY_TO_DELIVER
            db.add(project)
    db.commit()
    return redirect_with("/deliveries", msg="Delivery package deleted (the approved clips were kept).")


@router.get("/api/deliveries")
def api_deliveries(db: Session = Depends(get_db)):
    rows = db.query(Delivery).order_by(Delivery.created_at.desc()).all()
    return [
        {
            "id": d.id,
            "project_id": d.project_id,
            "project": d.project.project_name if d.project else None,
            "zip": Path(d.zip_path).name,
            "exists": Path(d.zip_path).exists(),
            "size": d.zip_size,
            "clips": d.clip_count,
            "created_at": d.created_at.isoformat(),
        }
        for d in rows
    ]
