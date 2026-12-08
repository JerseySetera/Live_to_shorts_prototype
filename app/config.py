"""Central configuration for the local Live Clip Studio app.

Everything here is local-only: no cloud storage, no external services.
The app is a Clips Kitty style automatic clipper tuned for live selling:
it watches a seller's recording, finds the selling moments, frames them for
9:16, and burns in captions, price badges and calls to action.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

APP_NAME = "Live Clip Studio"
APP_VERSION = "2.3.0-beta"

# ---------------------------------------------------------------- folders ----
BASE_DIR = Path(__file__).resolve().parent.parent  # live-to-shorts/
APP_DIR = BASE_DIR / "app"

# Installed build (PyInstaller): the program folder is read-only (and replaced
# on every update), so the tester's projects live in their own profile.
FROZEN = bool(getattr(sys, "frozen", False))
# Folder of the running .exe (bundled FFmpeg sits next to it).
EXE_DIR = Path(sys.executable).resolve().parent if FROZEN else BASE_DIR


def _default_data_dir() -> Path:
    if FROZEN:
        root = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(root) / "LiveClipStudio" / "data"
    return BASE_DIR / "data"

# Optional local .env (see .env.example) - never required, never leaves the machine.
try:  # python-dotenv is optional
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except Exception:  # noqa: BLE001 - a missing/old dotenv only means "use defaults"
    pass

# ------------------------------------- Hugging Face model downloads ---------
# faster-whisper pulls its model from Hugging Face. The Xet transfer backend
# has no read timeout: its download thread can sit idle for hours holding a
# file lock on the blob, which wedges the one-at-a-time job queue (observed:
# a model download stuck at 0 bytes for 11 hours, blocking every render job).
# Force the classic HTTP path, which honours a hard timeout, so a stalled
# download fails the job with a real message instead of blocking the queue.
# setdefault(): an explicit value in .env or the shell still wins.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "30")

_env_data_dir = os.getenv("LTS_DATA_DIR", "").strip()
DATA_DIR = Path(_env_data_dir).expanduser().resolve() if _env_data_dir else _default_data_dir()
LOGS_DIR = DATA_DIR / "logs"

UPLOADS_DIR = DATA_DIR / "uploads"
THUMBNAILS_DIR = DATA_DIR / "thumbnails"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
CLIPS_DIR = DATA_DIR / "clips"
EXPORTS_DIR = DATA_DIR / "exports"
TEMP_DIR = DATA_DIR / "temp"
CHAT_DIR = DATA_DIR / "chat"
PRODUCTS_DIR = DATA_DIR / "products"
ANALYSIS_DIR = DATA_DIR / "analysis"
# Small H.264 review copies of the source (written during analysis) so the
# browser never has to decode a 4K / HEVC original.
PROXIES_DIR = DATA_DIR / "proxies"
BRANDS_DIR = DATA_DIR / "brands"  # brand logos

TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

DATABASE_FILE = DATA_DIR / "live_to_shorts.db"
DATABASE_URL = f"sqlite:///{DATABASE_FILE.as_posix()}"

SETTINGS_FILE = DATA_DIR / "settings.json"

# -------------------------------------------------------------- validation ----
ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"}
ALLOWED_SRT_EXTENSIONS = {".srt"}
ALLOWED_CHAT_EXTENSIONS = {".csv", ".txt", ".json", ".jsonl"}
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

# Live-selling recordings are long. Four hours is the supported ceiling; the
# analysis pass reads the file in one stream and keeps only per-second numbers,
# so a longer stream is a time cost, not a memory cost.
MAX_SOURCE_DURATION_SECONDS = 4 * 60 * 60  # 4 hours
MAX_SOURCE_DURATION_MINUTES = MAX_SOURCE_DURATION_SECONDS // 60

# A live-selling clip has room to breathe: show the product, the price, the
# reaction. Clips Kitty keeps every moment that clears the bar; this app does
# the same but offers a target count for the old 10-clip package workflow.
CLIP_MIN_DURATION = 12  # seconds
CLIP_MAX_DURATION = 60  # seconds
CLIP_TARGET_SECONDS = 30
CLIP_TARGET_COUNT = 10
MIN_DELIVERY_CLIPS = 1
# Backwards-compatible name for callers that still ask for the old target.
MAX_SELECTED_CLIPS = CLIP_TARGET_COUNT

OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920
OUTPUT_FPS = 30
DEFAULT_PACKAGE_PRICE = 1888.0

LANGUAGES = ["English", "Tagalog", "Taglish", "Other"]
PLATFORMS = ["TikTok Live", "Facebook Live", "Shopee Live", "Lazada Live", "YouTube Live", "Other"]
PRODUCT_CATEGORIES = [
    "Beauty & Personal Care",
    "Fashion & Apparel",
    "Food & Beverage",
    "Home & Living",
    "Health & Wellness",
    "Electronics & Gadgets",
    "Baby & Kids",
    "Sports & Outdoors",
    "Services",
    "Other",
]

# Clip categories are live-selling behaviours, not generic content types.
CLIP_CATEGORIES = [
    "Product demonstration",
    "Price drop",
    "Bundle deal",
    "Scarcity / urgency",
    "Social proof",
    "Objection handling",
    "Giveaway",
    "Try-on / sizing",
    "Comparison",
    "Unboxing",
    "Testimonial",
    "Call to action",
]

# How a clip is framed. "crop" follows the old left/center/right presets;
# "blur_pad" keeps the whole frame (important when the seller holds a product
# across the frame); "split" puts the seller on top and a product card below;
# "vertical" is a straight 9:16 pass-through for vertical livestreams.
CLIP_LAYOUTS = ["crop", "blur_pad", "split", "vertical"]
CROP_POSITIONS = ["left", "center", "right"]

# --------------------------------------------------------------- settings ----
DEFAULT_SETTINGS: dict = {
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "llama3.2",
    "ollama_enabled": True,
    "whisper_model": "small",
    "whisper_device": "cpu",
    "whisper_compute_type": "int8",
    "whisper_word_timestamps": True,
    # "fast" = batched greedy decoding (~3x faster on CPU; on a real Taglish
    # live it caught the same prices, deals and product names);
    # "accurate" = beam search, slower.
    "speech_mode": "fast",
    # "standard" = 1080x1920, "preview" = 540x960 (faster local drafts)
    "export_mode": "standard",
    "burn_subtitles": True,
    "add_hook_overlay": True,
    "video_preset": "veryfast",
    "video_crf": "20",
    "default_language": "English",
    "subtitle_font_size": 64,
    "hook_font_size": 70,
    # --- clip detection -----------------------------------------------------
    "clip_target_count": 10,
    "clip_min_seconds": CLIP_MIN_DURATION,
    "clip_max_seconds": CLIP_MAX_DURATION,
    "clip_target_seconds": CLIP_TARGET_SECONDS,
    "max_candidates": 40,
    # --- storage -------------------------------------------------------------
    # Delete the recording of a Delivered/Archived project after this many
    # days untouched (its clips stay). 0 keeps recordings forever.
    "cleanup_after_days": 14,
    "quality_bar": 55,
    "analysis_audio": True,
    "analysis_visual": True,
    "analysis_chat": True,
    "llm_copy_enabled": True,
    # Head-to-head rerank of the top 8 moments by the local model (optional).
    "llm_rerank": True,
    # --- framing and overlays ----------------------------------------------
    "default_layout": "crop",
    # Caption / overlay design preset (see ass_service.PRESETS).
    "caption_style": "bold_pop",
    # Jump-cut pauses out of rendered clips: off | gentle | tight
    "pause_removal": "gentle",
    "price_badge_enabled": True,
    "cta_banner_enabled": True,
    "watermark_text": "",
    # Shown on price stickers; "$" is read as pesos in a peso shop.
    "currency": "₱",
    # --- performance --------------------------------------------------------
    # Use the GPU video decoder (NVIDIA CUDA) for analysis when present; the
    # app falls back to the CPU automatically if it fails.
    "hardware_decode": True,
    # --- overnight mode (watch folder) ---------------------------------------
    "overnight_enabled": False,
    "overnight_folder": "",
    "overnight_render": True,
    "overnight_platform": "TikTok Live",
    "overnight_brand_id": "",
}

_settings_lock = threading.Lock()

# Short-lived cache for the Ollama ping (see ollama_check()).
OLLAMA_CACHE_TTL = 8.0  # seconds
_ollama_cache_lock = threading.Lock()
_ollama_cache: dict = {"key": None, "at": 0.0, "value": None}


def create_directories() -> None:
    """Create every local data folder the application needs."""
    for folder in (
        DATA_DIR,
        UPLOADS_DIR,
        THUMBNAILS_DIR,
        TRANSCRIPTS_DIR,
        CLIPS_DIR,
        EXPORTS_DIR,
        TEMP_DIR,
        CHAT_DIR,
        PRODUCTS_DIR,
        ANALYSIS_DIR,
        PROXIES_DIR,
        LOGS_DIR,
        BRANDS_DIR,
    ):
        folder.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict:
    """Read data/settings.json, merged over the defaults."""
    settings = dict(DEFAULT_SETTINGS)
    try:
        if SETTINGS_FILE.exists():
            with SETTINGS_FILE.open("r", encoding="utf-8") as fh:
                stored = json.load(fh)
            if isinstance(stored, dict):
                settings.update({k: v for k, v in stored.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass

    # Environment overrides (see .env.example)
    if os.getenv("OLLAMA_HOST"):
        settings["ollama_url"] = os.environ["OLLAMA_HOST"]
    if os.getenv("OLLAMA_MODEL"):
        settings["ollama_model"] = os.environ["OLLAMA_MODEL"]
    if os.getenv("WHISPER_MODEL"):
        settings["whisper_model"] = os.environ["WHISPER_MODEL"]
    return settings


_currency_cache: dict = {"mtime": None, "value": "₱"}


def currency() -> str:
    """The shop's currency symbol (cached on the settings file's timestamp)."""
    try:
        mtime = SETTINGS_FILE.stat().st_mtime if SETTINGS_FILE.exists() else 0.0
    except OSError:
        mtime = 0.0
    if _currency_cache["mtime"] != mtime:
        _currency_cache["value"] = str(load_settings().get("currency") or "₱")
        _currency_cache["mtime"] = mtime
    return _currency_cache["value"]


def save_settings(updates: dict) -> dict:
    """Merge the given keys into data/settings.json and return the result."""
    with _settings_lock:
        settings = load_settings()
        for key, value in (updates or {}).items():
            if key in DEFAULT_SETTINGS:
                settings[key] = value
        create_directories()
        with SETTINGS_FILE.open("w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2, ensure_ascii=False)
    # Settings can change the Ollama URL/model/enabled flag: drop the ping cache.
    with _ollama_cache_lock:
        _ollama_cache["key"] = None
    return settings


def output_size() -> tuple[int, int]:
    """Output resolution for the current export mode."""
    if load_settings().get("export_mode") == "preview":
        return 540, 960
    return OUTPUT_WIDTH, OUTPUT_HEIGHT


CLIPS_PER_HOUR = 7  # a busy hour of live selling has 7+ clip-worthy moments
MAX_AUTO_CLIPS = 40


def clip_target(project_target: int | None, source_duration: float | None) -> int:
    """How many clips to pick for one live.

    A number the seller typed on the project wins. Otherwise the default of
    10 grows with the live: 7 per hour, so a 3-hour live gets 21, capped at 40.
    """
    target = int(project_target or CLIP_TARGET_COUNT)
    if target != CLIP_TARGET_COUNT:
        return target
    hours = max(0.0, float(source_duration or 0.0)) / 3600
    return max(CLIP_TARGET_COUNT, min(MAX_AUTO_CLIPS, round(hours * CLIPS_PER_HOUR)))


def clip_limits() -> tuple[float, float, float]:
    """(min, max, target) clip length in seconds, from Settings."""
    settings = load_settings()
    try:
        minimum = float(settings.get("clip_min_seconds", CLIP_MIN_DURATION))
        maximum = float(settings.get("clip_max_seconds", CLIP_MAX_DURATION))
        target = float(settings.get("clip_target_seconds", CLIP_TARGET_SECONDS))
    except (TypeError, ValueError):
        minimum, maximum, target = CLIP_MIN_DURATION, CLIP_MAX_DURATION, CLIP_TARGET_SECONDS
    minimum = max(5.0, minimum)
    maximum = max(minimum + 3.0, maximum)
    target = max(minimum, min(maximum, target))
    return minimum, maximum, target


def quality_bar() -> float:
    try:
        return max(0.0, min(100.0, float(load_settings().get("quality_bar", 55))))
    except (TypeError, ValueError):
        return 55.0


# ----------------------------------------------------------- performance -----


def worker_threads() -> int:
    """Threads for heavy local work. Two cores stay free for the UI/browser,
    and the cap keeps per-thread 4K frame buffers from eating RAM."""
    cores = os.cpu_count() or 4
    return max(1, min(8, cores - 2))


_hw_cache: dict = {}


def hw_decode_accel() -> str | None:
    """'cuda' when FFmpeg supports it and an NVIDIA driver is present."""
    if not load_settings().get("hardware_decode", True):
        return None
    if "value" in _hw_cache:
        return _hw_cache["value"]
    value = None
    ffmpeg = find_binary("ffmpeg")
    if ffmpeg and shutil.which("nvidia-smi"):
        try:
            import subprocess

            out = subprocess.run(
                [ffmpeg, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=15
            ).stdout
            if "cuda" in out.split():
                value = "cuda"
        except Exception:  # noqa: BLE001 - optional speed-up only
            value = None
    _hw_cache["value"] = value
    return value


def memory_info() -> dict:
    """Total/available RAM in GB (psutil is optional)."""
    try:
        import psutil

        vm = psutil.virtual_memory()
        return {
            "available": True,
            "total_gb": round(vm.total / 1024 ** 3, 1),
            "free_gb": round(vm.available / 1024 ** 3, 1),
            "percent_used": vm.percent,
        }
    except Exception:  # noqa: BLE001
        return {"available": False, "total_gb": 0, "free_gb": 0, "percent_used": 0}


def disk_free_bytes(path: Path | None = None) -> int:
    try:
        return shutil.disk_usage(str(path or DATA_DIR)).free
    except OSError:
        return 0


# ---------------------------------------------------------------- ffmpeg -----
_COMMON_FFMPEG_DIRS = [
    r"C:\ffmpeg\bin",
    r"C:\ffmpeg",
    r"C:\Program Files\ffmpeg\bin",
    r"D:\ffmpeg\bin",
    "/usr/local/bin",
    "/usr/bin",
    "/opt/homebrew/bin",
]


def find_binary(name: str) -> str | None:
    """Locate ffmpeg/ffprobe on PATH or in a few well known local folders."""
    env_dir = os.getenv("LTS_FFMPEG_DIR", "").strip()
    # The installed app ships its own FFmpeg next to the .exe.
    bundled = [str(EXE_DIR / "ffmpeg")]
    dirs = ([env_dir] if env_dir else []) + bundled + _COMMON_FFMPEG_DIRS
    exe = f"{name}.exe" if os.name == "nt" else name

    for folder in dirs:
        candidate = Path(folder) / exe
        if candidate.exists():
            return str(candidate)

    found = shutil.which(name) or shutil.which(exe)
    if found:
        return found
    for folder in dirs:
        candidate = Path(folder) / name
        if candidate.exists():
            return str(candidate)
    return None


def ffmpeg_info() -> dict:
    """Startup check used by the Settings page and the /api/health endpoint."""
    ffmpeg = find_binary("ffmpeg")
    ffprobe = find_binary("ffprobe")
    return {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "available": bool(ffmpeg and ffprobe),
        "message": (
            "FFmpeg and FFprobe found."
            if (ffmpeg and ffprobe)
            else "FFmpeg/FFprobe not found. Install FFmpeg and add it to PATH, "
            "or set LTS_FFMPEG_DIR (see README)."
        ),
    }


def whisper_available() -> dict:
    """faster-whisper is optional; the app must work without it."""
    try:
        import faster_whisper  # noqa: F401

        return {"available": True, "message": "faster-whisper is installed."}
    except Exception as exc:  # pragma: no cover - depends on the machine
        return {
            "available": False,
            "message": f"faster-whisper not installed ({exc.__class__.__name__}). "
            "You can paste a transcript or import an SRT instead.",
        }


def ollama_check(timeout: float = 1.5, *, force: bool = False) -> dict:
    """Ping the local Ollama server. Never calls an external service.

    The answer is cached for a few seconds: this runs on *every* page render
    and htmx partial, and a blocking HTTP ping per request would add latency
    to every navigation (plus hammer /api/tags in the server log). Settings
    changes and `force=True` bypass the cache.
    """
    settings = load_settings()
    if not settings.get("ollama_enabled", True):
        return {"available": False, "model_ready": False, "models": [],
                "message": "Ollama suggestions disabled in Settings."}

    key = (str(settings.get("ollama_url", "")), str(settings.get("ollama_model", "")))
    now = time.monotonic()
    with _ollama_cache_lock:
        cached = _ollama_cache["value"]
        if (
            not force
            and cached is not None
            and _ollama_cache["key"] == key
            and now - _ollama_cache["at"] < OLLAMA_CACHE_TTL
        ):
            return dict(cached)

    value = _ollama_probe(settings, timeout)
    with _ollama_cache_lock:
        _ollama_cache.update(key=key, at=time.monotonic(), value=value)
    return dict(value)


def _ollama_probe(settings: dict, timeout: float) -> dict:
    """One actual HTTP ping against the local Ollama server."""
    url = str(settings.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/")
    selected = str(settings.get("ollama_model", "") or "")
    try:
        import httpx

        resp = httpx.get(f"{url}/api/tags", timeout=timeout)
        if resp.status_code != 200:
            return {
                "available": False, "model_ready": False, "models": [],
                "message": f"Ollama responded with HTTP {resp.status_code}.",
            }
        models = [m.get("name", "") for m in resp.json().get("models", [])]
        model_ready = bool(selected) and any(
            m.split(":")[0] == selected.split(":")[0] for m in models
        )
        if not models:
            return {
                "available": True, "model_ready": False, "models": [],
                "message": "Ollama is running but no models are pulled. Try: ollama pull llama3.2",
            }
        if not model_ready:
            return {
                "available": True, "model_ready": False, "models": models,
                "message": f"Ollama connected. Model '{selected}' is not pulled - using '{models[0]}'. "
                f"Available: {', '.join(models)}.",
            }
        return {"available": True, "model_ready": True, "models": models, "message": "Ollama connected."}
    except Exception as exc:
        return {
            "available": False, "model_ready": False, "models": [],
            "message": f"Ollama not reachable at {url} ({exc.__class__.__name__}). "
            "Install/start Ollama to use suggestions, or select highlights manually.",
        }
