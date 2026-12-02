"""Desktop (installed) build: data location, bundled FFmpeg, launcher, problem report."""

from __future__ import annotations

import importlib
import io
import json
import os
import zipfile
from pathlib import Path

from app import config
from app.models import ProcessingJob, Transcript


def test_installed_build_keeps_data_in_the_users_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FROZEN", True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config._default_data_dir() == tmp_path / "LiveClipStudio" / "data"


def test_dev_build_keeps_data_next_to_the_code(monkeypatch):
    monkeypatch.setattr(config, "FROZEN", False)
    assert config._default_data_dir() == config.BASE_DIR / "data"


def test_bundled_ffmpeg_is_found_first(monkeypatch, tmp_path):
    bundled = tmp_path / "ffmpeg"
    bundled.mkdir()
    exe = bundled / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    exe.write_bytes(b"")
    monkeypatch.setattr(config, "EXE_DIR", tmp_path)
    monkeypatch.delenv("LTS_FFMPEG_DIR", raising=False)
    assert Path(config.find_binary("ffmpeg")) == exe


def test_launcher_picks_a_free_port_and_reuses_a_running_app(monkeypatch):
    desktop = importlib.import_module("desktop")
    port = desktop._free_port()
    assert 1024 < port < 65536
    desktop._port_file().write_text(str(port), encoding="utf-8")
    try:
        monkeypatch.setattr(desktop, "_ping", lambda p, timeout=1.0: p == port)
        assert desktop._already_running() == port
        monkeypatch.setattr(desktop, "_ping", lambda p, timeout=1.0: False)
        assert desktop._already_running() is None  # stale file from a crash
    finally:
        desktop._port_file().unlink(missing_ok=True)


def test_problem_report_has_diagnostics_but_no_private_content(client, fresh_db, project):
    project.project_name = "Secret Client Launch"
    fresh_db.add(Transcript(project_id=project.id, transcript_text="private words here",
                            segments_json="[]", origin="manual"))
    fresh_db.add(ProcessingJob(project_id=project.id, job_type="render_clip", status="FAILED",
                               error_message="FFmpeg failed (exit 1): boom"))
    fresh_db.commit()
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    (config.LOGS_DIR / "app.log").write_text("12:00 | ERROR | lts | something broke\n", encoding="utf-8")

    resp = client.get("/support/report.zip")
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = set(zf.namelist())
    assert {"system.json", "settings.json", "recent_jobs.json", "projects.json", "README.txt"} <= names
    assert "logs/app.log" in names
    system = json.loads(zf.read("system.json"))
    assert system["app"].startswith(config.APP_NAME) and "ram_total_gb" in system
    jobs = json.loads(zf.read("recent_jobs.json"))
    assert jobs[0]["error"].startswith("FFmpeg failed")
    everything = b"".join(zf.read(n) for n in names)
    assert b"Secret Client Launch" not in everything
    assert b"private words here" not in everything


def test_settings_offers_the_problem_report(client):
    page = client.get("/settings").text
    assert 'href="/support/report.zip"' in page
