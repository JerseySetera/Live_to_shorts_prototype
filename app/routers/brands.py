"""Brands (agency mode): one brand kit per seller shop.

A brand is stored as a Client. Every project of that brand gets its @handle,
logo, colour, caption style, next-live teaser and word fixes.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request, UploadFile
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import redirect_with, render
from app.models import Client, Project
from app.services import ass_service, brand_service, file_service

router = APIRouter()

LOGO_MAX = 512


def _brand_or_404(db: Session, brand_id: int) -> Client:
    from fastapi import HTTPException

    brand = db.get(Client, brand_id)
    if brand is None:
        raise HTTPException(status_code=404, detail="Brand not found")
    return brand


@router.get("/brands")
def brands_page(request: Request, db: Session = Depends(get_db)):
    brands = db.query(Client).order_by(Client.name.asc()).all()
    counts = dict(db.query(Project.client_id, func.count(Project.id)).group_by(Project.client_id).all())
    return render(request, "brands.html", {
        "page_title": "Brands",
        "brands": brands,
        "counts": counts,
        "presets": ass_service.preset_choices(),
    })


@router.post("/brands")
async def create_brand(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    name = str(form.get("name", "") or "").strip()[:200]
    if not name:
        return redirect_with("/brands", err="Give the brand a name.")
    brand = Client(name=name, handle=brand_service._handle(str(form.get("handle", "") or ""))[:80])
    db.add(brand)
    db.commit()
    return redirect_with(f"/brands/{brand.id}", msg=f"Brand '{name}' created. Set up its look below.")


@router.get("/brands/{brand_id}")
def brand_page(request: Request, brand_id: int, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    projects = db.query(Project).filter(Project.client_id == brand.id).order_by(Project.updated_at.desc()).all()
    return render(request, "brand_edit.html", {
        "page_title": f"Brand: {brand.name}",
        "brand": brand,
        "projects": projects,
        "presets": ass_service.preset_choices(),
        "teaser_preview": brand_service.teaser_line(brand),
        "default_teaser": brand_service.DEFAULT_TEASER,
    })


@router.post("/brands/{brand_id}")
async def update_brand(request: Request, brand_id: int, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    form = await request.form()
    name = str(form.get("name", "") or "").strip()[:200]
    if name:
        brand.name = name
    brand.contact = str(form.get("contact", "") or "").strip()[:200]
    brand.handle = brand_service._handle(str(form.get("handle", "") or ""))[:80]
    brand.accent_color = brand_service.normalise_color(str(form.get("accent_color", "") or ""))
    if form.get("clear_accent"):
        brand.accent_color = ""
    preset = str(form.get("caption_preset", "") or "").strip()
    brand.caption_preset = preset if ass_service.is_preset(preset) else ""
    brand.live_schedule = str(form.get("live_schedule", "") or "").strip()[:120]
    brand.teaser_enabled = form.get("teaser_enabled") in ("on", "1", "true")
    brand.teaser_text = str(form.get("teaser_text", "") or "").strip()[:160]
    brand.word_fixes = str(form.get("word_fixes", "") or "").strip()[:4000]

    upload: UploadFile | None = form.get("logo_file")  # type: ignore[assignment]
    if upload is not None and getattr(upload, "filename", ""):
        error = await _save_logo(brand, upload)
        if error:
            return redirect_with(f"/brands/{brand.id}", err=error)
    if form.get("remove_logo"):
        file_service.delete_path(brand.logo_path)
        brand.logo_path = ""
    db.add(brand)
    db.commit()
    return redirect_with(
        f"/brands/{brand.id}",
        msg="Brand kit saved. New renders use it; re-render existing clips to update them.",
    )


async def _save_logo(brand: Client, upload: UploadFile) -> str:
    """Store the logo as a PNG (transparency kept), max 512 px. Returns an error or ''."""
    from io import BytesIO

    from PIL import Image

    name = file_service.safe_filename(upload.filename or "logo.png")
    if not file_service.has_allowed_extension(name, config.ALLOWED_IMAGE_EXTENSIONS):
        return "The logo must be a PNG, JPG or WebP image."
    data = await upload.read()
    if len(data) > 10 * 1024 * 1024:
        return "The logo file is over 10 MB."
    try:
        with Image.open(BytesIO(data)) as img:
            img = img.convert("RGBA")
            img.thumbnail((LOGO_MAX, LOGO_MAX), Image.LANCZOS)
            config.BRANDS_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
            dest = config.BRANDS_DIR / f"brand_{brand.id}_{stamp}.png"
            img.save(dest, "PNG")
    except Exception:  # noqa: BLE001 - unreadable image
        return "That file isn't a readable image."
    if brand.logo_path:
        file_service.delete_path(brand.logo_path)
    brand.logo_path = str(dest)
    return ""


@router.get("/brands/{brand_id}/preview.png")
def brand_preview(brand_id: int, db: Session = Depends(get_db)):
    """The brand's look on a real frame: style, colour, @handle and logo."""
    import hashlib

    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    from app.routers.settings import _preview_background

    brand = _brand_or_404(db, brand_id)
    preset = ass_service.resolve_preset(brand.caption_preset or config.load_settings().get("caption_style"))
    background = _preview_background()
    key = hashlib.sha1("|".join([
        preset, ass_service.preset_fingerprint(preset), brand.accent_color, brand.handle, brand.logo_path, config.APP_VERSION,
        str(background.stat().st_mtime) if background else "none",
    ]).encode("utf-8")).hexdigest()[:12]
    out = config.TEMP_DIR / "style_previews" / f"brand_{brand.id}_{key}.png"
    if not out.exists():
        try:
            ass_service.render_style_preview(
                preset, out, background,
                accent=brand_service.normalise_color(brand.accent_color),
                handle=brand_service._handle(brand.handle),
                logo=brand.logo_path or None,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Preview failed: {exc}") from exc
    return FileResponse(out, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/brands/{brand_id}/delete")
def delete_brand(request: Request, brand_id: int, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    file_service.delete_path(brand.logo_path)
    # projects keep working, they just lose their brand (FK is SET NULL)
    db.query(Project).filter(Project.client_id == brand.id).update({Project.client_id: None})
    db.delete(brand)
    db.commit()
    return redirect_with("/brands", msg="Brand deleted. Its projects are kept, without a brand.")
