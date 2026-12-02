# Live Clip Studio (LIVE-to-Shorts)

A **local-only** automatic clipper for **live selling**. Drop in a seller's livestream
(up to 4 hours) and it finds the moments that actually sell — product demos, price drops,
bundles, scarcity, objections, try-ons, comparisons, unboxing, testimonials, CTAs — then
renders them as **9:16 vertical clips with burned-in word-synced captions, hooks, price
badges and CTAs**.

The concept is the same as Clips Kitty (watch the recording, score the best moments, keep
every clip above the quality bar), but the signals, copy and categories are tuned for
livestream commerce.

Everything runs on your own machine: **FastAPI + SQLite + FFmpeg**, bound to
`127.0.0.1` only. No cloud storage, no SaaS accounts, no billing, no auto-publishing.
A local Ollama model is optional and only polishes copy.

---

## What it does

| # | Step | Where |
|---|------|-------|
| 1 | Create a project (client, platform, product category, layout, target count, rights) | `/projects/new` |
| 2 | Upload the recording (MP4 / MOV / MKV / WEBM / M4V / AVI, up to 4 hours) | `/projects/{id}/upload` |
| 3 | Get a transcript — local Whisper, paste text, or import `.srt` (word timestamps when available) | `/projects/{id}` |
| 4 | Add the **product catalog** (name, aliases, price, photo, time window) and optionally a **chat replay** | `/projects/{id}#products`, `#chat` |
| 5 | **Analyse** — deterministic scoring from transcript cues + audio energy + visual change + chat + products | `/projects/{id}#analysis` |
| 6 | Review scored candidates, edit copy/timing, select any number of clips | `/projects/{id}/clips` |
| 7 | Render drafts with FFmpeg → 1080×1920 (or 540×960 preview), ASS captions/hook/badge/CTA burned in | background job |
| 8 | Human review: approve each rendered draft (reject removes it from the package) | `/projects/{id}/clips` |
| 9 | Build the delivery ZIP — **every approved clip**, no arbitrary 10-clip cap | `/deliveries` |
| 10 | Download `videos/*.mp4` + `captions/*.ass` + `captions/*.srt` + `clip_titles.csv` + `posting_plan.csv` + `README.txt` | `/deliveries/{id}/download` |

Project status moves through
`DRAFT → WAITING_UPLOAD → UPLOADED → PROCESSING → NEEDS_CLIP_SELECTION → RENDERING → NEEDS_REVIEW → READY_TO_DELIVER → DELIVERED`
(and `ARCHIVED` / `FAILED` / `REVISION_REQUESTED` for the manual cases).
A project can never be delivered with fewer than **1** approved clip (`MIN_DELIVERY_CLIPS`).

### Detection (no LLM required)

A moment is scored 0–100 by fusing several local signals:

* **Transcript cues** — price/discount language, bundles, urgency, objections, sizing,
  comparisons, unboxing, testimonials and CTAs.
* **Audio energy** — loud/excited delivery around the sentence (FFmpeg-decoded, numpy).
* **Visual change** — scene cuts and frame change (product held up, demo close-up).
* **Chat replay** — unique chatters, buyer intent ("mine", "magkano", "size M") and hype.
* **Product catalog** — the product being shown, its real price and offer.

Sentences are aligned to clip windows (12–60 s by default) and only moments at or above the
**quality bar** (default 55) become candidates. If nothing clears the bar the analysis job
fails with a clear message and leaves your old candidates intact.

The optional local Ollama pass rewrites titles/captions for the top few candidates **after**
timestamps are decided — it can never invent a moment.

### Framing and overlays

* **Layouts:** `crop` (left/center/right), `blur_pad` (whole frame on a blurred 9:16 canvas),
  `split` (seller on top + product photo card below), `vertical` (straight pass-through for
  portrait livestreams).
* **Captions:** ASS with word-level karaoke highlighting when word timestamps exist, plus a
  plain SRT copy for compatibility.
* **Overlays:** hook text, price badge, offer text, CTA banner and an optional watermark.

No YOLO/TalkNet face tracking is used — the app is honest about that. `blur_pad` and `split`
are the safe choices when the seller or product moves across the frame.

### Design rules the app enforces

* **Original recordings are never overwritten.** Re-uploading archives the previous file
  as `name.replaced_<timestamp>.mp4`; renders and exports go to separate folders.
* **Keep every clip above the bar.** The target count (default 10) is a goal, not a cap;
  delivery needs at least one approved clip.
* **All delivered clips must be human-approved.** Rejected clips never enter the ZIP.
* **Re-analysis is safe.** It replaces only unselected machine candidates; manual,
  selected, rendered and approved clips are preserved.
* **One job at a time.** A single background worker thread runs the queue so rendering
  never fights for your CPU. A running job can be **stopped** from its job card.
* **Flat memory on long recordings.** Whisper transcribes the soundtrack in ~10-minute
  windows cut at quiet moments, so RAM stays around 1 GB whether the livestream is
  20 minutes or 4 hours (measured on a 40-min 4K stream: 1.2 GB peak, was 2.4 GB and
  ~11 GB projected for 4 h). Heavy FFmpeg work leaves two CPU cores free for the UI.
* **Big files without copying.** On the upload page, *Link a file on this computer*
  reads the recording where it is (no upload, no extra disk). Browser uploads stream
  straight to the project folder and are refused up front when the disk is too full.
* **Light review player.** Analysis also writes a 540p H.264 review copy, so the browser
  never has to play a 4K/HEVC original (Firefox cannot play HEVC at all).
* **Jobs survive a restart.** They are rows in SQLite; interrupted jobs are re-queued
  (or marked failed after the attempt limit) on the next start, with a Retry button in the UI.
