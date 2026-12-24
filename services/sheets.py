import asyncio
import logging
import os
import threading

import gspread

import config

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CREDS_PATH = os.path.join(BASE_DIR, "credentials.json")

_gc: gspread.Client | None = None
_worksheet: gspread.Worksheet | None = None
_gc_lock = threading.RLock()


def get_gc() -> gspread.Client:
    global _gc
    if _gc is None:
        with _gc_lock:
            if _gc is None:
                client = gspread.service_account(filename=CREDS_PATH)
                client.set_timeout(10.0)
                _gc = client
    return _gc


def get_worksheet() -> gspread.Worksheet:
    global _worksheet
    if _worksheet is None:
        client = get_gc()
        with _gc_lock:
            if _worksheet is None:
                sheet_id = (getattr(config, "GOOGLE_SHEET_ID", None) or "").strip()
                spreadsheet = (
                    client.open_by_key(sheet_id)
                    if sheet_id
                    else client.open(config.GOOGLE_SHEET_NAME)
                )
                _worksheet = spreadsheet.sheet1
    return _worksheet


def _reset_worksheet() -> None:
    global _worksheet
    with _gc_lock:
        _worksheet = None


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_cell(value: str) -> str:
    if value and value[0] in _FORMULA_PREFIXES:
        return f"'{value}"
    return value


def _append_lead(
    name: str,
    phone: str,
    request: str,
    lead_uuid: str | None = None,
    check_duplicate: bool = False,
) -> bool:
    try:
        worksheet = get_worksheet()
        raw_uuid = lead_uuid or ""
        safe_uuid = _sanitize_cell(raw_uuid)
        if check_duplicate and raw_uuid:
            existing_uuids = worksheet.col_values(4)
            if raw_uuid in existing_uuids or safe_uuid in existing_uuids:
                return False
        row = [
            _sanitize_cell(name),
            _sanitize_cell(phone),
            _sanitize_cell(request),
            safe_uuid,
        ]
        worksheet.append_row(row, value_input_option="RAW")
        return True
    except Exception:
        _reset_worksheet()
        raise


async def add_lead_to_sheet(
    name: str,
    phone: str,
    request: str,
    *,
    lead_uuid: str | None = None,
    check_duplicate: bool = False,
) -> bool:
    try:
        appended = await asyncio.wait_for(
            asyncio.to_thread(_append_lead, name, phone, request, lead_uuid, check_duplicate),
            timeout=10.0,
        )
    except Exception as error:
        logger.warning(
            "Google Sheets sync failed (lead_uuid=%s, error=%s)", lead_uuid, type(error).__name__
        )
        raise
    if appended:
        logger.info("Lead synced to Google Sheets (lead_uuid=%s)", lead_uuid)
    else:
        logger.info("Lead already present in Google Sheets, skipped duplicate (lead_uuid=%s)", lead_uuid)
    return True
