"""LIVE-to-Shorts - local FastAPI application.

Runs on 127.0.0.1 only. No cloud storage, no cloud database, no external APIs.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import config
from app.database import init_db, SessionLocal
from app.routers import (
    analytics,
    brands,
    insights,
    clips,
    dashboard,
    deliveries,
    processing,
    projects,
    settings,
    support,
    styles,
    transcript_edit,
    uploads,
)
from app.services import job_service, share_service, watch_service

_LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt="%H:%M:%S")
logger = logging.getLogger("lts")


def _add_file_log() -> None:
    """Keep a log on disk (5 x 2 MB) so a tester's problem report has it."""
    from logging.handlers import RotatingFileHandler

    try:
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            config.LOGS_DIR / "app.log", maxBytes=2 * 1024 * 1024, backupCount=4, encoding="utf-8"
        )
    except OSError:
        return
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)


_add_file_log()

MEDIA_EXTENSIONS = {
    ".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi", ".jpg", ".jpeg", ".png",
    ".srt", ".vtt", ".csv", ".zip", ".txt", ".wav", ".mp3",
}
# Never serve the database or config files over HTTP.
BLOCKED_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".json", ".py", ".pyc", ".log", ".env"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.create_directories()
    init_db()

    db = SessionLocal()
    try:
        recovered = job_service.recover_interrupted(db)
        try:
            from app.services import cleanup_service

            cleanup_service.run(db)
        except Exception:  # noqa: BLE001 - cleanup must never stop the app starting
            logger.exception("Storage cleanup failed")
    finally:
        db.close()

    # Half-finished uploads from a crash or a closed tab: no upload can be in
    # flight while the server is starting, so they are safe to remove.
    for leftover in config.UPLOADS_DIR.glob("*/.incoming_*.partial"):
        try:
            leftover.unlink()
        except OSError:
            pass

    ffmpeg = config.ffmpeg_info()
    whisper = config.whisper_available()
    ollama = config.ollama_check()

    worker: JobWorker | None = None
    if os.getenv("LTS_DISABLE_WORKER", "") != "1":
        worker = job_service.JobWorker(poll_interval=1.0)
        worker.start()
        app.state.worker = worker
        watcher = watch_service.FolderWatcher()
        watcher.start()
        app.state.watcher = watcher

    logger.info("=" * 68)
    logger.info(" %s v%s - local prototype", config.APP_NAME, config.APP_VERSION)
    logger.info(" Data directory : %s", config.DATA_DIR)
    logger.info(" Open in browser: http://%s:%s", os.getenv("LTS_HOST", "127.0.0.1"), os.getenv("LTS_PORT", "8000"))
    logger.info(" FFmpeg/FFprobe : %s", "OK" if ffmpeg["available"] else "MISSING")
    logger.info(" faster-whisper : %s", "installed" if whisper["available"] else "not installed (manual fallback)")
    logger.info(" Ollama         : %s", ollama["message"])
    if recovered:
        logger.warning(" Re-queued %d job(s) interrupted by a previous shutdown.", recovered)
    if not ffmpeg["available"]:
        logger.error(" FFmpeg is REQUIRED for upload validation and rendering: %s", ffmpeg["message"])
    logger.info("=" * 68)

    try:
        yield
    finally:
        if getattr(app.state, "watcher", None) is not None:
            app.state.watcher.stop()
        if worker is not None:
            logger.info("Shutting down: stopping the background job worker...")
            worker.stop()
            worker.join(timeout=10)
        share_service.stop()
        logger.info("Shutdown complete. All data is stored in %s", config.DATA_DIR)


def create_app() -> FastAPI:
    app = FastAPI(
        title=config.APP_NAME,
        version=config.APP_VERSION,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    from app import security

    app.middleware("http")(security.middleware)
    app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")

    app.include_router(dashboard.router)
    app.include_router(projects.router)
    app.include_router(uploads.router)
    app.include_router(processing.router)
    app.include_router(clips.router)
    app.include_router(deliveries.router)
    app.include_router(analytics.router)
    app.include_router(settings.router)
    app.include_router(support.router)
    app.include_router(brands.router)
    app.include_router(insights.router)
    app.include_router(transcript_edit.router)
    app.include_router(styles.router)

    # ---------------------------------------------------------- media files --
    @app.get("/media/{file_path:path}", include_in_schema=False)
    def media(file_path: str, request: Request):
        target = (config.DATA_DIR / file_path).resolve()
        try:
            target.relative_to(config.DATA_DIR.resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail="Not found")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        if target.suffix.lower() in BLOCKED_SUFFIXES:
            raise HTTPException(status_code=403, detail="Not served")
        if target.suffix.lower() not in MEDIA_EXTENSIONS:
            raise HTTPException(status_code=403, detail="Unsupported media type")

        headers = {"Cache-Control": "no-store"}
        range_header = request.headers.get("range")
        if range_header:
            headers["Accept-Ranges"] = "bytes"
        return FileResponse(target, headers=headers)

    @app.get("/api/ping", include_in_schema=False)
    def ping():
        return {"ok": True, "app": config.APP_NAME, "version": config.APP_VERSION}

    # ------------------------------------------------------------ 404 / 500 --
    # Flash messages ride in the query string, so they MUST be URL-encoded:
    # raw paths/errors contain spaces, '&', '#' or non-ASCII that would
    # truncate or corrupt the message the next page reads back.

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/") or request.url.path.startswith("/media/"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        if exc.status_code == 404:
            return RedirectResponse(
                url=f"/?{urlencode({'err': f'Page not found: {request.url.path}'})}",
                status_code=303,
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": str(exc)}, status_code=500)
        message = str(exc)[:200] or exc.__class__.__name__
        if request.method != "GET":
            # Back to the page the form was on (never to the failing URL).
            back = request.headers.get("referer") or "/"
            sep = "&" if "?" in back else "?"
            return RedirectResponse(url=f"{back.split('#')[0]}{sep}{urlencode({'err': message})}", status_code=303)
        # A GET that fails would redirect to itself forever: show a page instead.
        import html as _html

        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Something went wrong</title>"
            "<body style='font-family:Segoe UI,system-ui,sans-serif;background:#17151c;color:#f3eff7;"
            "padding:48px;max-width:640px'><h1 style='font-family:Bahnschrift,sans-serif'>This page "
            "couldn't load</h1><p style='color:#b3abbf'>" + _html.escape(message) + "</p>"
            "<p>Please <a style='color:#ffd23f' href='/support/report.zip'>save a problem report</a> "
            "and send it to whoever invited you to the beta.</p>"
            "<p><a style='color:#ffd23f' href='/'>Back to projects</a></p></body>",
            status_code=500,
        )

    return app


app = create_app()


def main() -> None:  # pragma: no cover - CLI entry point
    import uvicorn

    host = os.getenv("LTS_HOST", "127.0.0.1")
    port = int(os.getenv("LTS_PORT", "8000"))
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning("Binding to %s exposes this app beyond your machine.", host)
    uvicorn.run("app.main:app", host=host, port=port, log_level="warning", reload=False)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
