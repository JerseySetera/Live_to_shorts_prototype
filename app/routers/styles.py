"""Clip styles: browse every look, customise one and save it as your own."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app import config
from app.deps import redirect_with, render
from app.services import ass_service

router = APIRouter()

A = ass_service
OUTLINE_OR_BOX = (("outline", "Outline"), ("box", "Box behind text"))

# (field, label, kind, options) per element. "bg" and "box_opacity" are
# friendlier stand-ins for the preset's box/box_alpha numbers.
SECTIONS = [
    ("caption", "Captions", "The words the seller says, synced to the voice.", [
        ("font", "Font", "font", None),
        ("size", "Size", "range", (40, 120)),
        ("color", "Text", "color", None),
        ("highlight", "Spoken word", "color", None),
        ("bg", "Background", "choice", OUTLINE_OR_BOX),
        ("outline", "Outline thickness", "range", (0, 12)),
        ("outline_color", "Outline", "color", None),
        ("box_color", "Box", "color", None),
        ("box_opacity", "Box opacity %", "range", (10, 100)),
        ("mode", "Animation", "choice", A.CAPTION_MODES),
        ("pop", "Pop size %", "range", (100, 130)),
        ("max_words", "Words per line", "range", (1, 6)),
        ("upper", "ALL CAPS", "bool", None),
    ]),
    ("hook", "Hook", "The headline at the top for the first seconds.", [
        ("font", "Font", "font", None),
        ("size", "Size", "range", (36, 100)),
        ("color", "Text", "color", None),
        ("bg", "Background", "choice", OUTLINE_OR_BOX),
        ("box_color", "Box", "color", None),
        ("outline_color", "Outline", "color", None),
        ("upper", "ALL CAPS", "bool", None),
    ]),
    ("badge", "Price sticker", "Price and deal, pinned near the top.", [
        ("font", "Font", "font", None),
        ("size", "Price size", "range", (50, 120)),
        ("offer_size", "Deal text size", "range", (24, 60)),
        ("color", "Text", "color", None),
        ("box_color", "Sticker", "color", None),
        ("tilt", "Tilt", "range", (-10, 10)),
    ]),
    ("cta", "Button", "The call to action at the end of the clip.", [
        ("shape", "Shape", "choice", A.CTA_SHAPES),
        ("icon", "Icon", "choice", A.CTA_ICONS),
        ("font", "Font", "font", None),
        ("size", "Size", "range", (32, 80)),
        ("color", "Text", "color", None),
        ("box_color", "Button", "color", None),
        ("border", "Border", "range", (0, 10)),
        ("border_color", "Border colour", "color", None),
        ("tilt", "Sticker tilt", "range", (-10, 10)),
        ("pulse", "Tap-me ripple", "bool", None),
        ("upper", "ALL CAPS", "bool", None),
    ]),
]


def form_values(spec: dict) -> dict:
    """Preset -> the values the editor shows."""
    out = {}
    for element, _, _, fields in SECTIONS:
        el = spec[element]
        values = {}
        for name, _, kind, _ in fields:
            if name == "bg":
                values[name] = "box" if el.get("box") else "outline"
            elif name == "box_opacity":
                values[name] = round(100 - int(el.get("box_alpha", 0) or 0) / 2.55)
            elif name == "shape":
                values[name] = A._cta_shape(el)
            elif kind == "bool":
                values[name] = bool(el.get(name))
            elif kind == "color":
                values[name] = el.get(name) or ("#000000" if "outline" in name or "box" in name else "#FFFFFF")
            elif kind == "range":
                default = {"pop": 100, "max_words": 4, "tilt": 0, "border": 0, "outline": 4, "offer_size": 40}
                values[name] = int(el.get(name, default.get(name, 0)) or 0)
            else:
                values[name] = el.get(name) or {"icon": "auto", "mode": "active"}.get(name, "")
        out[element] = values
    return out


def spec_from_form(form, base: dict) -> dict:
    """Editor form -> raw preset (sanitised by ass_service afterwards)."""
    raw: dict = {"label": form.get("label", ""), "description": form.get("description", "")}
    for element, _, _, fields in SECTIONS:
        el: dict = {}
        for name, _, kind, _ in fields:
            value = form.get(f"{element}.{name}")
            if kind == "bool":
                el[name] = value is not None
            elif value is not None:
                el[name] = value
        bg = el.pop("bg", None)
        if bg == "outline":
            el["box"] = 0
            el.setdefault("outline", base[element].get("outline") or 5)
        elif bg == "box":
            el["box"] = base[element].get("box") or (14 if element == "caption" else 18)
        if "box_opacity" in el:
            try:
                el["box_alpha"] = round((100 - float(el.pop("box_opacity"))) * 2.55)
            except ValueError:
                el.pop("box_opacity", None)
        raw[element] = el
    return raw


def _base_key(form_or_query) -> str:
    base = str(form_or_query.get("base") or "")
    return base if base in A.PRESETS else A.DEFAULT_PRESET


def _current_default() -> str:
    return A.resolve_preset(config.load_settings().get("caption_style"))


@router.get("/styles")
def gallery(request: Request):
    presets = A.preset_choices()
    return render(request, "styles.html", {
        "page_title": "Clip styles",
        "builtin": [p for p in presets if not p["custom"]],
        "mine": [p for p in presets if p["custom"]],
        "current": _current_default(),
    })


def _editor(request: Request, spec: dict, base: str, key: str = ""):
    return render(request, "style_editor.html", {
        "page_title": ("Edit " + spec["label"]) if key else "New style",
        "spec": spec,
        "values": form_values(spec),
        "sections": SECTIONS,
        "fonts": A.FONT_CHOICES,
        "base": base,
        "base_label": A.PRESETS[base]["label"],
        "key": key,
        "builtin": [(k, p["label"]) for k, p in A.PRESETS.items()],
        "is_default": bool(key) and _current_default() == key,
    })


@router.get("/styles/new")
def new_style(request: Request, base: str = ""):
    source = base if A.is_preset(base) else A.DEFAULT_PRESET
    spec = dict(A.get_preset(source))
    root = spec.get("base", source) if spec.get("custom") else source
    spec["label"] = f"My {spec['label']}" if not spec.get("custom") else f"{spec['label']} copy"
    if not spec.get("custom"):
        spec["description"] = ""
    return _editor(request, spec, root if root in A.PRESETS else A.DEFAULT_PRESET)


@router.get("/styles/{key}/edit")
def edit_style(request: Request, key: str):
    spec = A.custom_presets().get(key)
    if spec is None:  # built-ins stay as they are: edit a copy
        from fastapi.responses import RedirectResponse

        return RedirectResponse(f"/styles/new?base={A.resolve_preset(key)}", status_code=303)
    return _editor(request, spec, spec.get("base", A.DEFAULT_PRESET), key)


@router.post("/styles/preview.png")
async def live_preview(request: Request):
    from app.routers.settings import _preview_background

    form = await request.form()
    base = A.PRESETS[_base_key(form)]
    spec = A.sanitize_preset(spec_from_form(form, base), base)
    folder = config.TEMP_DIR / "style_previews"
    out = folder / f"live_{A.preset_fingerprint(spec)}.png"
    if not out.exists():
        old = sorted(folder.glob("live_*.png"), key=lambda p: p.stat().st_mtime)
        for stale in old[:-40]:  # keep the folder small
            stale.unlink(missing_ok=True)
        try:
            A.render_style_preview(spec, out, _preview_background())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Preview failed: {exc}") from exc
    return FileResponse(out, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/styles/save")
async def save_style(request: Request):
    form = await request.form()
    base_key = _base_key(form)
    key = str(form.get("key") or "")
    raw = spec_from_form(form, A.PRESETS[base_key])
    if not str(raw.get("label") or "").strip():
        raw["label"] = "My style"
    if form.get("as_new"):
        key = ""
    saved = A.save_custom_preset(raw, base_key, key or None)
    label = A.custom_presets()[saved]["label"]
    if form.get("make_default"):
        config.save_settings({"caption_style": saved})
        return redirect_with("/styles", msg=f'Saved "{label}". New clips will use it.')
    return redirect_with("/styles", msg=f'Saved "{label}" to My styles.')


@router.post("/styles/{key}/default")
def make_default(key: str):
    if not A.is_preset(key):
        raise HTTPException(status_code=404, detail="Unknown style")
    config.save_settings({"caption_style": key})
    return redirect_with("/styles", msg=f'New clips will use "{A.get_preset(key)["label"]}".')


@router.post("/styles/{key}/delete")
def delete_style(key: str):
    spec = A.custom_presets().get(key)
    if spec is None or not A.delete_custom_preset(key):
        return redirect_with("/styles", err="That style was already deleted.")
    if config.load_settings().get("caption_style") == key:
        config.save_settings({"caption_style": spec.get("base", A.DEFAULT_PRESET)})
    return redirect_with("/styles", msg=f'Deleted "{spec["label"]}". Clips that used it fall back to the default style.')
