#!/usr/bin/env python3
"""Live Clip Studio (LIVE-to-Shorts) - local launcher.

Usage:
    python run.py                       start the app on http://127.0.0.1:8000
    python run.py --seed-demo           load sample demo data (clearly labelled)
    python run.py --seed-demo --full    demo data incl. rendered clips + delivery ZIP
    python run.py --check               run dependency checks and exit
    python run.py --port 8080           use another local port
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

# Make sure we run from the project folder no matter where it is invoked from
ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live Clip Studio - local live-selling clipper")
    parser.add_argument("--host", default=os.getenv("LTS_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("LTS_PORT", "8000")))
    parser.add_argument("--no-browser", action="store_true", help="Do not open the web browser")
    parser.add_argument("--seed-demo", action="store_true", help="Load sample demo data")
    parser.add_argument("--full", action="store_true", help="With --seed-demo: also render + deliver")
    parser.add_argument("--check", action="store_true", help="Print dependency checks and exit")
    parser.add_argument("--reset", action="store_true", help="Delete the local database first")
    return parser.parse_args()


def startup_checks() -> int:
    from app import config

    config.create_directories()
    ffmpeg = config.ffmpeg_info()
    whisper = config.whisper_available()
    ollama = config.ollama_check()

    print()
    print(f"  {config.APP_NAME} v{config.APP_VERSION} - startup checks")
    print("  " + "-" * 60)
    print(f"  Data folder    : {config.DATA_DIR}")
    print(f"  Database       : {config.DATABASE_FILE}")
    print(f"  FFmpeg         : {'OK  ' + str(ffmpeg['ffmpeg']) if ffmpeg['available'] else 'MISSING -> ' + ffmpeg['message']}")
    print(f"  FFprobe        : {'OK' if ffmpeg['ffprobe'] else 'MISSING'}")
    print(f"  faster-whisper : {'installed' if whisper['available'] else 'not installed (manual transcript fallback)'}")
    print(f"  Ollama         : {ollama['message']}")
    print("  " + "-" * 60)
    print("  Detection      : local transcript + audio/visual + chat + product catalog")
    print("  Open in browser: http://127.0.0.1:8000  (localhost only)")
    print()

    if not ffmpeg["available"]:
        print("  !! FFmpeg is required for upload validation and video rendering.")
        print("     Windows : winget install Gyan.FFmpeg   (then restart the terminal)")
        print("     macOS   : brew install ffmpeg")
        print("     Linux   : sudo apt install ffmpeg")
        print("     Or set LTS_FFMPEG_DIR to the folder containing ffmpeg.exe")
        print()
        return 1
    return 0


def main() -> int:
    args = parse_args()

    os.environ["LTS_HOST"] = args.host
    os.environ["LTS_PORT"] = str(args.port)

    from app import config

    if args.reset:
        if config.DATABASE_FILE.exists():
            config.DATABASE_FILE.unlink()
            for suffix in ("-wal", "-shm"):
                side = Path(str(config.DATABASE_FILE) + suffix)
                if side.exists():
                    side.unlink()
            print(f"Deleted {config.DATABASE_FILE}")
        else:
            print("No database to delete.")

    code = startup_checks()
    if args.check:
        return 0 if code == 0 else 1

    config.create_directories()

    from app.database import init_db, SessionLocal

    init_db()

    if args.seed_demo:
        from app.seed import seed_demo

        db = SessionLocal()
        try:
            print("Seeding demo data...")
            summary = seed_demo(db, full=args.full)
            print(f"  {summary}")
        finally:
            db.close()

    import uvicorn

    host = args.host
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"  WARNING: binding to {host} exposes this app beyond this machine.")

    if code != 0:
        print("  Starting anyway - you can still use the manual workflow, but video features need FFmpeg.")

    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://{host}:{args.port}")).start()

    print("\n  Press Ctrl+C to stop.\n")
    try:
        uvicorn.run("app.main:app", host=host, port=args.port, log_level="warning", reload=False)
    except KeyboardInterrupt:
        print("\n  Stopping...")
    finally:
        print("  Shutdown complete. Your data stays in:", config.DATA_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
