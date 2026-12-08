"""Settings page: local paths, dependency checks, detection and export defaults."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request

from app import config
from app.deps import redirect_with, render
from app.database import SessionLocal
from app.services import ass_service, cleanup_service, transcription_service, watch_service


def _brands() -> list:
    from app.database import SessionLocal
    from app.models import Client

    db = SessionLocal()
    try:
        return [(b.id, b.name) for b in db.query(Client).order_by(Client.name.asc()).all()]
    finally:
        db.close()

router = APIRouter()

BOOL_FIELDS = {
    "ollama_enabled",
    "burn_subtitles",
    "add_hook_overlay",
    "whisper_word_timestamps",
    "analysis_audio",
    "analysis_visual",
    "analysis_chat",
    "llm_copy_enabled",
    "llm_rerank",
    "price_badge_enabled",
    "cta_banner_enabled",
}

TEXT_FIELDS = (
    "ollama_model",
    "whisper_model",
    "whisper_device",
    "video_preset",
    "default_language",
    "default_layout",
    "caption_style",
    "pause_removal",
    "speech_mode",
)


@router.get("/settings")
def settings_page(request: Request):
    return render(
        request,
        "settings.html",
        {
            "page_title": "Settings",
            "overnight": watch_service.folder_status(),
            "brands": _brands(),
            "platforms": config.PLATFORMS,
            "ffmpeg": config.ffmpeg_info(),
            "whisper": config.whisper_available(),
            "ollama": config.ollama_check(),
            "data_dir": str(config.DATA_DIR),
            "database_file": str(config.DATABASE_FILE),
            "export_size": config.output_size(),
            "languages": config.LANGUAGES,
            "whisper_models": ["tiny", "base", "small", "medium", "large-v3"],
            "layouts": config.CLIP_LAYOUTS,
            "clip_limits": config.clip_limits(),
            "clip_min": config.CLIP_MIN_DURATION,
            "clip_max": config.CLIP_MAX_DURATION,
            "caption_presets": ass_service.preset_choices(),
            "speech_model_ready": transcription_service.model_is_downloaded(),
            "memory": config.memory_info(),
            "storage": cleanup_service.usage(),
            "current_preset": ass_service.resolve_preset(config.load_settings().get("caption_style")),
            "pause_modes": [
                ("off", "Off - keep every pause"),
                ("gentle", "Gentle - shorten pauses over 1.2 s (recommended)"),
                ("tight", "Tight - shorten pauses over 0.6 s (fast, punchy)"),
            ],
        },
    )


def _preview_background():
    """Newest project poster frame, so previews show the operator's own video."""
    frames = sorted(config.THUMBNAILS_DIR.glob("project_*.jpg"), key=lambda p: p.stat().st_mtime)
    return frames[-1] if frames else None


