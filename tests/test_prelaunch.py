"""Pre-pilot fixes: cross-site protection, privacy notice, storage cleanup, clip count."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta

import pytest

from app import config, models, security
from app.services import cleanup_service

H = {"host": "127.0.0.1:8000"}


# ------------------------------------------------------------- security ----
@pytest.mark.parametrize("headers,method,path,blocked", [
    ({"host": "127.0.0.1:8000"}, "GET", "/", False),
    ({"host": "localhost:8000"}, "POST", "/settings", False),
    ({"host": "[::1]:8000"}, "GET", "/", False),
    ({"host": "evil.example:8000"}, "GET", "/", True),  # DNS rebinding
    ({**H, "origin": "https://evil.example"}, "POST", "/projects/1/delete", True),
    ({**H, "origin": "http://127.0.0.1:8000"}, "POST", "/projects/1/delete", False),
    ({**H, "referer": "https://evil.example/x"}, "POST", "/settings", True),
    ({**H, "origin": "null"}, "POST", "/settings", True),
    ({**H, "origin": "http://localhost:3000"}, "POST", "/settings", True),  # another local app
    ({**H, "origin": "http://127.0.0.1:3000"}, "POST", "/settings", True),
    ({**H, "sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors", "sec-fetch-dest": "video"},
     "GET", "/media/uploads/project_1/a.mp4", True),
    ({**H, "sec-fetch-site": "cross-site", "sec-fetch-mode": "cors"}, "GET", "/projects/1/mine", True),
    ({**H, "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"},
     "GET", "/", False),  # following a plain link still works
    ({**H, "sec-fetch-site": "same-origin"}, "POST", "/settings", False),
])
def test_security_check(headers, method, path, blocked):
    assert (security.check(method, path, headers) is not None) is blocked


def test_middleware_blocks_and_sets_headers(client):
    ok = client.get("/api/ping")
    assert ok.status_code == 200 and ok.headers["cross-origin-resource-policy"] == "same-origin"
    assert client.get("/api/ping", headers={"host": "attacker.test"}).status_code == 403
    r = client.post("/settings/storage", data={"cleanup_after_days": "3"},
                    headers={"origin": "https://evil.example"})
    assert client.post("/settings/storage", data={"cleanup_after_days": "3"},
                       headers={"origin": "http://testserver"}, follow_redirects=False).status_code == 303
    assert r.status_code == 403 and "Blocked" in r.text


def test_extra_hosts_from_env(monkeypatch):
    monkeypatch.setenv("LTS_ALLOWED_HOSTS", "studio.lan")
    assert security.check("GET", "/", {"host": "studio.lan:8000"}) is None


# -------------------------------------------------------------- privacy ----
def test_privacy_page_and_links(client, project):
    page = client.get("/privacy").text
    assert "Data Privacy Act" in page and "controller" in page and str(config.DATA_DIR) in page
    assert 'href="/privacy"' in client.get("/").text


# -------------------------------------------------------------- cleanup ----
def _aged(path, days):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(b"x" * 1000)
    old = time.time() - days * 86400
    os.utime(path, (old, old))
    return path


def test_cleanup_removes_leftovers_and_finished_recordings(fresh_db, project):
    db = fresh_db
    folder = config.UPLOADS_DIR / f"project_{project.id}"
    source = _aged(folder / "live.mp4", 30)
    replaced = _aged(folder / "old.mp4.replaced_20260101000000", 2)
    fresh_replaced = _aged(folder / "new.mp4.replaced_20260102000000", 0)
    orphan = _aged(config.UPLOADS_DIR / "project_9999" / "gone.mp4", 2)
    _aged(orphan.parent, 2)
    project.source_video_path = str(source)
    project.status = models.ProjectStatus.DELIVERED
    db.commit()
    db.query(models.Project).filter_by(id=project.id).update(
        {"updated_at": datetime.utcnow() - timedelta(days=30)})
    db.commit()

    result = cleanup_service.run(db, days=14)

    assert not replaced.exists() and not orphan.parent.exists() and not source.exists()
    assert fresh_replaced.exists()  # a day's grace
    db.refresh(project)
    assert project.source_video_path == "" and project.status == models.ProjectStatus.DELIVERED
    assert result.sources == ["Test Livestream"] and result.freed >= 3000


def test_cleanup_keeps_active_recent_and_linked_recordings(fresh_db, project, tmp_path):
    db = fresh_db
    linked = _aged(tmp_path / "my_live.mp4", 30)  # outside the app's folder
    project.source_video_path = str(linked)
    project.status = models.ProjectStatus.DELIVERED
    db.commit()
    db.query(models.Project).filter_by(id=project.id).update(
        {"updated_at": datetime.utcnow() - timedelta(days=30)})
    db.commit()
    cleanup_service.run(db, days=14)
    assert linked.exists()  # only forgotten, never deleted

    project.source_video_path = str(linked)
    project.status = models.ProjectStatus.NEEDS_REVIEW  # still being worked on
    db.commit()
    db.query(models.Project).filter_by(id=project.id).update(
        {"updated_at": datetime.utcnow() - timedelta(days=30)})
    db.commit()
    cleanup_service.run(db, days=14)
    db.refresh(project)
    assert project.source_video_path == str(linked)
    assert cleanup_service.run(db, days=0).sources == []


def test_storage_settings_section(client):
    page = client.get("/settings").text
    assert 'id="storage"' in page and "Free up space now" in page
    r = client.post("/settings/storage", data={"cleanup_after_days": "7", "clean_now": "1"}, follow_redirects=False)
    assert r.status_code == 303 and config.load_settings()["cleanup_after_days"] == 7


# ----------------------------------------------------------- clip count ----
@pytest.mark.parametrize("target,duration,expected", [
    (10, 180, 10),           # short test video: the default
    (10, 3 * 3600, 21),      # 3-hour live
    (10, 4 * 3600, 28),
    (10, 8 * 3600, 40),      # capped
    (5, 3 * 3600, 5),        # a number the seller typed wins
    (None, 0, 10),
])
def test_clip_target_scales_with_live_length(target, duration, expected):
    assert config.clip_target(target, duration) == expected
