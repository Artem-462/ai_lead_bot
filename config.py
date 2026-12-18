import logging
import os

from dotenv import load_dotenv

load_dotenv()

def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
raw_admin_id = (os.getenv("ADMIN_ID") or "").strip()
ADMIN_ID = int(raw_admin_id) if raw_admin_id.isdigit() else None
GOOGLE_SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Leads")

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001").strip()
EMBEDDING_DIM = _int_env("EMBEDDING_DIM", 3072)
if not EMBEDDING_MODEL or EMBEDDING_DIM <= 0:
    raise ValueError("EMBEDDING_MODEL must be non-empty and EMBEDDING_DIM must be positive")

MAX_HISTORY_CHARS: int = _int_env("MAX_HISTORY_CHARS", 6000)
MAX_OUTPUT_TOKENS: int = _int_env("MAX_OUTPUT_TOKENS", 1024)
if MAX_HISTORY_CHARS <= 0 or MAX_OUTPUT_TOKENS <= 0:
    raise ValueError("MAX_HISTORY_CHARS and MAX_OUTPUT_TOKENS must be positive")

DEFAULT_GEMINI_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
)

raw_models = os.getenv("GEMINI_MODELS")
if raw_models is not None and raw_models.strip():
    parsed_models = [m.strip() for m in raw_models.split(",") if m.strip()]
    if not parsed_models:
        raise ValueError("GEMINI_MODELS must contain at least one model name")
    GEMINI_MODELS = parsed_models
else:
    primary = (os.getenv("GEMINI_MODEL") or "").strip()
    GEMINI_MODELS = [primary] + [m for m in DEFAULT_GEMINI_MODELS if m != primary] if primary else list(DEFAULT_GEMINI_MODELS)

GEMINI_MODEL = GEMINI_MODELS[0]

GEMINI_THINKING_BUDGET: int = _int_env("GEMINI_THINKING_BUDGET", 0)
if GEMINI_THINKING_BUDGET < -1:
    raise ValueError("GEMINI_THINKING_BUDGET must be >= -1")

OUTBOX_RETRY_INTERVAL_SEC: int = _int_env("OUTBOX_RETRY_INTERVAL_SEC", 300)
OUTBOX_MAX_ATTEMPTS: int = _int_env("OUTBOX_MAX_ATTEMPTS", 5)
if OUTBOX_RETRY_INTERVAL_SEC <= 0 or OUTBOX_MAX_ATTEMPTS <= 0:
    raise ValueError("OUTBOX_RETRY_INTERVAL_SEC and OUTBOX_MAX_ATTEMPTS must be positive")

DAILY_USER_MESSAGE_LIMIT: int = _int_env("DAILY_USER_MESSAGE_LIMIT", 30)
if DAILY_USER_MESSAGE_LIMIT < 0:
    raise ValueError("DAILY_USER_MESSAGE_LIMIT must be non-negative")

if not BOT_TOKEN or not GEMINI_API_KEY:
    raise ValueError("Critical tokens missing! Please check .env file")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
