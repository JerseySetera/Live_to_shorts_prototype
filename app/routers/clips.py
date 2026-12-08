"""Clip editor: candidates, selection, drafts (FFmpeg) and human approval."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import get_project_or_404, parse_timestamp, redirect_with, render
from app.models import Clip, ClipStatus, JobStatus, ProcessingJob, Product, Project, ProjectStatus
from app.services import (
    analysis_service,
    ass_service,
    brand_service,
    platform_service,
    highlight_service,
    job_service,
    status_service,
    subtitle_service,
    video_service,
)

router = APIRouter()

# Clips Kitty keeps every clip that clears the bar; delivery needs at least one.
MIN_DELIVERY = config.MIN_DELIVERY_CLIPS
CROPS = tuple(config.CROP_POSITIONS)
LAYOUTS = tuple(config.CLIP_LAYOUTS)


# ------------------------------------------------------------------ pages ---


@router.get("/clips")
def clip_queue(request: Request):
    """Old 'Clip Editor' picker. Home now lists every project with its next
    step, so this link just goes there."""
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/", status_code=303)


@router.get("/projects/{project_id}/clips")
def clip_review(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    clips = sorted(project.clips, key=lambda c: (c.sort_order, c.start_time))
    selected = [c for c in clips if c.status in status_service.SELECTED_STATUSES]
    candidates = [c for c in clips if c.status == ClipStatus.CANDIDATE]
    rejected = [c for c in clips if c.status == ClipStatus.REJECTED]
    failed = [c for c in clips if c.status == ClipStatus.FAILED]

    active_jobs = (
        db.query(ProcessingJob)
        .filter(
            ProcessingJob.project_id == project.id,
            ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
        )
        .all()
    )

    transcript = project.transcript

    return render(
        request,
        "clip_review.html",
        {
            "page_title": f"Review - {project.project_name}",
            "project": project,
            "clips": clips,
            "candidates": candidates,
            "selected": selected,
            "rejected": rejected,
            "failed": failed,
            "active_jobs": active_jobs,
            "transcript": transcript,
            "crops": CROPS,
            "layouts": LAYOUTS,
            "caption_presets": ass_service.preset_choices(),
            "default_preset": ass_service.resolve_preset(config.load_settings().get("caption_style")),
            "pause_mode": str(config.load_settings().get("pause_removal", "gentle")),
            "categories": config.CLIP_CATEGORIES,
            "products": sorted(project.products, key=lambda p: p.sort_order),
            "target_count": config.clip_target(project.target_clip_count, project.source_duration),
            "min_delivery": MIN_DELIVERY,
            "clip_min": int(config.clip_limits()[0]),
            "clip_max": int(config.clip_limits()[1]),
            "ready_to_render": len(selected) >= MIN_DELIVERY,
            "all_approved": bool(selected) and all(c.status == ClipStatus.APPROVED for c in selected),
            "stale_prices": brand_service.stale_clips(project),
            "repeats": platform_service.repeat_warnings(selected),
            "clip_titles": {c.id: c.title for c in selected},
            "product_prices": {p.id: p.price_text for p in project.products if p.price_text},
            "analysis": analysis_service.summary(project),
            "whisper": config.whisper_available(),
            "ollama": config.ollama_check(),
        },
    )


# --------------------------------------------------------------- candidates -


@router.post("/projects/{project_id}/clips")
async def add_candidate(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    try:
        payload = {
            "start_time": parse_timestamp(form.get("start_time")),
            "end_time": parse_timestamp(form.get("end_time")),
            "category": str(form.get("category", "") or config.CLIP_CATEGORIES[0]),
            "title": str(form.get("title", "") or "").strip(),
            "hook": str(form.get("hook", "") or "").strip(),
            "caption": str(form.get("caption", "") or "").strip(),
            "cta": str(form.get("cta", "") or "").strip(),
            "explanation": str(form.get("explanation", "") or "").strip(),
            "transcript_evidence": str(form.get("transcript_evidence", "") or "").strip(),
        }
        data = highlight_service.manual_suggestion(payload, project.source_duration)
    except (ValueError, TypeError) as exc:
        return redirect_with(f"/projects/{project_id}/clips", err=str(exc))

    if data["category"] not in config.CLIP_CATEGORIES:
        data["category"] = config.CLIP_CATEGORIES[0]

    if not data["transcript_evidence"] and segments_available(project):
        data["transcript_evidence"] = highlight_service.evidence_for_range(
            subtitle_service.load_json_segments(project.transcript.segments_json),
            data["start_time"],
            data["end_time"],
        )

    layout = str(form.get("layout", "") or project.layout_default or "crop").lower()
    if layout not in config.CLIP_LAYOUTS:
        layout = "crop"
    product_id = str(form.get("product_id", "") or "").strip()
    product = db.get(Product, int(product_id)) if product_id.isdigit() else None
    if product is not None and product.project_id != project.id:
        product = None
    price_text = str(form.get("price_text", "") or "").strip()[:80]
    offer_text = str(form.get("offer_text", "") or "").strip()[:160]
    hashtags = str(form.get("hashtags", "") or "").strip()[:400]
    badge_text = " · ".join(part for part in (price_text, offer_text) if part)[:120]

    next_order = max([c.sort_order for c in project.clips] or [0]) + 1
    clip = Clip(
        project_id=project.id,
        status=ClipStatus.CANDIDATE,
        origin="manual",
        crop_position="center",
        layout=layout,
        subtitle_enabled=True,
        sort_order=next_order,
        product_id=product.id if product else None,
        product_name=product.name if product else "",
        price_text=price_text,
        offer_text=offer_text,
        badge_text=badge_text,
        hashtags=hashtags,
        **data,
    )
    db.add(clip)
    db.commit()
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Candidate added: {clip.title} ({clip.start_time:.1f}s - {clip.end_time:.1f}s).",
        anchor=f"clip-{clip.id}",
    )


def segments_available(project: Project) -> bool:
    return project.transcript is not None


@router.post("/projects/{project_id}/clips/auto-select")
def auto_select(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    already = [c for c in project.clips if c.status in status_service.SELECTED_STATUSES]
    candidates = sorted(
        (c for c in project.clips if c.status == ClipStatus.CANDIDATE),
        key=lambda c: (-c.score, c.sort_order, c.start_time),
    )
    picked = 0
    for clip in candidates:
        clip.status = ClipStatus.SELECTED
        clip.sort_order = len(already) + picked
        db.add(clip)
        picked += 1
    db.commit()
    status_service.sync_status(db, project)
    if not picked:
        return redirect_with(
            f"/projects/{project_id}/clips",
            err="No candidates to select. Run the analysis or add a clip manually.",
        )
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Selected {picked} candidate(s). {len(already) + picked} clip(s) in the delivery set.",
    )


# ---------------------------------------------------------------- clip CRUD -


@router.post("/clips/{clip_id}/update")
async def update_clip(request: Request, clip_id: int, db: Session = Depends(get_db)):
    clip = db.get(Clip, clip_id)
    if clip is None:
        return redirect_with("/clips", err="Clip not found.")
    project = get_project_or_404(db, clip.project_id)
    form = await request.form()

    try:
        start = parse_timestamp(form.get("start_time"))
        end = parse_timestamp(form.get("end_time"))
        video_service.validate_clip_range(start, end, project.source_duration)
    except ValueError as exc:
        return redirect_with(
            f"/projects/{project.id}/clips", err=str(exc), anchor=f"clip-{clip.id}"
        )

    crop = str(form.get("crop_position", clip.crop_position) or clip.crop_position).lower()
    if crop not in CROPS:
        crop = "center"
    layout = str(form.get("layout", clip.layout) or clip.layout).lower()
    if layout not in config.CLIP_LAYOUTS:
        layout = clip.layout if clip.layout in config.CLIP_LAYOUTS else "crop"
    category = str(form.get("category", clip.category) or clip.category)
    if category not in config.CLIP_CATEGORIES:
        category = clip.category if clip.category in config.CLIP_CATEGORIES else config.CLIP_CATEGORIES[0]

    product_id = str(form.get("product_id", "") or "").strip()
    if product_id == "clear":
        clip.product_id = None
        clip.product_name = ""
    elif product_id.isdigit():
        product = db.get(Product, int(product_id))
        if product is not None and product.project_id == project.id:
            clip.product_id = product.id
            clip.product_name = product.name[:160]

    clip.start_time = round(start, 3)
    clip.end_time = round(end, 3)
    clip.category = category
    clip.title = str(form.get("title", clip.title) or clip.title).strip()[:255] or clip.title
    clip.hook = str(form.get("hook", clip.hook) or "").strip()
    clip.caption = str(form.get("caption", clip.caption) or "").strip()
    clip.cta = str(form.get("cta", clip.cta) or "").strip()
    clip.hashtags = str(form.get("hashtags", clip.hashtags) or "").strip()[:400]
    clip.price_text = str(form.get("price_text", clip.price_text) or "").strip()[:80]
    clip.offer_text = str(form.get("offer_text", clip.offer_text) or "").strip()[:160]
    clip.badge_text = " · ".join(
        part for part in (clip.price_text, clip.offer_text) if part
    )[:120]
    clip.explanation = str(form.get("explanation", clip.explanation) or "").strip()
    clip.crop_position = crop
    clip.layout = layout
    clip.subtitle_enabled = form.get("subtitle_enabled") in ("on", "true", "1", "yes")
    clip.remove_pauses = form.get("remove_pauses") in ("on", "true", "1", "yes")
    preset = str(form.get("caption_preset", "") or "").strip()
    clip.caption_preset = preset if ass_service.is_preset(preset) else ""
    # editing timing/content invalidates the previous draft
    if clip.status in (ClipStatus.RENDERED, ClipStatus.APPROVED):
        clip.status = ClipStatus.SELECTED
        clip.output_path = ""
        clip.last_error = ""
    clip.updated_at = datetime.utcnow()
    db.add(clip)
    db.commit()
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project.id}/clips",
        msg=f"Clip '{clip.title}' updated.",
        anchor=f"clip-{clip.id}",
    )


@router.post("/clips/{clip_id}/action")
async def clip_action(request: Request, clip_id: int, db: Session = Depends(get_db)):
    clip = db.get(Clip, clip_id)
    if clip is None:
        return redirect_with("/clips", err="Clip not found.")
    project = get_project_or_404(db, clip.project_id)
    form = await request.form()
    action = str(form.get("action", "") or "")
    anchor = f"clip-{clip.id}"

    selected_now = [
        c
        for c in project.clips
        if c.id != clip.id and c.status in status_service.SELECTED_STATUSES
    ]

    if action == "select":
        if clip.status in (ClipStatus.SELECTED, ClipStatus.RENDERED, ClipStatus.APPROVED):
            return redirect_with(f"/projects/{project.id}/clips", msg="Clip is already selected.", anchor=anchor)
        try:
            video_service.validate_clip_range(clip.start_time, clip.end_time, project.source_duration)
        except ValueError as exc:
            return redirect_with(f"/projects/{project.id}/clips", err=str(exc), anchor=anchor)
        clip.status = ClipStatus.SELECTED
        clip.sort_order = len(selected_now)

    elif action == "deselect":
        if clip.status == ClipStatus.CANDIDATE:
            return redirect_with(f"/projects/{project.id}/clips", msg="Clip was not selected.", anchor=anchor)
        clip.status = ClipStatus.CANDIDATE
        clip.updated_at = datetime.utcnow()

    elif action == "approve":
        if clip.status != ClipStatus.RENDERED and clip.status != ClipStatus.APPROVED:
            return redirect_with(
                f"/projects/{project.id}/clips",
                err="Render this clip first - only a rendered draft can be approved.",
                anchor=anchor,
            )
        if not clip.output_path or not Path(clip.output_path).exists():
            clip.status = ClipStatus.FAILED
            clip.last_error = "Rendered file is missing - render the draft again."
            db.add(clip)
            db.commit()
            return redirect_with(
                f"/projects/{project.id}/clips",
                err="The rendered file is missing. Render the draft again.",
                anchor=anchor,
            )
        clip.status = ClipStatus.APPROVED
        clip.updated_at = datetime.utcnow()

    elif action == "reject":
        clip.status = ClipStatus.REJECTED
        clip.updated_at = datetime.utcnow()

    else:
        return redirect_with(f"/projects/{project.id}/clips", err="Unknown clip action.", anchor=anchor)

    db.add(clip)
    db.commit()
    status_service.sync_status(db, project)

    messages = {
        "select": "Clip added to the delivery set.",
        "deselect": "Clip removed from the delivery set.",
        "approve": f"Clip approved: {clip.title}.",
        "reject": f"Clip rejected: {clip.title} - it will not be delivered.",
    }
    return redirect_with(f"/projects/{project.id}/clips", msg=messages.get(action, "Saved."), anchor=anchor)


@router.post("/clips/{clip_id}/delete")
def delete_clip(request: Request, clip_id: int, db: Session = Depends(get_db)):
    clip = db.get(Clip, clip_id)
    if clip is None:
        return redirect_with("/clips", err="Clip not found.")
    project = get_project_or_404(db, clip.project_id)
    from app.services import file_service

    file_service.delete_path(config.CLIPS_DIR / f"clip_{clip.id}")
    db.delete(clip)
    db.commit()
    status_service.sync_status(db, project)
    return redirect_with(f"/projects/{project.id}/clips", msg="Clip deleted.")


# ---------------------------------------------------------------- rendering -


@router.post("/projects/{project_id}/clips/render")
async def render_selected(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    if not config.ffmpeg_info()["available"]:
        return redirect_with(f"/projects/{project_id}/clips", err="FFmpeg not found - install FFmpeg (see README).")
    if not project.source_video_path:
        return redirect_with(f"/projects/{project_id}/upload", err="Upload the recording first.")

    form = await request.form()
    force = str(form.get("force", "") or "") in ("1", "on", "true")
    selected = [c for c in project.clips if c.status in status_service.SELECTED_STATUSES]
    if len(selected) < MIN_DELIVERY:
        return redirect_with(
            f"/projects/{project_id}/clips",
            err=f"Select at least {MIN_DELIVERY} clip before rendering (currently {len(selected)}).",
        )

    to_render: list[int] = []
    for clip in selected:
        try:
            video_service.validate_clip_range(clip.start_time, clip.end_time, project.source_duration)
        except ValueError as exc:
            return redirect_with(f"/projects/{project_id}/clips", err=f"'{clip.title}': {exc}", anchor=f"clip-{clip.id}")
        if force or clip.status in (ClipStatus.SELECTED, ClipStatus.FAILED) or not clip.output_path:
            to_render.append(clip.id)

    if not to_render:
        return redirect_with(
            f"/projects/{project_id}/clips", msg="All selected clips already have a rendered draft."
        )

    jobs = job_service.enqueue_many(db, project.id, "render_clip", to_render)
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Queued {len(jobs)} render job(s) (one at a time). Watch the progress bars below.",
    )


@router.post("/projects/{project_id}/clips/refresh-prices")
def refresh_prices(request: Request, project_id: int, db: Session = Depends(get_db)):
    """Price Sync: re-render every clip whose sticker shows an old price.

    A re-rendered clip needs approving again (a person checks the new price).
    """
    project = get_project_or_404(db, project_id)
    stale = brand_service.stale_clips(project)
    if not stale:
        return redirect_with(f"/projects/{project_id}/clips", msg="Every clip already shows the current price.")
    ids = []
    for clip in project.clips:
        if clip.id in stale:
            clip.status = ClipStatus.SELECTED
            clip.updated_at = datetime.utcnow()
            db.add(clip)
            ids.append(clip.id)
    db.commit()
    job_service.enqueue_many(db, project.id, "render_clip", ids)
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Re-rendering {len(ids)} clip(s) with the current price. Approve them again when they're ready.",
    )


@router.post("/projects/{project_id}/clips/reset-approvals")
def reset_approvals(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    changed = 0
    for clip in project.clips:
        if clip.status == ClipStatus.APPROVED:
            clip.status = ClipStatus.RENDERED
            changed += 1
            db.add(clip)
    db.commit()
    status_service.sync_status(db, project)
    return redirect_with(f"/projects/{project_id}/clips", msg=f"{changed} clip(s) moved back to review.")
