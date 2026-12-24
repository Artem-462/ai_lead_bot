# ai_lead_bot

<div align="center">

[![Tests & Quality](https://github.com/Artem-462/ai_lead_bot/actions/workflows/tests.yml/badge.svg)](https://github.com/Artem-462/ai_lead_bot/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![aiogram](https://img.shields.io/badge/aiogram-3.31-009EFF?style=flat-square&logo=telegram&logoColor=white)](https://aiogram.dev)
[![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy%202.0-Async%20%2B%20Alembic-D71F00?style=flat-square&logo=sqlalchemy&logoColor=white)](https://www.sqlalchemy.org)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](https://docker.com)
[![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)

Telegram bot for AI service consultations and lead intake. Answers from `knowledge_base.txt` and uploaded PDF/DOCX documents, stores leads in SQLite with a transactional outbox, and exports them to Google Sheets.

</div>

## Demo & Screenshots

| Hybrid RAG Consultation | Lead Qualification Form (FSM) |
| :---: | :---: |
| <img src="docs/screenshots/rag_answer.jpg" alt="Hybrid RAG Answer" width="360"> | <img src="docs/screenshots/lead_form.jpg" alt="Lead Qualification Form" width="360"> |
| Answers from company context and retrieved document chunks with page references | Three-step intake form with SQLite persistence, lead UUID, and admin alert |

| Admin Panel | Live Statistics | Indexed Knowledge Base |
| :---: | :---: | :---: |
| <img src="docs/screenshots/admin_panel.png" alt="Admin Panel" width="240"> | <img src="docs/screenshots/admin_stats.png" alt="Bot Statistics" width="240"> | <img src="docs/screenshots/admin_docs.png" alt="Indexed Documents" width="260"> |

## Architecture

- **Bot & FSM (`main.py`, `handlers/`, `services/fsm_storage.py`):** Private-chat routers with `SimpleEventIsolation`, anti-spam cooldowns on messages (2s) and callbacks (0.7s, admins exempt), and persistent SQLite FSM storage.
- **Hybrid RAG (`services/rag.py`, `services/pdf_parser.py`, `services/vector_store.py`):** Combines `knowledge_base.txt` (mtime-cached) with cosine search over admin-uploaded PDF/DOCX chunks stored as float32 BLOBs in SQLite and cached only in `SQLiteNumPyVectorStore`.
- **Isolated PDF Parsing:** PDF files are parsed on demand in a lightweight subprocess (`services/pdf_parser.py`, stdlib + `pdfplumber` only) with magic-byte validation (`%PDF-`, `PK\x03\x04`), a 100-page limit, and a 30s hard kill timeout.
- **Database (`services/db.py`, `services/models.py`, `alembic/`):** Async SQLAlchemy 2.0 + `aiosqlite` with Alembic migrations, pooled file connections, one-time `PRAGMA journal_mode=WAL` in `init_db()`, and per-connection `synchronous=NORMAL` and `foreign_keys=ON`.
- **Lead Outbox (`handlers/lead_form.py`, `services/outbox.py`, `services/sheets.py`):** Leads are committed to SQLite before export to Google Sheets (4 columns: name, phone, request, `lead_uuid`) with Formula Injection escaping and shielded status writes. `OutboxWorker` and the admin retry button recover failed leads and stuck `pending` leads (>60s) with retry-only `lead_uuid` deduplication.

```mermaid
flowchart LR
    U["Telegram User"] --> B["aiogram 3 + AntiSpam"]
    B --> FSM["SQLAlchemyStorage"]
    B --> RAG["Hybrid RAG + SQLiteNumPyVectorStore"]
    RAG --> LLM["Gemini Model Cascade"]
    B --> DB[("SQLite (WAL)")]
    FSM --> DB
    RAG --> DB
    B --> OB["OutboxWorker"]
    OB --> DB
    OB --> GS["Google Sheets"]
```

## Features

- **Gemini cascade with cooldowns:** Default order `gemini-4-helium` -> `gemini-3.5-flash-lite` -> `gemini-3.8-flash` (`GEMINI_TIMEOUT_SEC=12.0`, `GEMINI_THINKING_LEVEL=low`). Minute `429`/`503`/timeouts cool down a model for 60s; daily quota errors cool down for 1800s.
- **Table-aware chunking:** Preserves column labels and cross-page PDF table headers, filters PDF table boxes to avoid duplicate prose, and chunks at 800 chars with 150-char overlap.
- **Citations & refusals:** Appends verified document page references (for example `Prais_IT_Poslug.pdf (p. 2)`) and refuses when specific facts are absent from both sources.
- **Bilingual UI:** Ukrainian (`uk`) and English (`en`), persisted per user in SQLite.
- **Quotas & abuse limits:** Daily message quota tracked in `daily_usage` (`DAILY_USER_MESSAGE_LIMIT=30`, `0` disables) so `/clear` resets dialog context without resetting the quota; `/lead` is limited to 3 requests per 24h with a 5-minute cooldown (admins exempt).
- **Windows desktop launcher:** `start_bot.bat` / `bot_launcher.py` with Start/Stop/Restart controls, live logs, and graceful `CTRL_BREAK_EVENT` shutdown with 5s fallback.

## Bot Commands

| Command | Access | Description |
|---|---|---|
| `/start` | User | Open main menu (prompts language on first visit) |
| `/lead` | User | Start or restart the 3-step lead form |
| `/cancel` | User | Cancel active lead form |
| `/clear` | User | Clear conversation context (keeps daily quota) |
| `/language` | User | Switch language (`uk` / `en`) |
| `/help` | User | Show bot features |
| `/admin` | Admin | Inline panel: stats, docs, upload hint, retry failed leads |
| `/stats` | Admin | Dialog counts (total, unique users, today UTC) |
| `/docs` | Admin | List indexed PDF/DOCX documents |
| `/del_doc <name>` | Admin | Delete a document and its chunks |

## Quick Start

```bash
git clone https://github.com/Artem-462/ai_lead_bot.git
cd ai_lead_bot
python -m venv venv

# Windows PowerShell
.\venv\Scripts\Activate.ps1
# Linux / macOS
source venv/bin/activate

pip install -r requirements-dev.txt
cp .env.example .env
```

Set `BOT_TOKEN`, `GEMINI_API_KEY`, `ADMIN_ID`, and either `GOOGLE_SHEET_ID` or `GOOGLE_SHEET_NAME` in `.env`. Place your Google service-account JSON in `credentials.json` and share the spreadsheet with its `client_email`.

```bash
python main.py
```

## Docker Deployment

```bash
docker compose up -d --build
docker compose logs -f bot
docker compose ps
```

Runs as non-root `botuser` inside `python:3.11-slim` with a 512 MB memory limit, log rotation (`10m` x 3), persistent `bot_data` volume at `/app/data`, and read-only `credentials.json` / `knowledge_base.txt`. `main.py` updates `/app/data/.heartbeat` every 15s while polling is active; the container healthcheck verifies `/app/data` read/write access and heartbeat freshness (< 60s).

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `BOT_TOKEN` | Yes | - | Telegram bot token |
| `GEMINI_API_KEY` | Yes | - | Google AI Studio API key |
| `ADMIN_ID` | No | - | Primary Telegram user ID with admin access |
| `ADMIN_IDS` | No | - | Optional comma-separated additional admin Telegram user IDs |
| `GOOGLE_SHEET_ID` | No | - | Spreadsheet key (preferred; falls back to `GOOGLE_SHEET_NAME`) |
| `GOOGLE_SHEET_NAME` | No | `Leads` | Spreadsheet title fallback |
| `GEMINI_MODELS` | No | `gemini-4-helium,gemini-3.5-flash-lite,gemini-3.8-flash` | Fallback model order |
| `GEMINI_MODEL` | No | - | Legacy single primary model override |
| `GEMINI_TIMEOUT_SEC` | No | `12.0` | Per-model timeout before failover |
| `GEMINI_THINKING_LEVEL` | No | `low` | `minimal`, `low`, `medium`, `high`, or `default` |
| `GEMINI_THINKING_BUDGET` | No | `-1` | Legacy token budget (used if level unset) |
| `EMBEDDING_MODEL` | No | `gemini-embedding-001` | Vector embedding model (changes require reindex) |
| `EMBEDDING_DIM` | No | `3072` | Embedding vector size (changes require reindex) |
| `MAX_HISTORY_CHARS` | No | `6000` | In-memory history character budget sent to Gemini |
| `MAX_OUTPUT_TOKENS` | No | `2048` | Max output tokens per reply |
| `DAILY_USER_MESSAGE_LIMIT` | No | `30` | Daily questions per user UTC (`0` disables) |
| `OUTBOX_RETRY_INTERVAL_SEC` | No | `300` | Delay between automatic outbox retries |
| `OUTBOX_MAX_ATTEMPTS` | No | `5` | Max automatic attempts per failed lead |

## Testing

```bash
ruff check .
python -m pytest tests -v
python -m pytest tests_integration -v
```

Unit tests mock external SDKs; integration tests run against real aiogram dispatchers and temporary SQLite databases.

## License

[MIT](LICENSE)
