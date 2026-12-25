<div align="center">

# Telegram Channel Mirror — 24/7 Web Control Panel

**Self-hosted, zero-`.env` Telegram channel cloning & 24/7 live tracking engine with a modern RTL Persian web dashboard, in-browser OTP/2FA login, channel creator, and native ZIP media extraction.**

[![CI](https://github.com/Amirwopi/telegram-channel-mirror/actions/workflows/ci.yml/badge.svg)](https://github.com/Amirwopi/telegram-channel-mirror/actions/workflows/ci.yml)
[![Docker](https://github.com/Amirwopi/telegram-channel-mirror/actions/workflows/docker.yml/badge.svg)](https://github.com/Amirwopi/telegram-channel-mirror/actions/workflows/docker.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Telethon](https://img.shields.io/badge/Telethon-MTProto-26A5E4?logo=telegram&logoColor=white)](https://docs.telethon.dev/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](./Dockerfile)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981.svg)](./LICENSE)

**English** | **[نسخه فارسی (README_FA.md)](./README_FA.md)**

<br />

![Dashboard Preview](./docs/screenshots/02-dashboard.png)

</div>

---

## Key Features

- **Zero `.env` Configuration**: Start the server and configure everything cleanly from the web panel. All settings, encrypted API secrets (Fernet), channels, and history persist in SQLite (`data/mirror.sqlite3`) using WAL mode.
- **Hardened Web Authentication**:
  - One-time browser setup screen on first launch (automatically locked afterward)
  - Strong `scrypt` password hashing with unique salts
  - `HttpOnly` + `SameSite=Lax` opaque session cookies
  - Full **CSRF** header validation on all mutations + per-IP login brute-force rate limiting
  - Active session viewer, multi-device revocation, credential rotation, and CLI password recovery (`--reset-admin`)
- **In-Browser Telegram Login (OTP + 2FA)**:
  - Enter `API ID`, `API Hash`, and phone number directly inside the UI
  - Interactive verification code step + full **Two-Factor Authentication (Cloud Password)** support with automatic **2FA Hint** retrieval
- **In-Site Channel Creator & Manager**:
  - Create new private Telegram broadcast channels with a custom name and bio right inside the panel (standalone or automatically while adding a clone rule)
  - Rename channels, update descriptions, export/copy private invite links, inspect source channels, browse joined dialogs, and delete owned channels
- **Optimized for Video, Photo & Albums + 24/7 Always-On Tracking**:
  - Instant server-side Telegram copy (zero download/upload bandwidth for normal accessible media) with `supports_streaming=True`
  - Automatic `FileReferenceExpiredError` refresh and `FloodWait` / `SlowModeWait` handling
  - Unified album preservation during both initial history sync and live mirroring (`events.Album`)
  - **Hybrid 24/7 Tracking**: Real-time MTProto event listeners backed by a self-healing **Watchdog** that auto-reconnects sockets, recovers failed workers, and sweeps for any missed posts
  - Content filters (`video_photo`, `video_only`, `photo_only`, `zip_media`, `media_only`, `text_only`, `all`), keyword allow/block lists, caption prefix/suffix (preserving UTF-16 formatting entities), and Find→Replace rules
- **Safe ZIP Media Extraction (`zip_media` mode)**:
  - Extracts `.zip` archives in a worker thread with **Zip Slip** (path traversal) and **Zip Bomb** size/count defenses
  - Normalizes photos (`WEBP`/`PNG`/`BMP`/oversized) via Pillow to Telegram-native RGB JPEG and prepares videos as streamable MP4 (`force_document=False`, `DocumentAttributeVideo`, metadata & thumbnails via `ffmpeg`/`ffprobe` + pure-Python MP4 parser fallback) so media is **always uploaded as native photos/videos, never as documents**
- **Real-Time Observability**:
  - Searchable, paginated message history with single and bulk **Retry** for failed posts
  - Live **Server-Sent Events (SSE)** terminal log viewer with level filters, search, and download
  - Dark & Light themes with crisp RTL Persian typography (`Vazirmatn` + `JetBrains Mono`)

---

## Screenshots

<table>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/01-login.png" alt="Secure Login" />
      <br /><sub><b>Secure Web Panel Login</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/03-telegram-auth.png" alt="Telegram Login & 2FA" />
      <br /><sub><b>In-Browser Telegram Auth & 2FA</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/04-channels-manager.png" alt="Channel Creator & Manager" />
      <br /><sub><b>Channel Creator & Source Inspector</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/05-clones-tracking.png" alt="Clones & 24/7 Tracking" />
      <br /><sub><b>Multi-Pair Clones & 24/7 Tracking</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/06-history.png" alt="Message & Media History" />
      <br /><sub><b>Video, Photo & ZIP Extraction History</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/07-settings-light.png" alt="Settings & Light Theme" />
      <br /><sub><b>Settings, Security & Light Theme</b></sub>
    </td>
  </tr>
</table>

---

## Architecture

```mermaid
flowchart LR
    UI["Web Dashboard (HTML/CSS/JS RTL)"] <-->|REST + CSRF + SSE| API["FastAPI Server (app/web.py)"]
    API --> AUTH["Security & Sessions (scrypt + Fernet)"]
    API --> DB["SQLite WAL (app/database.py)"]
    API --> TG["Telegram Session & Channel Manager (app/telegram_auth.py)"]
    API --> ENG["24/7 Mirror Engine & Watchdog (app/mirror_engine.py)"]
    ENG --> RL["Live Rate Limiter (app/rate_limiter.py)"]
    ENG --> ZIP["Safe ZIP Extractor & Media Prep (app/zip_media.py)"]
    ENG --> LOG["Bounded LogHub SSE (app/logging_hub.py)"]
    TG <-->|MTProto| TELEGRAM(("Telegram API"))
    ENG <-->|Live Events + Sync| TELEGRAM
```

---

## Quick Start

### Option 1: Prebuilt Docker Image (Fastest — `amd64` & `arm64`)

Ready-to-run multi-arch images (with Python 3.12, `ffmpeg`, non-root user, and healthcheck) are published automatically to GitHub Container Registry:

```bash
docker run -d \
  --name telegram-channel-mirror \
  --restart unless-stopped \
  -p 8080:8080 \
  -v $(pwd)/data:/app/data \
  ghcr.io/amirwopi/telegram-channel-mirror:latest
```

Or with **Docker Compose**:

```bash
git clone https://github.com/Amirwopi/telegram-channel-mirror.git
cd telegram-channel-mirror
docker compose up -d
# Or rebuild locally from source:
# docker compose up -d --build
```

Open **`http://localhost:8080`** in your browser.

### Option 2: Python Virtual Environment

Requires **Python 3.10+** (optional: `ffmpeg` on `PATH` for MKV/MOV remuxing and video thumbnails):

```bash
git clone https://github.com/Amirwopi/telegram-channel-mirror.git
cd telegram-channel-mirror

python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

Open **`http://localhost:8080`**, create your admin account on the first-run setup screen, log in to Telegram from the **Telegram Account** tab (using your `API ID` & `API Hash` from [my.telegram.org](https://my.telegram.org/apps)), and create your first clone rule!

---

## CLI Options & Admin Recovery

```bash
# Custom host, port, or persistent data directory
python main.py --host 0.0.0.0 --port 8080 --data-dir ./data

# Forgot your web admin password? Reset credentials and revoke old sessions:
python main.py --reset-admin --username admin

# Inside Docker:
docker compose exec -it mirror python main.py --reset-admin --username admin
```

---

## Running Tests & Linter

```bash
python -m unittest discover -s tests -v
ruff check app tests main.py
node --check app/static/app.js
```

---

## Production Security Notes

- Keep the `data/` directory private (`mirror.sqlite3`, `telegram_user.session`, and `.secret_key`). Never commit or share it.
- When exposing the web panel over the public internet, run it behind an **HTTPS reverse proxy** (Nginx, Caddy, or Traefik) and set `WEB_COOKIE_SECURE=true` and `WEB_TRUST_PROXY=true` in your container/service environment.
- Use this tool responsibly and only with channels you are authorized to access and mirror.

---

## License

Released under the [MIT License](./LICENSE).
