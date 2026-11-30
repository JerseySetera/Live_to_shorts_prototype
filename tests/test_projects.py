"""Project creation, updates and SQLite relationships."""

from __future__ import annotations

from datetime import datetime

from app import config
from app.models import Clip, Client, ProcessingJob, Project, ProjectStatus, Transcript


def _form(**overrides):
    data = {
        "project_name": "Launch Stream",
        "new_client_name": "Acme Seller",
        "new_client_contact": "seller@example.com",
        "product_category": "Beauty & Personal Care",
        "product_details": "Aloe gel",
        "language": "Taglish",
        "package_price": "1888",
        "deadline": "2026-12-01",
        "source_permission": "on",
        "music_rights_confirmed": "on",
    }
    data.update(overrides)
    return data


def test_create_project(client, fresh_db):
    resp = client.post("/projects", data=_form(), follow_redirects=False)
    assert resp.status_code == 303
    assert "/projects/1" in resp.headers["location"]

    project = fresh_db.query(Project).one()
    assert project.project_name == "Launch Stream"
    assert project.package_price == 1888.0
    assert project.language == "Taglish"
    assert project.source_permission is True
    assert project.deadline is not None and project.deadline.year == 2026
    # permissions confirmed -> the pipeline moves out of DRAFT automatically
    assert project.status == ProjectStatus.WAITING_UPLOAD

    client_row = fresh_db.query(Client).one()
    assert client_row.name == "Acme Seller"
    assert project.client_id == client_row.id


def test_create_project_requires_name(client, fresh_db):
    resp = client.post("/projects", data=_form(project_name=""), follow_redirects=False)
    assert resp.status_code == 303
    assert "err=" in resp.headers["location"]
    assert fresh_db.query(Project).count() == 0


def test_create_project_without_permissions_stays_draft(client, fresh_db):
    data = _form()
    data.pop("source_permission")
    data.pop("music_rights_confirmed")
    client.post("/projects", data=data, follow_redirects=False)
    project = fresh_db.query(Project).one()
    assert project.status == ProjectStatus.DRAFT
    # and it does not advance on its own
    from app.services import status_service

    assert status_service.sync_status(fresh_db, project) == ProjectStatus.DRAFT


def test_update_project(client, fresh_db, project):
    project.status = ProjectStatus.WAITING_UPLOAD
    fresh_db.commit()

    resp = client.post(
        f"/projects/{project.id}",
        data=_form(
            project_name="Renamed Stream",
            language="English",
            package_price="2500",
            product_category="Home & Living",
            deadline="2026-11-30",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303

    fresh_db.refresh(project)
    assert project.project_name == "Renamed Stream"
    assert project.language == "English"
    assert project.package_price == 2500.0
    assert project.product_category == "Home & Living"


def test_update_project_rejects_unknown_language(client, fresh_db, project):
    client.post(
        f"/projects/{project.id}",
        data=_form(language="Klingon"),
        follow_redirects=False,
    )
    fresh_db.refresh(project)
    assert project.language in config.LANGUAGES  # falls back, never stores junk


def test_search_and_filter(client, fresh_db, project):
    other = Project(project_name="Coffee Maker Session", status=ProjectStatus.ARCHIVED)
    fresh_db.add(other)
    fresh_db.commit()

    page = client.get("/projects", params={"q": "Livestream"}).text
    assert "Test Livestream" in page
    assert "Coffee Maker Session" not in page

    page = client.get("/projects", params={"status": "ARCHIVED"}).text
    assert "Coffee Maker Session" in page
    assert "Test Livestream" not in page


def test_delete_project_cascades(client, fresh_db, project):
    fresh_db.add(Clip(project_id=project.id, start_time=0, end_time=20, title="A"))
    fresh_db.add(ProcessingJob(project_id=project.id, job_type="render_clip"))
    fresh_db.commit()

    resp = client.post(f"/projects/{project.id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert fresh_db.query(Project).count() == 0
    assert fresh_db.query(Clip).count() == 0
    assert fresh_db.query(ProcessingJob).count() == 0
    assert fresh_db.query(Transcript).count() == 0


def test_project_api(client, fresh_db, project):
    payload = client.get(f"/api/projects/{project.id}").json()
    assert payload["name"] == "Test Livestream"
    assert payload["source_duration"] == 180.0
    assert payload["allowed_transitions"]


def test_relationships_and_constraints(fresh_db):
    client_row = Client(name="Rel Client", contact="x")
    fresh_db.add(client_row)
    fresh_db.commit()

    project = Project(project_name="Rel Project", client_id=client_row.id,
                      status=ProjectStatus.WAITING_UPLOAD)
    fresh_db.add(project)
    fresh_db.commit()

    fresh_db.add(Transcript(project_id=project.id, transcript_text="hi", segments_json="[]"))
    fresh_db.add(Clip(project_id=project.id, start_time=1, end_time=20))
    fresh_db.add(ProcessingJob(project_id=project.id, job_type="transcribe"))
    fresh_db.commit()

    fresh_db.refresh(project)
    assert project.client.name == "Rel Client"
    assert len(client_row.projects) == 1
    assert len(project.transcripts) == 1
    assert len(project.clips) == 1
    assert len(project.jobs) == 1
    assert project.transcript.transcript_text == "hi"
    assert project.clips[0].project is project

    # deleting the client keeps the project (SET NULL) instead of orphaning rows
    fresh_db.delete(client_row)
    fresh_db.commit()
    fresh_db.refresh(project)
    assert project.client_id is None

    # deleting the project removes every child row
    fresh_db.delete(project)
    fresh_db.commit()
    assert fresh_db.query(Clip).count() == 0
    assert fresh_db.query(Transcript).count() == 0
    assert fresh_db.query(ProcessingJob).count() == 0


def test_timestamps_are_recorded(fresh_db):
    project = Project(project_name="Times")
    fresh_db.add(project)
    fresh_db.commit()
    assert isinstance(project.created_at, datetime)
    assert isinstance(project.updated_at, datetime)
