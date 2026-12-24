import asyncio
import html
import math
import re
from uuid import uuid4

from aiogram import F, Router, types
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from sqlalchemy.exc import SQLAlchemyError

import config
from i18n import Language, get_lang, t
from keyboards import get_cancel_keyboard, get_main_keyboard
from services.db import (
    create_lead,
    get_user_language,
    get_user_lead_rate_status,
    mark_lead_failed,
    mark_lead_sent,
)
from services.models import utc_now
from services.sheets import add_lead_to_sheet

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

PHONE_REGEX = re.compile(r'^\+?[0-9\s\-\(\)]{7,20}$')
_MAX_RAW_REQUEST_PREVIEW = 2000
_MAX_ESCAPED_REQUEST_PREVIEW = 2500
LEAD_DAILY_LIMIT = 3
LEAD_COOLDOWN_SEC = 300


def _has_balanced_parens(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not re.search(r"\(\s*\)", text)


def _escape_truncated(
    text: str,
    max_escaped_len: int,
    *,
    max_raw_len: int | None = None,
) -> str:
    truncated = max_raw_len is not None and len(text) > max_raw_len
    source = text[:max_raw_len] if truncated else text
    escaped = html.escape(source)
    if not truncated and len(escaped) <= max_escaped_len:
        return escaped
    limit = max(0, max_escaped_len - 3)
    lo, hi = 0, len(source)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(html.escape(source[:mid])) <= limit:
            lo = mid
        else:
            hi = mid - 1
    prefix = source[:lo].rstrip(".")
    return f"{html.escape(prefix)}..."


def _get_admin_ids() -> tuple[int, ...]:
    ids: list[int] = []
    admin_id = getattr(config, "ADMIN_ID", None)
    if isinstance(admin_id, int) and not isinstance(admin_id, bool):
        ids.append(admin_id)
    raw_ids = getattr(config, "ADMIN_IDS", None)
    if isinstance(raw_ids, (tuple, list, set, frozenset)):
        for item in raw_ids:
            if isinstance(item, int) and not isinstance(item, bool) and item not in ids:
                ids.append(item)
    return tuple(ids)


def _is_admin(user_id: int) -> bool:
    return user_id in _get_admin_ids()


async def _check_lead_rate_limit(
    user_id: int,
    lang: Language,
    *,
    exclude_lead_uuid: str | None = None,
) -> str | None:
    if _is_admin(user_id):
        return None
    recent_count, last_created_at = await get_user_lead_rate_status(
        user_id,
        window_hours=24,
        exclude_lead_uuid=exclude_lead_uuid,
    )
    if recent_count >= LEAD_DAILY_LIMIT:
        return t("lead_daily_limit", lang)
    if last_created_at is not None:
        elapsed = (utc_now() - last_created_at).total_seconds()
        if elapsed < LEAD_COOLDOWN_SEC:
            minutes = max(1, math.ceil((LEAD_COOLDOWN_SEC - elapsed) / 60))
            return t("lead_cooldown", lang, minutes=minutes)
    return None


class LeadForm(StatesGroup):
    waiting_for_name = State()
    waiting_for_phone = State()
    waiting_for_request = State()


@router.message(StateFilter("*"), Command("cancel"))
@router.callback_query(StateFilter("*"), F.data == "form:cancel")
async def cancel_handler(event: types.Message | types.CallbackQuery, state: FSMContext):
    user = event.from_user
    if isinstance(event, types.CallbackQuery):
        await event.answer()
        if not isinstance(event.message, types.Message):
            return
        message = event.message
    else:
        message = event

    data = await state.get_data()
    lang = data.get("lang") or await get_user_language(user.id) or get_lang(user.language_code)

    current_state = await state.get_state()
    if current_state is None:
        await message.answer(t("cancel_nothing", lang))
        return

    await state.clear()
    is_admin = _is_admin(user.id)
    await message.answer(t("cancel_form", lang), reply_markup=get_main_keyboard(lang, is_admin=is_admin))


@router.message(StateFilter("*"), Command("lead"))
@router.callback_query(StateFilter("*"), F.data == "menu:lead")
async def start_lead_form(event: types.Message | types.CallbackQuery, state: FSMContext):
    user = event.from_user
    if isinstance(event, types.CallbackQuery):
        await event.answer()
        if not isinstance(event.message, types.Message):
            return
        message = event.message
    else:
        message = event

    lang = await get_user_language(user.id) or get_lang(user.language_code)
    rate_limit_msg = await _check_lead_rate_limit(user.id, lang)
    if rate_limit_msg:
        is_admin = _is_admin(user.id)
        await message.answer(rate_limit_msg, reply_markup=get_main_keyboard(lang, is_admin=is_admin))
        return

    await state.update_data(lang=lang, lead_uuid=str(uuid4()))
    await message.answer(t("lead_start", lang), reply_markup=get_cancel_keyboard(lang))
    await state.set_state(LeadForm.waiting_for_name)


@router.message(LeadForm.waiting_for_name, F.text, ~F.text.startswith("/"))
async def process_name(message: types.Message, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang") or await get_user_language(message.from_user.id) or get_lang(message.from_user.language_code)

    name = message.text.strip()
    if len(name) < 2 or len(name) > 50 or name.isdigit():
        await message.answer(t("lead_bad_name", lang), reply_markup=get_cancel_keyboard(lang))
        return

    await state.update_data(name=name)
    await message.answer(
        t("lead_ask_phone", lang, name=html.escape(name)),
        reply_markup=get_cancel_keyboard(lang),
    )
    await state.set_state(LeadForm.waiting_for_phone)


@router.message(LeadForm.waiting_for_phone, F.text, ~F.text.startswith("/"))
async def process_phone(message: types.Message, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang") or await get_user_language(message.from_user.id) or get_lang(message.from_user.language_code)

    phone = message.text.strip()
    digits = re.sub(r'\D', '', phone)
    if not PHONE_REGEX.match(phone) or not (7 <= len(digits) <= 15) or not _has_balanced_parens(phone):
        await message.answer(t("lead_bad_phone", lang), reply_markup=get_cancel_keyboard(lang))
        return

    await state.update_data(phone=phone)
    await message.answer(t("lead_ask_request", lang), reply_markup=get_cancel_keyboard(lang))
    await state.set_state(LeadForm.waiting_for_request)


@router.message(LeadForm.waiting_for_request, F.text, ~F.text.startswith("/"))
async def process_request(message: types.Message, state: FSMContext):
    user_data = await state.get_data()
    lang = user_data.get("lang") or await get_user_language(message.from_user.id) or get_lang(message.from_user.language_code)
    request = message.text.strip()

    if len(request) < 3:
        await message.answer(t("lead_bad_request", lang), reply_markup=get_cancel_keyboard(lang))
        return

    is_admin = _is_admin(message.from_user.id)
    name = user_data.get("name")
    phone = user_data.get("phone")
    if not name or not phone:
        await state.clear()
        await message.answer(t("lead_error", lang), reply_markup=get_main_keyboard(lang, is_admin=is_admin))
        return
    lead_uuid = user_data.get("lead_uuid") or str(uuid4())
    await state.update_data(lead_uuid=lead_uuid)

    rate_limit_msg = await _check_lead_rate_limit(
        message.from_user.id,
        lang,
        exclude_lead_uuid=lead_uuid,
    )
    if rate_limit_msg:
        await state.clear()
        await message.answer(rate_limit_msg, reply_markup=get_main_keyboard(lang, is_admin=is_admin))
        return

    try:
        lead = await create_lead(
            user_id=message.from_user.id,
            username=message.from_user.username,
            name=name,
            phone=phone,
            request_text=request,
            lead_uuid=lead_uuid,
        )
    except (SQLAlchemyError, OSError) as error:
        config.logger.error(
            "Failed to persist lead (lead_uuid=%s, error=%s)", lead_uuid, type(error).__name__
        )
        await message.answer(t("lead_error", lang), reply_markup=get_cancel_keyboard(lang))
        return

    try:
        saving_msg = await message.answer(t("lead_saving", lang))
        success = lead.status == "sent"
        if not success:
            try:
                success = await add_lead_to_sheet(
                    lead.name, lead.phone, lead.request_text, lead_uuid=lead.lead_uuid
                )
                if not success:
                    raise RuntimeError("Google Sheets did not accept the lead")
            except Exception as error:  # noqa: BLE001 - keep accepted lead on any sync error
                success = False
                await asyncio.shield(mark_lead_failed(lead.id, f"{type(error).__name__}: {error}"))
                config.logger.warning(
                    "Lead kept locally after sync failure (lead_uuid=%s, error=%s)",
                    lead.lead_uuid,
                    type(error).__name__,
                )
            else:
                await asyncio.shield(mark_lead_sent(lead.id))

        for admin_id in _get_admin_ids():
            try:
                admin_lang = await get_user_language(admin_id) or "uk"
                username = f"@{lead.username}" if lead.username else "-"
                admin_text = t(
                    "admin_notify_lead",
                    admin_lang,
                    name=html.escape(lead.name),
                    phone=html.escape(lead.phone),
                    request=_escape_truncated(
                        lead.request_text,
                        _MAX_ESCAPED_REQUEST_PREVIEW,
                        max_raw_len=_MAX_RAW_REQUEST_PREVIEW,
                    ),
                    username=html.escape(username),
                    user_id=lead.user_id,
                    lead_uuid=html.escape(lead.lead_uuid),
                )
                if not success:
                    admin_text += t("admin_notify_lead_sync_failed", admin_lang)
                await message.bot.send_message(chat_id=admin_id, text=admin_text)
            except (TelegramAPIError, OSError, RuntimeError) as error:
                config.logger.warning(
                    "Failed to notify admin (admin_id=%s, lead_uuid=%s, error=%s)",
                    admin_id,
                    lead.lead_uuid,
                    type(error).__name__,
                )

        final_text = t("lead_success", lang)
        final_markup = get_main_keyboard(lang, is_admin=is_admin)
        if isinstance(saving_msg, types.Message):
            try:
                await saving_msg.edit_text(final_text, reply_markup=final_markup)
            except (TelegramAPIError, OSError, RuntimeError):
                await message.answer(final_text, reply_markup=final_markup)
        else:
            await message.answer(final_text, reply_markup=final_markup)
    finally:
        await state.clear()


@router.message(LeadForm.waiting_for_name, ~F.text)
@router.message(LeadForm.waiting_for_phone, ~F.text)
@router.message(LeadForm.waiting_for_request, ~F.text)
async def handle_non_text_in_form(message: types.Message, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang") or await get_user_language(message.from_user.id) or get_lang(message.from_user.language_code)
    await message.answer(t("lead_non_text", lang), reply_markup=get_cancel_keyboard(lang))
