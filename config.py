import logging
import math
import os
from typing import Any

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


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc


BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
raw_admin_id = (os.getenv("ADMIN_ID") or "").strip()
if raw_admin_id:
    try:
        ADMIN_ID: int | None = int(raw_admin_id)
    except ValueError as exc:
        raise ValueError("ADMIN_ID must be an integer") from exc
else:
    ADMIN_ID = None

raw_admin_ids = (os.getenv("ADMIN_IDS") or "").strip()
_parsed_admin_ids: list[int] = [ADMIN_ID] if ADMIN_ID is not None else []
if raw_admin_ids:
    for item in raw_admin_ids.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            parsed_id = int(token)
        except ValueError as exc:
            raise ValueError("ADMIN_IDS must contain integers") from exc
        if parsed_id not in _parsed_admin_ids:
            _parsed_admin_ids.append(parsed_id)
ADMIN_IDS: tuple[int, ...] = tuple(_parsed_admin_ids)
if ADMIN_ID is None and ADMIN_IDS:
    ADMIN_ID = ADMIN_IDS[0]


def get_admin_ids(cfg: Any = None) -> tuple[int, ...]:
    admin_id = ADMIN_ID if cfg is None else getattr(cfg, "ADMIN_ID", None)
    raw_ids = ADMIN_IDS if cfg is None else getattr(cfg, "ADMIN_IDS", None)
    ids: list[int] = []
    if isinstance(admin_id, int) and not isinstance(admin_id, bool):
        ids.append(admin_id)
    if isinstance(raw_ids, (tuple, list, set, frozenset)):
        for item in raw_ids:
            if isinstance(item, int) and not isinstance(item, bool) and item not in ids:
                ids.append(item)
    return tuple(ids)


def is_admin_user(user_id: int, cfg: Any = None) -> bool:
    return user_id in get_admin_ids(cfg)
GOOGLE_SHEET_ID: str | None = (os.getenv("GOOGLE_SHEET_ID") or "").strip() or None
GOOGLE_SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Leads")

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001").strip()
EMBEDDING_DIM = _int_env("EMBEDDING_DIM", 3072)
if not EMBEDDING_MODEL or EMBEDDING_DIM <= 0:
    raise ValueError("EMBEDDING_MODEL must be non-empty and EMBEDDING_DIM must be positive")

MAX_HISTORY_CHARS: int = _int_env("MAX_HISTORY_CHARS", 6000)
MAX_OUTPUT_TOKENS: int = _int_env("MAX_OUTPUT_TOKENS", 2048)
if MAX_HISTORY_CHARS <= 0 or MAX_OUTPUT_TOKENS <= 0:
    raise ValueError("MAX_HISTORY_CHARS and MAX_OUTPUT_TOKENS must be positive")

DEFAULT_GEMINI_MODELS = (
    "gemini-4-helium",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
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

GEMINI_TIMEOUT_SEC: float = _float_env("GEMINI_TIMEOUT_SEC", 12.0)
if not math.isfinite(GEMINI_TIMEOUT_SEC) or GEMINI_TIMEOUT_SEC <= 0:
    raise ValueError("GEMINI_TIMEOUT_SEC must be a positive finite number")

VALID_GEMINI_THINKING_LEVELS = ("minimal", "low", "medium", "high")

raw_thinking_level = os.getenv("GEMINI_THINKING_LEVEL")
raw_thinking_budget = os.getenv("GEMINI_THINKING_BUDGET")

GEMINI_THINKING_BUDGET: int = _int_env("GEMINI_THINKING_BUDGET", -1)
if GEMINI_THINKING_BUDGET < -1:
    raise ValueError("GEMINI_THINKING_BUDGET must be >= -1")

if raw_thinking_level is not None and raw_thinking_level.strip():
    normalized_level = raw_thinking_level.strip().lower()
    if normalized_level == "default":
        GEMINI_THINKING_LEVEL: str | None = None
    elif normalized_level in VALID_GEMINI_THINKING_LEVELS:
        GEMINI_THINKING_LEVEL = normalized_level
    else:
        raise ValueError(
            "GEMINI_THINKING_LEVEL must be one of: minimal, low, medium, high, default"
        )
elif raw_thinking_budget is not None and raw_thinking_budget.strip():
    GEMINI_THINKING_LEVEL = None
else:
    GEMINI_THINKING_LEVEL = "low"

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
