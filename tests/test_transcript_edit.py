"""Fixing transcript words and re-rendering the clips that show them."""

from __future__ import annotations

import json

from app.models import Client, Clip, ClipStatus, ProcessingJob
from app.services import transcript_edit_service as tes


SEGS = [
    {"start": 0.0, "end": 4.0, "text": "Lakos white is the code",
     "words": [{"word": "Lakos", "start": 0.0, "end": 0.8}, {"word": "white", "start": 0.8, "end": 1.6},
               {"word": "is", "start": 1.6, "end": 2.0}, {"word": "the", "start": 2.0, "end": 2.4},
               {"word": "code", "start": 2.4, "end": 3.0}]},
    {"start": 30.0, "end": 34.0, "text": "190 po yung price niya"},
    {"start": 60.0, "end": 62.0, "text": "uh uh"},
]


def test_same_word_count_keeps_exact_timing():
    out, changed = tes.apply_edits(SEGS, {0: "Lacoste white is the code"})
    assert out[0]["words"][0] == {"word": "Lacoste", "start": 0.0, "end": 0.8}
    assert out[0]["words"][4]["end"] == 3.0 and changed == [(0.0, 4.0)]
    assert SEGS[0]["text"] == "Lakos white is the code"  # input untouched


def test_new_word_count_is_retimed_inside_the_line_and_empty_deletes():
    out, changed = tes.apply_edits(SEGS, {0: "Lacoste All White", 2: "  "})
    words = out[0]["words"]
    assert [w["word"] for w in words] == ["Lacoste", "All", "White"]
    assert words[0]["start"] == 0.0 and abs(words[-1]["end"] - 3.0) < 0.01
    assert len(out) == 2 and len(changed) == 2  # "uh uh" removed


def test_replace_everywhere_whole_words_only():
    edits, n = tes.replace_everywhere(SEGS + [{"start": 70, "end": 72, "text": "lakos lakoste"}], "lakos", "Lacoste")
    assert n == 2 and edits[0].startswith("Lacoste") and edits[3] == "Lacoste lakoste"


def _setup(fresh_db, project, transcript, tmp_path):
    transcript.segments_json = json.dumps(SEGS)
    out = tmp_path / "c.mp4"
    out.write_bytes(b"x")
    done = Clip(project_id=project.id, start_time=0, end_time=20, title="Lakos deal", status=ClipStatus.APPROVED,
                output_path=str(out))
    other = Clip(project_id=project.id, start_time=50, end_time=58, title="Other", status=ClipStatus.RENDERED,
                 output_path=str(out))
    fresh_db.add_all([done, other])
    fresh_db.commit()
    fresh_db.refresh(project)
    return done, other


def test_editor_page_save_marks_clips_and_rerender(client, fresh_db, project, transcript, tmp_path):
    done, other = _setup(fresh_db, project, transcript, tmp_path)
    page = client.get(f"/projects/{project.id}/transcript").text
    assert "Lakos white is the code" in page and "Replace a word everywhere" in page
    clip_page = client.get(f"/projects/{project.id}/transcript?start=0&end=20").text
    assert "Lakos deal" in clip_page and "190 po yung" not in clip_page  # only the clip's lines
    r = client.post(f"/projects/{project.id}/transcript/edit", data={"seg_0": "Lacoste white is the code"},
                    follow_redirects=False)
    assert "1+finished+clip" in r.headers["location"]
    fresh_db.refresh(done)
    fresh_db.refresh(other)
    assert done.captions_stale and not other.captions_stale
    fresh_db.refresh(transcript)
    assert "Lacoste white" in transcript.transcript_text
    review = client.get(f"/projects/{project.id}/clips").text
    assert "Words were fixed in this clip" in review and "Re-render 1 with fixed words" in review
    client.post(f"/projects/{project.id}/clips/rerender-captions")
    fresh_db.refresh(done)
    assert done.status == ClipStatus.SELECTED
    assert fresh_db.query(ProcessingJob).filter_by(clip_id=done.id, job_type="render_clip").count() == 1


def test_replace_all_and_remember_for_brand(client, fresh_db, project, transcript, tmp_path):
    brand = Client(name="Snowtee")
    fresh_db.add(brand)
    fresh_db.flush()
    project.client_id = brand.id
    _setup(fresh_db, project, transcript, tmp_path)
    r = client.post(f"/projects/{project.id}/transcript/replace",
                    data={"find": "lakos", "replace": "Lacoste", "remember": "on"}, follow_redirects=False)
    assert "Replaced" in r.headers["location"] and "Remembered" in r.headers["location"]
    fresh_db.refresh(transcript)
    fresh_db.refresh(brand)
    assert transcript.transcript_text.startswith("Lacoste") and "lakos = Lacoste" in brand.word_fixes
    r = client.post(f"/projects/{project.id}/transcript/replace", data={"find": "zzz", "replace": "y"},
                    follow_redirects=False)
    assert "was+not+found" in r.headers["location"]


def test_render_clears_the_stale_flag(fresh_db, project, transcript, dummy_video):
    from app.services import job_service

    project.source_video_path = str(dummy_video)
    project.source_duration = 60.0
    clip = Clip(project_id=project.id, start_time=2, end_time=14, title="t", status=ClipStatus.SELECTED,
                captions_stale=True, remove_pauses=False)
    fresh_db.add(clip)
    fresh_db.commit()
    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)
    fresh_db.refresh(clip)
    assert clip.status == ClipStatus.RENDERED and clip.captions_stale is False