@router.get("/settings/style-preview/{preset}.png")
def style_preview(preset: str):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    if not ass_service.is_preset(preset):
        raise HTTPException(status_code=404, detail="Unknown preset")
    background = _preview_background()
    stamp = "none"
    if background is not None:
        stamp = f"{background.stem}-{int(background.stat().st_mtime)}"
    # Changes whenever a preset's design changes. (Not the source file's date:
    # the installed app has no .py files on disk, only compiled code.)
    import hashlib
    import json as _json

    design = hashlib.sha1(
        (ass_service.preset_fingerprint(preset) + config.APP_VERSION).encode("utf-8")
    ).hexdigest()[:10]
    out = config.TEMP_DIR / "style_previews" / f"{preset}_{stamp}_{design}.png"
    if not out.exists():
        try:
            ass_service.render_style_preview(preset, out, background)
        except Exception as exc:  # noqa: BLE001 - show a readable error instead of a 500
            raise HTTPException(status_code=500, detail=f"Preview failed: {exc}") from exc
    return FileResponse(out, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    updates: dict = {}

    for key in TEXT_FIELDS:
        value = str(form.get(key, "") or "").strip()
        if value:
            updates[key] = value

    if updates.get("default_layout") not in config.CLIP_LAYOUTS:
        updates.pop("default_layout", None)
    if "caption_style" in updates:
        updates["caption_style"] = ass_service.resolve_preset(updates["caption_style"])
    if updates.get("pause_removal") not in ("off", "gentle", "tight"):
        updates.pop("pause_removal", None)
    if updates.get("speech_mode") not in ("fast", "accurate"):
        updates.pop("speech_mode", None)

    export_mode = str(form.get("export_mode", "") or "")
    if export_mode in ("standard", "preview"):
        updates["export_mode"] = export_mode

    if str(form.get("video_crf", "") or "").strip().isdigit():
        crf = int(str(form.get("video_crf")))
        updates["video_crf"] = str(max(14, min(34, crf)))

    for size_key in ("subtitle_font_size", "hook_font_size"):
        val = str(form.get(size_key, "") or "").strip()
        if val.isdigit():
            updates[size_key] = max(24, min(120, int(val)))

    # --- clip detection -----------------------------------------------------
    for key, low, high in (
        ("clip_target_count", 1, 40),
        ("max_candidates", 1, 200),
        ("clip_min_seconds", 5, 600),
        ("clip_max_seconds", 8, 900),
        ("clip_target_seconds", 5, 900),
        ("quality_bar", 0, 100),
    ):
        val = str(form.get(key, "") or "").strip()
        if val.isdigit():
            updates[key] = max(low, min(high, int(val)))

    minimum = int(updates.get("clip_min_seconds", config.CLIP_MIN_DURATION))
    maximum = int(updates.get("clip_max_seconds", config.CLIP_MAX_DURATION))
    if maximum < minimum + 3:
        maximum = minimum + 3
    updates["clip_max_seconds"] = maximum
    if "clip_target_seconds" in updates:
        updates["clip_target_seconds"] = max(minimum, min(maximum, int(updates["clip_target_seconds"])))

    for key in BOOL_FIELDS:
        updates[key] = form.get(key) in ("on", "true", "1", "yes")

    watermark = str(form.get("watermark_text", "") or "").strip()[:60]
    updates["watermark_text"] = watermark

    saved = config.save_settings(updates)
    return redirect_with(
        "/settings",
        msg=f"Settings saved. Export mode: {saved['export_mode']} "
        f"({config.output_size()[0]}x{config.output_size()[1]}), "
        f"quality bar {saved['quality_bar']}, target {saved['clip_target_count']} clips.",
    )


@router.post("/settings/storage")
async def save_storage(request: Request):
    form = await request.form()
    raw = str(form.get("cleanup_after_days", "") or "").strip()
    days = max(0, min(365, int(raw))) if raw.isdigit() else cleanup_service.DEFAULT_DAYS
    config.save_settings({"cleanup_after_days": days})
    if not form.get("clean_now"):
        return redirect_with("/settings#storage", msg="Storage cleanup saved.")
    db = SessionLocal()
    try:
        result = cleanup_service.run(db, days=days)
    finally:
        db.close()
    if not result.files:
        return redirect_with("/settings#storage", msg="Nothing to clean up right now.")
    extra = f" Recordings removed: {', '.join(result.sources)}." if result.sources else ""
    return redirect_with("/settings#storage",
                         msg=f"Freed {cleanup_service.human(result.freed)}.{extra} Clips were kept.")


@router.post("/settings/overnight")
async def save_overnight(request: Request):
    """Overnight mode has its own form: switching it on needs the rights checkbox."""
    form = await request.form()
    folder = str(form.get("overnight_folder", "") or "").strip().strip('"')
    enabled = form.get("overnight_enabled") in ("on", "true", "1")
    platform = str(form.get("overnight_platform") or "")
    updates = {
        "overnight_folder": folder,
        "overnight_render": form.get("overnight_render") in ("on", "true", "1"),
        "overnight_platform": platform if platform in config.PLATFORMS else "TikTok Live",
        "overnight_brand_id": str(form.get("overnight_brand_id") or "").strip()[:10],
        "overnight_enabled": False,
    }
    if enabled:
        if not folder or not Path(folder).is_dir():
            config.save_settings(updates)
            return redirect_with("/settings", err=f"Folder not found: {folder or '(empty)'}", anchor="overnight")
        if form.get("overnight_rights") not in ("on", "true", "1"):
            config.save_settings(updates)
            return redirect_with("/settings", err="Tick the box confirming you may clip the videos in that folder.",
                                 anchor="overnight")
        updates["overnight_enabled"] = True
    config.save_settings(updates)
    return redirect_with(
        "/settings", anchor="overnight",
        msg="Overnight mode is on. Leave the app open; new videos in the folder are clipped automatically."
        if updates["overnight_enabled"] else "Overnight mode is off.")


@router.post("/settings/reset")
def reset_settings(request: Request):
    config.save_settings(dict(config.DEFAULT_SETTINGS))
    return redirect_with("/settings", msg="Settings reset to defaults.")
