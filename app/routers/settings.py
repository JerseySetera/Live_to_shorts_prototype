"""Settings page: local paths, dependency checks, detection and export defaults."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app import config
from app.deps import redirect_with, render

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
)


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
            "layouts": config.CLIP_LAYOUTS,
            "clip_limits": config.clip_limits(),
            "clip_min": config.CLIP_MIN_DURATION,
            "clip_max": config.CLIP_MAX_DURATION,
        },
    )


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


@router.post("/settings/reset")
def reset_settings(request: Request):
    config.save_settings(dict(config.DEFAULT_SETTINGS))
    return redirect_with("/settings", msg="Settings reset to defaults.")