* **Demo data is labelled.** Seeded projects show a `DEMO` badge, transcripts are marked
  `origin = demo`, and no model is called while seeding.

---

## Requirements

* **Python 3.11+** (developed and tested on Python 3.13 / Windows 11)
* **FFmpeg + FFprobe** — required for upload validation, thumbnails, signal analysis and rendering
* `numpy` — used by the audio/visual and chat signal scoring
* `psutil` — RAM/disk checks and stopping FFmpeg when a job is stopped (`pip install -r requirements.txt`)
* Optional: **faster-whisper** for automatic transcription
* Optional: **[Ollama](https://ollama.com)** for copy polish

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
python -m pytest             # runs the automated test suite
```

---

## Beta installer (for testers)

Testers get one file, `LiveClipStudio-Setup-<version>.exe`. It installs for the
current user (no admin), bundles Python and FFmpeg, adds a Start-menu shortcut
and opens the app in the browser. Each tester's projects live in
`%LOCALAPPDATA%\LiveClipStudio\data` and survive updates and uninstalls.
The speech model (~465 MB) downloads on the first "Find clips".

Build it (needs `pip install pyinstaller` and `winget install JRSoftware.InnoSetup`):

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

The script runs the tests, builds `dist\LiveClipStudio\` with PyInstaller,
copies FFmpeg (+ its GPL license) next to the exe, and writes
`dist\LiveClipStudio-Setup-<version>.exe`. Bump `APP_VERSION` in
`app/config.py` for each release. Send testers `packaging/TESTER_GUIDE.txt`
with the installer; problem reports come from Settings > "Problem or idea?".

---

## Demo data

```powershell
python run.py --seed-demo          # sample project, transcript, products, chat, scored candidates
python run.py --seed-demo --full   # ...plus a real generated video, FFmpeg renders and a real ZIP
python run.py --reset              # delete the local database first (data folder is kept)
```

Demo rows are flagged (`is_demo`, `origin = demo`) and the UI shows a **DEMO** badge, so you
can always tell sample content apart from real output. In `--full` mode the video, the
renders and the ZIP are produced by the **real** FFmpeg pipeline — only the *text* is synthetic.

---

## Manual fallbacks (no AI needed)

| Feature | With AI installed | Without it |
|---------|-------------------|------------|
| Transcript | `faster-whisper` transcribes the audio locally | **Paste transcript** or **Import `.srt`** (the app estimates subtitle timing and says so) |
| Detection | Deterministic scoring needs no model | Same deterministic scoring; Ollama only polishes copy |
| Rendering / delivery | FFmpeg | FFmpeg is required — install it (see above) |

To enable the optional pieces:

```powershell
pip install faster-whisper                    # then restart the app
ollama pull llama3.2                          # any chat model works; pick it in Settings
```

Settings → live status for FFmpeg, Whisper and Ollama, plus the quality bar, clip length,
target count, detection switches, default layout, overlay toggles, watermark, export size,
video preset/CRF and default language.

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
│   ├── live_to_shorts.db      SQLite database (projects, products, clips, jobs, deliveries)
│   ├── uploads/project_N/     your original recordings (never modified)
│   ├── products/project_N/    product photos for the split layout
│   ├── chat/project_N/        imported chat replay files
│   ├── analysis/              project_N.json — the full scored analysis
│   ├── transcripts/           project_*.srt + segment JSON
│   ├── clips/clip_N/          rendered vertical drafts + ASS/SRT captions
│   ├── exports/               delivery ZIP packages
│   ├── thumbnails/            poster frames
│   └── temp/                  upload staging (cleaned up automatically)
├── app/
│   ├── main.py                app factory, lifespan, /media route, error handlers
│   ├── database.py            SQLite engine + session (WAL, foreign keys on) + migration
│   ├── models.py              Project / Product / Transcript / Clip / Job / Delivery / Status rules
│   ├── schemas.py             Pydantic models
│   ├── config.py              paths, limits, settings, live-selling categories
│   ├── deps.py                Jinja environment, filters, redirect helpers
│   ├── routers/               dashboard, projects, uploads, processing, clips,
│   │                          deliveries, analytics, settings
│   ├── services/              analysis, livesell, signals, chat, ASS, subtitles,
│   │                          video (FFmpeg), transcription, status, packaging, jobs, files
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
| "No moments cleared the quality bar" | Lower the quality bar in Settings (e.g. 45) or add clips manually |
| "Model 'llama3.2' is not pulled" | `ollama pull llama3.2`, or pick an existing model in Settings (Ollama can be disabled entirely) |
| Renders are slow | Settings → export size `preview (540×960)`, or a faster `video_preset` |
| A job failed | The job card shows the real FFmpeg/model error and a **Retry** button |
| A job is taking too long | Press **Stop** on its job card. A job that reports no progress for 30 minutes is stopped automatically |
| Recording is many GB | Use **Link a file on this computer** on the upload page instead of uploading |
| GPU decode errors in the log | Analysis falls back to the CPU automatically; set `hardware_decode` to `false` in `data/settings.json` to skip the GPU |
| Laptop is low on RAM | Transcription automatically uses smaller windows when less than 4 GB is free; close other heavy apps for faster runs |
| Want a clean slate | `python run.py --reset` (or delete `data/`) |

---

## Not included (on purpose)

No cloud back-ends (Supabase/Firebase/AWS/Vercel), no hosted database or queue, no accounts,
no billing, no auto-posting to TikTok/Reels/Shorts, no face tracking, and no network binding
beyond `127.0.0.1`. The delivery ZIP is the hand-off point — publishing stays a human decision.
