# LIVE-to-Shorts

A **local-only** prototype that turns one seller livestream (≤ 60 minutes) into
**10 approved 9:16 vertical shorts**, packaged as one ZIP ready to hand to the editor.

Everything runs on your own machine: FastAPI + SQLite + FFmpeg, bound to
`127.0.0.1` only. No cloud storage, no SaaS accounts, no billing, no auto-publishing.

---

## What it does

| # | Step | Where |
|---|------|-------|
| 1 | Create a project (client, category, product details, language, rights confirmations) | `/projects/new` |
| 2 | Upload the recording (MP4 / MOV / MKV / WEBM / M4V / AVI, ≤ 60 min) | `/projects/{id}/upload` |
| 3 | Get a transcript — local Whisper, **or** paste text, **or** import an `.srt` | `/projects/{id}` |
| 4 | Get candidate clips — local LLM suggestions, **or** add them by hand | `/projects/{id}/clips` |
| 5 | Select **exactly 10** clips (15–45 s each) — auto-select or click | `/projects/{id}/clips` |
| 6 | Render drafts with FFmpeg → 1080×1920 (or 540×960 preview), subtitles burned in | background job |
| 7 | Human review: approve each of the 10 drafts (reject sends it back) | `/projects/{id}/clips` |
| 8 | Build the delivery ZIP | `/deliveries` |
| 9 | Download `videos/*.mp4` + `captions/*.srt` + `clip_titles.csv` + `README.txt` | `/deliveries/{id}/download` |

Project status moves through
`DRAFT → WAITING_UPLOAD → UPLOADED → PROCESSING → NEEDS_CLIP_SELECTION → RENDERING → NEEDS_REVIEW → READY_TO_DELIVER → DELIVERED`
(and `ARCHIVED` / `FAILED` / `REVISION_REQUESTED` for the manual cases).
Status changes are validated — illegal jumps are rejected by the status rules, and
a project can never be delivered with fewer than 10 approved clips.

### Design rules the app enforces

* **Original recordings are never overwritten.** Re-uploading archives the previous file
  as `name.replaced_<timestamp>.mp4`; renders and exports are written to separate folders.
* **Exactly 10 clips.** The 11th selection is refused until you deselect one.
* **All 10 must be human-approved** before a delivery ZIP can be built.
* **One job at a time.** A single background worker thread runs the queue so rendering
  never fights for your CPU.
* **Jobs survive a restart.** They are rows in SQLite; interrupted jobs are re-queued
  (or marked failed after the attempt limit) on the next start, with a Retry button in the UI.
* **Demo data is labelled.** Seeded projects show a `DEMO` badge, transcripts are marked
  `origin = demo`, and no model is called while seeding.

---

## Requirements

