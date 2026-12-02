"""Mine Board (orders heard during the live) and Live Recap (how it went)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render
from app.models import Project
from datetime import date

from app.services import (
    analysis_service,
    brand_service,
    insights_service,
    packaging_service,
    platform_service,
    qr_service,
    results_service,
    share_service,
    subtitle_service,
)

router = APIRouter()

STATUSES = [
    ("unpaid", "Waiting for payment"),
    ("paid", "Paid"),
    ("shipped", "Shipped"),
    ("cancelled", "Cancelled / joy miner"),
]


def _segments(project: Project) -> list[dict]:
    transcript = project.transcript
    if not transcript:
        return []
    segments = subtitle_service.load_json_segments(transcript.segments_json)
    return brand_service.fix_segments(segments, project) if segments else []


def _edits(project: Project) -> dict:
    try:
        data = json.loads(project.orders_json or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _claims(project: Project) -> tuple[list[insights_service.Claim], dict]:
    claims = insights_service.extract_claims(
        _segments(project), project.products, analysis_service._read_chat_messages(project))
    edits = _edits(project)
    for claim in claims:
        fix = edits.get(claim.key) or {}
        if fix.get("buyer"):
            claim.buyer = fix["buyer"]
        if fix.get("size"):
            claim.size = fix["size"]
        if fix.get("item"):
            claim.item = fix["item"]
    return claims, edits


@router.get("/projects/{project_id}/orders")
def mine_board(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    claims, edits = _claims(project)
    statuses = {c.key: (edits.get(c.key) or {}).get("status", "unpaid") for c in claims}
    live = [c for c in claims if statuses[c.key] != "cancelled"]
    brand = project.client
    return render(request, "mine_board.html", {
        "page_title": f"Mine Board · {project.project_name}",
        "project": project,
        "claims": claims,
        "statuses": statuses,
        "status_options": STATUSES,
        "has_transcript": bool(project.transcript),
        "counts": {
            "orders": len(live),
            "buyers": len({c.buyer.lower() for c in live if c.buyer != "?"}),
            "check": sum(1 for c in live if c.confidence != "high"),
            "paid": sum(1 for c in live if statuses[c.key] in ("paid", "shipped")),
        },
        "messages": insights_service.buyer_messages(live, shop=brand.name if brand else ""),
    })


@router.post("/projects/{project_id}/orders/update")
def update_order(project_id: int, key: str = Form(...), status: str = Form(""), buyer: str = Form(""),
                 size: str = Form(""), item: str = Form(""), db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    edits = _edits(project)
    entry = edits.get(key) or {}
    if status in {s for s, _ in STATUSES}:
        entry["status"] = status
    for field, value in (("buyer", buyer), ("size", size), ("item", item)):
        value = value.strip()[:80]
        if value:
            entry[field] = value
    edits[key[:120]] = entry
    project.orders_json = json.dumps(edits, ensure_ascii=False)
    db.add(project)
    db.commit()
    return redirect_with(f"/projects/{project_id}/orders", msg="Order updated.")


@router.get("/projects/{project_id}/orders.csv")
def orders_csv(project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    claims, edits = _claims(project)
    statuses = {k: v.get("status", "unpaid") for k, v in edits.items()}
    body = "﻿" + insights_service.claims_csv(claims, statuses)  # BOM: Excel opens ₱ correctly
    name = "".join(ch if ch.isalnum() else "_" for ch in project.project_name)[:40] or "live"
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}_orders.csv"'})


@router.get("/projects/{project_id}/recap")
def live_recap(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    claims, edits = _claims(project)
    claims = [c for c in claims if (edits.get(c.key) or {}).get("status") != "cancelled"]
    signals = {}
    if project.analysis_path and Path(project.analysis_path).exists():
        try:
            signals = json.loads(Path(project.analysis_path).read_text(encoding="utf-8")).get("signals") or {}
        except (OSError, ValueError):
            signals = {}
    segments = _segments(project)
    recap = insights_service.live_recap(segments, project.source_duration, project.products, claims,
                                        signals, project.clips) if segments else None
    return render(request, "live_recap.html", {
        "page_title": f"Live Recap · {project.project_name}",
        "project": project,
        "recap": recap,
    })


@router.get("/projects/{project_id}/plan")
def posting_plan(request: Request, project_id: int, platform: str = "", per_day: int = 0, start: str = "",
                 db: Session = Depends(get_db)):
    """When and where to post each approved clip, with the right text per platform."""
    project = get_project_or_404(db, project_id)
    key = platform if platform in platform_service.PACKS else platform_service.pack_key(project.platform)
    pack = platform_service.PACKS[key]
    try:
        first_day = date.fromisoformat(start) if start else None
    except ValueError:
        first_day = None
    clips = packaging_service.approved_clips(project)
    plan = platform_service.schedule(clips, key, first_day, per_day or None)
    return render(request, "posting_plan.html", {
        "page_title": f"Posting plan · {project.project_name}",
        "project": project,
        "packs": platform_service.PACKS,
        "pack": pack,
        "plan": [{**row, "text": platform_service.caption_for(row["clip"], key)} for row in plan],
        "per_day": per_day or pack.per_day,
        "start": (plan[0]["date"] if plan else first_day or date.today()).isoformat(),
        "repeats": platform_service.repeat_warnings(clips),
        "long_clips": [c for c in clips if (c.rendered_duration or c.duration) > pack.max_seconds + 0.5],
    })


# ------------------------------------------------------------ send to phone --


@router.get("/projects/{project_id}/phone")
def phone_page(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    share = share_service.current(project_id)
    return render(request, "send_to_phone.html", {
        "page_title": f"Send to phone · {project.project_name}",
        "project": project,
        "share": share,
        "qr": qr_service.svg(share.url, scale=6) if share else "",
        "approved": len(packaging_service.approved_clips(project)),
    })


@router.post("/projects/{project_id}/phone")
def phone_start(project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    clips = [c for c in packaging_service.approved_clips(project) if c.output_path and Path(c.output_path).is_file()]
    if not clips:
        return redirect_with(f"/projects/{project_id}/phone", err="Approve at least one rendered clip first.")
    key = platform_service.pack_key(project.platform)
    files = [share_service.ShareFile(
        name=f"{i:02d}_{packaging_service.slugify(c.title)}.mp4", path=Path(c.output_path), title=c.title,
        text=platform_service.caption_for(c, key)) for i, c in enumerate(clips, start=1)]
    try:
        share_service.start(project_id, files)
    except OSError as exc:
        return redirect_with(f"/projects/{project_id}/phone", err=f"Could not open the phone link: {exc}")
    return redirect_with(f"/projects/{project_id}/phone")


@router.post("/projects/{project_id}/phone/stop")
def phone_stop(project_id: int, db: Session = Depends(get_db)):
    get_project_or_404(db, project_id)
    share = share_service.current(project_id)
    if share:
        share_service.stop(share.token)
    return redirect_with(f"/projects/{project_id}/phone", msg="The phone link is off.")


# ------------------------------------------------------------- clip results --


@router.get("/projects/{project_id}/results")
def results_page(request: Request, project_id: int, platform: str = "", db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    key = platform if platform in platform_service.PACKS else platform_service.pack_key(project.platform)
    clips = [c for c in project.clips if c.status == "APPROVED" or c.results]
    clips.sort(key=lambda c: (c.sort_order, c.start_time))
    return render(request, "clip_results.html", {
        "page_title": f"Clip results · {project.project_name}",
        "project": project,
        "clips": clips,
        "packs": platform_service.PACKS,
        "pack": platform_service.PACKS[key],
        "results": results_service.results_by_clip(project),
        "totals": results_service.project_totals(project),
    })


def _number(value, cast):
    text = str(value or "").replace(",", "").replace("₱", "").strip().lower()
    multiplier = 1
    if text.endswith("k"):
        text, multiplier = text[:-1], 1000
    elif text.endswith("m"):
        text, multiplier = text[:-1], 1_000_000
    try:
        return cast(float(text or 0) * multiplier)
    except ValueError:
        return cast(0)


@router.post("/projects/{project_id}/results")
async def save_results(request: Request, project_id: int, db: Session = Depends(get_db)):
    from datetime import datetime as _dt

    from app.models import Clip

    project = get_project_or_404(db, project_id)
    form = await request.form()
    key = str(form.get("platform") or "")
    if key not in platform_service.PACKS:
        return redirect_with(f"/projects/{project_id}/results", err="Pick a platform.")
    saved = 0
    for clip in project.clips:
        prefix = f"c{clip.id}_"
        if f"{prefix}views" not in form:
            continue
        views, orders = _number(form.get(f"{prefix}views"), int), _number(form.get(f"{prefix}orders"), int)
        sales = _number(form.get(f"{prefix}sales"), float)
        posted = str(form.get(f"{prefix}posted") or "")
        try:
            posted_on = _dt.fromisoformat(posted) if posted else None
        except ValueError:
            posted_on = None
        existing = next((r for r in clip.results if r.platform == key), None)
        if not (views or orders or sales or existing):
            continue
        results_service.save(db, clip, key, views, orders, sales, posted_on)
        saved += 1
    return redirect_with(f"/projects/{project_id}/results?platform={key}",
                         msg=f"Saved results for {saved} clip(s)." if saved else "Nothing to save yet.")
