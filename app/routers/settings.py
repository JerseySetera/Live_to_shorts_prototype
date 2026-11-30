"""Settings page: local paths, dependency checks and export defaults."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app import config
from app.deps import redirect_with, render

router = APIRouter()

BOOL_FIELDS = {"ollama_enabled", "burn_subtitles", "add_hook_overlay"}


@router.get("/settings")
def settings_page(request: Request):
    return render(
        request,
        "settings.html",
        {
            "page_title": "Settings",
            "ffmpeg": config.ffmpeg_info(),
            "whisper": config.whisper_available(),
            "ollama": config.ollama_check(),
            "data_dir": str(config.DATA_DIR),
            "database_file": str(config.DATABASE_FILE),
            "export_size": config.output_size(),
            "languages": config.LANGUAGES,
            "whisper_models": ["tiny", "base", "small", "medium", "large-v3"],
        },
    )


@router.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    updates: dict = {}

    for key in ("ollama_model", "whisper_model", "whisper_device", "video_preset", "default_language"):
        value = str(form.get(key, "") or "").strip()
        if value:
            updates[key] = value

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

    for key in BOOL_FIELDS:
        updates[key] = form.get(key) in ("on", "true", "1", "yes")

    saved = config.save_settings(updates)
    return redirect_with(
        "/settings",
        msg=f"Settings saved. Export mode: {saved['export_mode']} "
        f"({config.output_size()[0]}x{config.output_size()[1]}).",
    )


@router.post("/settings/reset")
def reset_settings(request: Request):
    config.save_settings(dict(config.DEFAULT_SETTINGS))
    return redirect_with("/settings", msg="Settings reset to defaults.")
