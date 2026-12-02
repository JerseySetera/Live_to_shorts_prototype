"""CTA buttons, new presets and seller-made custom styles."""

from __future__ import annotations

import pytest

from app import config
from app.services import ass_service as A

CLIP = [{"start": 0.0, "end": 3.0, "text": "Ang ganda nito"}]


@pytest.fixture(autouse=True)
def _no_custom_styles():
    path = A._custom_file()
    path.unlink(missing_ok=True)
    yield
    path.unlink(missing_ok=True)
    config.save_settings({"caption_style": A.DEFAULT_PRESET})


def test_twelve_ready_made_styles():
    assert len(A.PRESETS) >= 12
    for key in ("luxe_gold", "pastel_pop", "flash_sale", "street_bold", "fresh_mint", "price_tag"):
        assert key in A.PRESETS


def test_rounded_rect_is_a_closed_bezier_path():
    path = A.rounded_rect_path(200, 80, 40)
    assert path.startswith("m 40 0 l 160 0 b") and path.endswith("40 0")
    assert A.rounded_rect_path(100, 50, 0).count(" l ") == 3


def test_text_width_grows_with_text_and_size():
    short = A.text_width("BUY", "Arial Black", 50)
    assert A.text_width("BUY NOW PLEASE", "Arial Black", 50) > short * 2
    assert A.text_width("BUY", "Arial Black", 100) == pytest.approx(short * 2, rel=0.01)
    assert A.text_width("abc", "No Such Font", 50) > 0  # estimate fallback


@pytest.mark.parametrize("setting,text,icon", [
    ("auto", "Comment MINE", "chat"), ("auto", "Add to basket", "cart"), ("auto", "Watch live", "arrow"),
    ("none", "Comment MINE", "none"), ("cart", "Comment", "cart"),
])
def test_icon_choice(setting, text, icon):
    assert A.pick_icon(setting, text) == icon


def test_pill_button_events_shadow_fill_icon_label_and_ripples():
    spec = A.PRESETS["bold_pop"]["cta"]
    events = A.cta_button_events("COMMENT MINE", spec, 10.0, 15.0)
    styles = [e[2] for e in events]
    assert styles.count("CTA") == 1 and "\\p1}m" in events[0][3]
    assert any("\\blur9" in e[3] for e in events)  # drop shadow
    ripples = [e for e in events if e[0] > 10.0]
    assert len(ripples) == 2 and all("\\fscx112" in e[3] for e in ripples)
    assert all("\\move(" in e[3] for e in events if e[0] == 10.0)  # slide-up entrance


def test_long_cta_shrinks_to_fit_and_bar_spans_the_width():
    spec = {**A.PRESETS["street_bold"]["cta"]}
    events = A.cta_button_events("COMMENT YOUR SIZE AND COLOUR BELOW TO ORDER NOW", spec, 0, 5, preview=True)
    label = next(e for e in events if e[2] == "CTA")
    size = int(label[3].split("\\fs")[1].split("\\")[0])
    assert size < spec["size"]
    fill = [e for e in events if e[2] == "Shape"][0]
    assert f"l {A.CANVAS_W} 0" in fill[3]


def test_sticker_is_tilted_and_text_shape_keeps_old_banner():
    events = A.cta_button_events("BUY", A.PRESETS["price_tag"]["cta"], 0, 5, preview=True)
    assert all("\\frz4" in e[3] for e in events)
    doc = A.build_clip_ass(CLIP, 10.0, cta="Comment MINE", style={**A.PRESETS["minimal"],
                           "cta": {**A.PRESETS["minimal"]["cta"], "shape": "text"}})
    assert ",CTA,," in doc and "\\p1" not in doc


def test_sanitize_clamps_and_rejects_bad_values():
    spec = A.sanitize_preset({"label": "  Shoe   week ", "caption": {
        "size": 9999, "color": "red", "font": "Wingdings", "upper": "on", "mode": "explode"},
        "cta": {"shape": "pill", "highlight": "#00ff00", "tilt": "abc"}}, A.PRESETS["bold_pop"])
    cap = spec["caption"]
    assert spec["label"] == "Shoe week" and cap["size"] == 140
    assert cap["color"] == "#FFFFFF" and cap["font"] == "Arial Black" and cap["mode"] == "active"
    assert cap["upper"] is True and spec["cta"]["highlight"] == "#00FF00"


def test_custom_style_save_use_update_delete():
    key = A.save_custom_preset({"label": "Shoe week", "cta": {"box_color": "#123456"}}, "flash_sale")
    assert key == "my_shoe_week" and A.is_preset(key) and A.resolve_preset(key) == key
    assert A.get_preset(key)["cta"]["box_color"] == "#123456"
    assert A.get_preset(key)["caption"] == A.PRESETS["flash_sale"]["caption"]
    assert any(c["key"] == key and c["custom"] for c in A.preset_choices())
    assert "&H563412&" in A.build_clip_ass(CLIP, 10.0, cta="Buy", style=key)  # its colour reaches the clip
    assert A.save_custom_preset({"label": "Shoe week"}, "flash_sale") == "my_shoe_week_2"
    assert A.save_custom_preset({"label": "Renamed"}, "flash_sale", key) == key
    assert A.get_preset(key)["label"] == "Renamed"
    assert A.delete_custom_preset(key) and A.resolve_preset(key) == A.DEFAULT_PRESET


def test_styles_pages_and_save_flow(client):
    page = client.get("/styles").text
    assert "Flash Sale" in page and "Design your own" in page
    editor = client.get("/styles/new?base=luxe_gold").text
    assert "My Luxe Gold" in editor and 'name="cta.shape"' in editor
    form = {"base": "luxe_gold", "label": "Gold Drop", "caption.size": "70", "caption.bg": "box",
            "caption.box_opacity": "50", "cta.shape": "sticker", "cta.box_color": "#222222", "make_default": "on"}
    r = client.post("/styles/save", data=form, follow_redirects=False)
    assert r.status_code == 303 and "Gold+Drop" in r.headers["location"]
    saved = A.custom_presets()["my_gold_drop"]
    assert saved["caption"]["box"] and 120 <= saved["caption"]["box_alpha"] <= 130
    assert saved["cta"]["shape"] == "sticker" and saved["caption"]["size"] == 70
    assert config.load_settings()["caption_style"] == "my_gold_drop"
    assert "Gold Drop" in client.get("/styles/my_gold_drop/edit").text
    r = client.get("/styles/bold_pop/edit", follow_redirects=False)  # built-ins are copied, not edited
    assert r.status_code == 303 and r.headers["location"] == "/styles/new?base=bold_pop"
    client.post("/styles/my_gold_drop/delete")
    assert "my_gold_drop" not in A.custom_presets()
    assert config.load_settings()["caption_style"] == "luxe_gold"  # falls back to its base


def test_live_preview_png(client):
    if not config.find_binary("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    r = client.post("/styles/preview.png", data={"base": "bold_pop", "cta.shape": "bar", "cta.icon": "cart"})
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
