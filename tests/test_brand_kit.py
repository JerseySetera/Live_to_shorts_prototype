"""Phase 1: brand kit, agency mode, Price Sync, product-name fixer, teaser."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from app import config
from app.models import Client, Clip, ClipStatus, JobStatus, Product, Project, Transcript
from app.services import ass_service, brand_service, job_service, packaging_service, video_service


# ------------------------------------------------------------- name fixes ---


def test_fix_text_uses_explicit_fixes_and_close_spellings():
    vocab = ["Lacoste", "Court", "Active"]
    fixes = brand_service.parse_fixes("Locos = Lacoste\nBaileese=Bailey's")
    assert brand_service.fix_text("Locos white", vocab, fixes) == "Lacoste white"
    assert brand_service.fix_text("lacost cort", vocab, fixes) == "Lacoste Court"
    assert brand_service.fix_text("Baileese brown", vocab, fixes) == "Bailey's brown"
    # ordinary and Taglish words are never "corrected"
    assert brand_service.fix_text("the store, ganda, size 9", vocab + ["Storm"], {}) == "the store, ganda, size 9"


def test_fix_segments_corrects_words_and_text(fresh_db, project):
    fresh_db.add(Product(project_id=project.id, name="Lacoste Court", price_text="₱190"))
    fresh_db.commit()
    fresh_db.refresh(project)
    seg = {"start": 0, "end": 2, "text": "lacost cort", "words": [
        {"word": "lacost", "start": 0, "end": 1}, {"word": "cort", "start": 1, "end": 2}]}
    fixed = brand_service.fix_segments([seg], project)[0]
    assert fixed["text"] == "Lacoste Court"
    assert [w["word"] for w in fixed["words"]] == ["Lacoste", "Court"]
    assert seg["text"] == "lacost cort"  # original untouched


def test_hotwords_include_products_and_brand_fixes(fresh_db, project):
    brand = Client(name="Snowtee", word_fixes="Locos=Lacoste")
    fresh_db.add(brand)
    fresh_db.flush()
    project.client_id = brand.id
    fresh_db.add(Product(project_id=project.id, name="Elite Active", aliases="code active"))
    fresh_db.commit()
    fresh_db.refresh(project)
    words = brand_service.hotwords(project)
    assert "Elite" in words and "Active" in words and "Lacoste" in words


# ---------------------------------------------------------------- teaser ----


def test_teaser_line():
    brand = Client(name="x", live_schedule="Mon-Sat 8PM", teaser_enabled=True, teaser_text="")
    assert brand_service.teaser_line(brand) == "LIVE ulit Mon-Sat 8PM!"
    brand.teaser_text = "Join us {schedule} sa TikTok"
    assert brand_service.teaser_line(brand) == "Join us Mon-Sat 8PM sa TikTok"
    brand.live_schedule = ""
    assert brand_service.teaser_line(brand) == ""  # no schedule, no teaser
    brand.teaser_text, brand.teaser_enabled = "Follow us!", False
    assert brand_service.teaser_line(brand) == ""


def test_ass_teaser_and_accent():
    doc = ass_service.build_clip_ass([], 20.0, hook="Hook", cta="Tap the basket",
                                     teaser="LIVE ulit 8PM!", accent="#16A8A0", style="bold_pop")
    teaser = [l for l in doc.splitlines() if ",Teaser," in l]
    assert teaser and teaser[0].split(",")[1] == "0:00:17.00"  # last 3 seconds
    hook_style = next(l for l in doc.splitlines() if l.startswith("Style: Hook,"))
    assert ass_service.ass_color("#16A8A0") in hook_style  # brand colour box
    assert hook_style.split(",")[3] == ass_service.ass_color("#FFFFFF")  # white text on teal
    light = ass_service.build_clip_ass([], 20.0, hook="Hook", accent="#FFE66B", style="bold_pop")
    light_hook = next(l for l in light.splitlines() if l.startswith("Style: Hook,"))
    assert light_hook.split(",")[3] == ass_service.ass_color("#111111")  # dark text on a light colour
    short = ass_service.build_clip_ass([], 6.0, teaser="LIVE!", style="bold_pop")
    assert ",Teaser," not in short.split("[Events]")[1]  # too short for a teaser


def test_logo_overlay_in_render_command():
    cmd = video_service.build_render_command("ffmpeg", "s.mp4", 0, 20, "o.mp4", ass_name="clip.ass",
                                             logo_name="logo.png", width=1080, height=1920)
    vf = cmd[cmd.index("-vf") + 1]
    assert "movie=logo.png" in vf and "[base][lg]overlay=W-w-" in vf and vf.endswith("ass=clip.ass[out]")


# ------------------------------------------------------------ Price Sync ----


def _rendered_clip(db, project, product, shown, tmp_path):
    out = tmp_path / f"clip_{shown}.mp4"
    out.write_bytes(b"x")
    clip = Clip(project_id=project.id, start_time=0, end_time=20, title="c", status=ClipStatus.APPROVED,
                product_id=product.id, price_text="₱999", output_path=str(out), rendered_price=shown)
    db.add(clip)
    db.commit()
    return clip


def test_product_price_wins_and_stale_clips_are_found(fresh_db, project, tmp_path):
    product = Product(project_id=project.id, name="Court", price_text="₱190")
    fresh_db.add(product)
    fresh_db.commit()
    clip = _rendered_clip(fresh_db, project, product, "₱190", tmp_path)
    assert brand_service.current_price(clip, product) == "₱190"  # listing beats the spoken ₱999
    fresh_db.refresh(project)
    assert brand_service.stale_clips(project) == {}
    product.price_text = "₱180"
    fresh_db.commit()
    fresh_db.refresh(project)
    assert brand_service.stale_clips(project) == {clip.id: ("₱190", "₱180")}


def test_delivery_is_blocked_while_a_clip_shows_an_old_price(fresh_db, project, tmp_path):
    product = Product(project_id=project.id, name="Court", price_text="₱180")
    fresh_db.add(product)
    fresh_db.commit()
    _rendered_clip(fresh_db, project, product, "₱190", tmp_path)
    fresh_db.refresh(project)
    with pytest.raises(packaging_service.DeliveryError, match="old price"):
        packaging_service.validate_ready(project)


def test_update_old_prices_rerenders_and_needs_reapproval(client, fresh_db, project, tmp_path):
    product = Product(project_id=project.id, name="Court", price_text="₱180")
    fresh_db.add(product)
    fresh_db.commit()
    clip = _rendered_clip(fresh_db, project, product, "₱190", tmp_path)
    page = client.get(f"/projects/{project.id}/clips").text
    assert "Old price in this clip: ₱190, now ₱180" in page and "Update 1 old price" in page
    client.post(f"/projects/{project.id}/clips/refresh-prices")
    fresh_db.refresh(clip)
    assert clip.status == ClipStatus.SELECTED
    from app.models import ProcessingJob

    assert fresh_db.query(ProcessingJob).filter_by(clip_id=clip.id, job_type="render_clip").count() == 1


def test_price_change_points_to_affected_clips(client, fresh_db, project, tmp_path):
    product = Product(project_id=project.id, name="Court", price_text="₱190")
    fresh_db.add(product)
    fresh_db.commit()
    _rendered_clip(fresh_db, project, product, "₱190", tmp_path)
    resp = client.post(f"/projects/{project.id}/products/{product.id}/update",
                       data={"name": "Court", "price_text": "₱180"}, follow_redirects=False)
    assert "/clips" in resp.headers["location"] and "old+price" in resp.headers["location"]


# --------------------------------------------------- brands / agency mode ---


def _png(color=(255, 0, 0, 255)):
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


def test_brand_crud_logo_and_preview(client, fresh_db):
    resp = client.post("/brands", data={"name": "Snowtee", "handle": "snowtee.live"}, follow_redirects=False)
    brand_id = int(resp.headers["location"].split("/brands/")[1].split("?")[0])
    brand = fresh_db.get(Client, brand_id)
    assert brand.handle == "@snowtee.live"

    client.post(f"/brands/{brand_id}", data={
        "name": "Snowtee", "handle": "@snowtee.live", "accent_color": "#16a8a0", "caption_preset": "clean_box",
        "live_schedule": "Mon-Sat 8PM", "teaser_enabled": "on", "word_fixes": "Locos=Lacoste",
    }, files={"logo_file": ("logo.png", _png(), "image/png")})
    fresh_db.expire_all()
    brand = fresh_db.get(Client, brand_id)
    assert brand.accent_color == "#16A8A0" and brand.caption_preset == "clean_box"
    assert Path(brand.logo_path).exists() and brand.logo_path.endswith(".png")
    page = client.get(f"/brands/{brand_id}").text
    assert "LIVE ulit Mon-Sat 8PM!" in page
    if config.find_binary("ffmpeg"):
        prev = client.get(f"/brands/{brand_id}/preview.png")
        assert prev.status_code == 200 and prev.content[:4] == b"\x89PNG"
    assert client.get(brand.logo_url).status_code == 200

    bad = client.post(f"/brands/{brand_id}", data={"name": "Snowtee"},
                      files={"logo_file": ("logo.png", b"not an image", "image/png")}, follow_redirects=False)
    assert "readable+image" in bad.headers["location"]


def test_deleting_a_brand_keeps_its_projects(client, fresh_db, project):
    brand = Client(name="Gone")
    fresh_db.add(brand)
    fresh_db.flush()
    project.client_id = brand.id
    fresh_db.commit()
    client.post(f"/brands/{brand.id}/delete")
    fresh_db.expire_all()
    assert fresh_db.get(Project, project.id).client_id is None


def test_home_filters_by_brand(client, fresh_db, project):
    a, b = Client(name="Shop A"), Client(name="Shop B")
    fresh_db.add_all([a, b])
    fresh_db.flush()
    project.client_id = a.id
    other = Project(project_name="Other shop live", client_id=b.id, source_permission=True,
                    music_rights_confirmed=True)
    fresh_db.add(other)
    fresh_db.commit()
    page = client.get(f"/?brand={a.id}").text
    assert project.project_name in page and "Other shop live" not in page
    assert "All brands" in page and "Shop B" in page


# --------------------------------------------- render uses the brand kit ----


def test_render_applies_brand_kit_and_records_price(fresh_db, project, transcript, dummy_video, tmp_path):
    logo = tmp_path / "logo.png"
    logo.write_bytes(_png((0, 200, 0, 255)))
    brand = Client(name="Snowtee", handle="@snowtee.live", accent_color="#16A8A0", logo_path=str(logo),
                   live_schedule="8PM", teaser_enabled=True, caption_preset="clean_box")
    fresh_db.add(brand)
    fresh_db.flush()
    project.client_id = brand.id
    project.source_video_path = str(dummy_video)
    project.source_duration = 60.0
    product = Product(project_id=project.id, name="Court", price_text="₱190")
    fresh_db.add(product)
    fresh_db.flush()
    clip = Clip(project_id=project.id, start_time=5, end_time=25, title="Deal", hook="Six pairs",
                price_text="₱999", cta="Tap the basket", status=ClipStatus.SELECTED, product_id=product.id,
                remove_pauses=False)
    fresh_db.add(clip)
    fresh_db.commit()
    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)
    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert clip.rendered_price == "₱190"  # product list price, not the spoken ₱999
    doc = (Path(clip.output_path).parent / "clip.ass").read_text(encoding="utf-8")
    assert "LIVE ULIT 8PM!" in doc.upper() and "@snowtee.live" in doc
    assert "Segoe UI Semibold" in doc  # brand's caption style
    assert (Path(clip.output_path).parent / "logo.png").exists()
