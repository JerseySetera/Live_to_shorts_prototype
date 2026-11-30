"""Shared test fixtures.

LTS_DATA_DIR is set *before* any application import so every test runs against
a throw-away local data folder and its own SQLite database.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

# --- isolate the app before importing it -------------------------------------
_TEST_DATA = Path(tempfile.mkdtemp(prefix="lts_test_data_"))
os.environ["LTS_DATA_DIR"] = str(_TEST_DATA)
os.environ["LTS_DISABLE_WORKER"] = "1"  # jobs are executed manually in tests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402

config.create_directories()

from app.database import Base, SessionLocal, engine, init_db  # noqa: E402
from app import models  # noqa: E402,F401


@pytest.fixture(autouse=True)
def fresh_db():
    """Drop and recreate every table before each test."""
    Base.metadata.drop_all(bind=engine)
    init_db()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def client(fresh_db):
    """FastAPI test client (no background worker)."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, raise_server_exceptions=True) as test_client:
        yield test_client


@pytest.fixture()
def project(fresh_db):
    """A project with confirmed permissions and a 180 s source duration."""
    project = models.Project(
        project_name="Test Livestream",
        product_category="Fashion & Apparel",
        product_details="Cotton tee",
        language="Taglish",
        package_price=1888.0,
        status=models.ProjectStatus.DRAFT,
        source_permission=True,
        music_rights_confirmed=True,
        source_video_path=str(config.UPLOADS_DIR / "test_source.mp4"),
        source_duration=180.0,
    )
    fresh_db.add(project)
    fresh_db.commit()
    fresh_db.refresh(project)
    return project


@pytest.fixture()
def transcript(project, fresh_db):
    """A short timestamped transcript for the test project."""
    segments = [
        {"start": 0.0, "end": 12.0, "text": "Welcome to our live selling session tonight."},
        {"start": 12.0, "end": 30.0, "text": "Let me show you the fabric of this shirt."},
        {"start": 30.0, "end": 60.0, "text": "It is one hundred percent cotton and pre shrunk."},
        {"start": 60.0, "end": 95.0, "text": "A lot of you asked if it shrinks, here is the answer."},
        {"start": 95.0, "end": 130.0, "text": "We weighed it live and it is two hundred grams."},
        {"start": 130.0, "end": 170.0, "text": "If you take two pieces today you get a bundle price."},
        {"start": 170.0, "end": 180.0, "text": "Thanks for watching, comment your size below."},
    ]
    import json

    transcript = models.Transcript(
        project_id=project.id,
        transcript_text=" ".join(s["text"] for s in segments),
        segments_json=json.dumps(segments),
        srt_path="",
        origin="manual",
    )
    fresh_db.add(transcript)
    fresh_db.commit()
    fresh_db.refresh(transcript)
    return transcript


@pytest.fixture()
def dummy_video(tmp_path):
    """A tiny real MP4 produced by FFmpeg (skipped when FFmpeg is missing)."""
    if not config.find_binary("ffmpeg") or not config.find_binary("ffprobe"):
        pytest.skip("FFmpeg not installed on this machine")
    import subprocess

    target = tmp_path / "source.mp4"
    cmd = [
        config.find_binary("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15:duration=60",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=60",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-shortest", str(target),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    return target