* **Python 3.11+** (developed and tested on Python 3.13 / Windows 11)
* **FFmpeg + FFprobe** — required for upload validation, thumbnails and rendering
* Optional: **faster-whisper** for automatic transcription
* Optional: **[Ollama](https://ollama.com)** for automatic highlight suggestions

Everything optional has a working manual fallback — the app is fully usable without either.

---

## Windows setup

```powershell
# 1. FFmpeg (then open a NEW terminal so PATH is refreshed)
winget install Gyan.FFmpeg

# 2. Get the code and enter the folder
cd live-to-shorts

# 3. Virtual environment + dependencies
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 4. Start
python run.py
```

Open **http://127.0.0.1:8000** (the browser opens automatically unless you pass `--no-browser`).

### macOS / Linux

```bash
brew install ffmpeg          # Linux: sudo apt install ffmpeg
cd live-to-shorts
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

### Verify the install

```powershell
python run.py --check        # prints FFmpeg / Whisper / Ollama status and exits
python -m pytest             # runs the automated test suite (119 tests)
```

---

## Demo data

```powershell
python run.py --seed-demo          # sample project, transcript, candidates, expenses, analytics
python run.py --seed-demo --full   # ...plus a real generated video, 10 FFmpeg renders and a real ZIP
python run.py --reset              # delete the local database first (data folder is kept)
```

Demo rows are flagged (`is_demo`, `origin = demo`) and the UI shows a **DEMO** badge, so you
can always tell sample content apart from real output. In `--full` mode the video, the 10
renders and the ZIP are produced by the **real** FFmpeg pipeline — only the *text* is synthetic.

---

## Manual fallbacks (no AI needed)

| Feature | With AI installed | Without it |
|---------|-------------------|------------|
| Transcript | `faster-whisper` transcribes the audio locally | **Paste transcript** or **Import `.srt`** (the app estimates subtitle timing and says so) |
| Highlights | Local **Ollama** model suggests candidates with evidence | **Add candidate** by hand (start/end/title/hook/caption/CTA), then **Auto-select** |
| Rendering / delivery | FFmpeg | FFmpeg is required — install it (see above) |

To enable the optional pieces:

```powershell
pip install faster-whisper                    # then Restart the app
ollama pull llama3.2                          # any chat model works; pick it in Settings
```

Highlight suggestion runs entirely on your CPU, so a longer transcript can take a **few
minutes** — watch the job progress bar (the queue still runs one job at a time, so a render
queued behind it starts as soon as it finishes). If the model fails or answers with something
that is not valid JSON, the job records the real error, shows a **Retry** button, and you keep
the manual "Add candidate" path.

Settings → shows live status for FFmpeg, Whisper and Ollama (reachable vs. model pulled),
and lets you change export size (1080×1920 or 540×960 preview), subtitle/hook overlays,
video preset/CRF and the default language.

---

## Commands

| Command | Purpose |
|---------|---------|
| `python run.py` | Start the app on `http://127.0.0.1:8000` |
| `python run.py --no-browser` | Don't open the browser |
| `python run.py --port 8080` | Use another local port |
| `python run.py --host 127.0.0.1` | Bind address (keep it on loopback) |
| `python run.py --check` | Dependency checks, then exit |
| `python run.py --seed-demo` | Load clearly-labelled demo data |
| `python run.py --seed-demo --full` | Demo data + real renders + delivery ZIP |
| `python run.py --reset` | Delete the local SQLite database first |
| `python -m pytest` | Run the test suite |

Configuration can also come from a `.env` file — copy `.env.example` to `.env` and edit it.
Every value has a safe default; nothing there is required.

---

## Where your data lives

```
live-to-shorts/
├── data/
│   ├── live_to_shorts.db      SQLite database (projects, clips, jobs, deliveries)
│   ├── uploads/project_N/     your original recordings (never modified)
│   ├── transcripts/           project_*.srt + segment JSON
│   ├── clips/clip_N/          rendered vertical drafts + their subtitle files
│   ├── exports/               delivery ZIP packages
│   ├── thumbnails/            poster frames
│   └── temp/                  upload staging (cleaned up automatically)
├── app/
│   ├── main.py                app factory, lifespan, /media route, error handlers
│   ├── database.py            SQLite engine + session (WAL, foreign keys on)
│   ├── models.py              Project / Transcript / Clip / Job / Delivery / Status rules
│   ├── schemas.py             Pydantic models
│   ├── config.py              paths, limits, settings, dependency detection
│   ├── deps.py                Jinja environment, filters, redirect helpers
│   ├── routers/               dashboard, projects, uploads, processing, clips,
│   │                          deliveries, analytics, settings
│   ├── services/              video (FFmpeg), transcription, highlights, subtitles,
│   │                          status, packaging, jobs, files
│   ├── templates/             Jinja2 pages (HTMX partials for live progress)
│   └── static/                CSS, vanilla JS, vendored htmx
├── tests/                     pytest suite
├── requirements.txt
├── .env.example
├── .gitignore
└── run.py                     launcher
```

Nothing is uploaded anywhere: media is served by a local `/media/...` route that only
exposes files inside `data/` and blocks source files (`.db`, `.env`, `.py`, …).

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `FFmpeg/FFprobe not found` | `winget install Gyan.FFmpeg`, then open a **new** terminal (or set `LTS_FFMPEG_DIR` to the folder with `ffmpeg.exe`) |
| `Address already in use` | `python run.py --port 8080` |
| Transcription button says "not installed" | `pip install faster-whisper`, or use Paste transcript / Import SRT |
| "Model 'llama3.2' is not pulled" | `ollama pull llama3.2`, or pick an existing model in Settings (Ollama can be disabled entirely) |
| `Select exactly 10 clips before rendering` | That's the rule — select the 10 you want (auto-select fills the slots) |
| Renders are slow | Settings → export size `preview (540×960)`, or a faster `video_preset` |
| A job failed | The job card shows the real FFmpeg/model error and a **Retry** button |
| Want a clean slate | `python run.py --reset` (or delete `data/`) |

---

## Not included (on purpose)

No cloud back-ends (Supabase/Firebase/AWS/Vercel), no hosted database or queue, no accounts,
no billing, no auto-posting to TikTok/Reels/Shorts, and no network binding beyond `127.0.0.1`.
The delivery ZIP is the hand-off point — publishing stays a human decision.
