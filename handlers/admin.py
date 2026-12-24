import asyncio
import html
import io
import os
from typing import Any

from aiogram import F, Router, types
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext

import config
from i18n import Language, get_lang, t
from keyboards import (
    get_admin_back_keyboard,
    get_admin_clear_confirm_keyboard,
    get_admin_docs_keyboard,
    get_admin_panel_keyboard,
    get_main_keyboard,
)
from services.db import (
    clear_all_documents,
    count_pending_leads,
    delete_document_by_id,
    delete_document_by_name,
    get_dialog_stats,
    get_pending_leads,
    get_user_language,
    list_documents,
)
from services.outbox import STALE_PENDING_LEAD_SEC, retry_failed_leads
from services.rag import index_document

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
# Parsing and embedding requests are serialized across admin uploads.
_index_lock = asyncio.Lock()
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_MAX_TOAST_FILENAME_LEN = 60


def _is_admin(user_id: int) -> bool:
    return user_id in _get_admin_ids()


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


async def _clear_active_state(state: FSMContext | None) -> None:
    if state is not None and await state.get_state() is not None:
        await state.clear()


def _truncate_toast_filename(filename: str, max_len: int = _MAX_TOAST_FILENAME_LEN) -> str:
    if len(filename) <= max_len:
        return filename
    return f"{filename[:max_len - 3]}..."


def _join_doc_lines(doc_lines: list[str], limit: int = 3800) -> str:
    kept: list[str] = []
    total = 0
    for idx, line in enumerate(doc_lines):
        added = len(line) + (1 if kept else 0)
        if kept and total + added > limit:
            remaining = len(doc_lines) - idx
            kept.append(f"... (+{remaining})")
            break
        kept.append(line)
        total += added
    return "\n".join(kept)


def _format_doc_lines(docs: list[dict[str, Any]], lang: Language) -> str:
    doc_lines = [
        t(
            "doc_item",
            lang,
            filename=html.escape(d["filename"]),
            file_type=d["file_type"].upper(),
            chunks=d["chunk_count"],
            date=d["uploaded_at"][:10],
        )
        for d in docs
    ]
    return _join_doc_lines(doc_lines)


async def _safe_edit_text(
    message: Any,
    text: str,
    reply_markup: Any = None,
) -> None:
    if not isinstance(message, types.Message):
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramAPIError:
        pass


@router.message(StateFilter("*"), Command("stats"))
async def cmd_stats(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)
    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)

    if not _is_admin(user_id):
        await message.answer(t("stats_no_access", lang))
        return

    stats = await get_dialog_stats()
    await message.answer(t("stats", lang, **stats))


@router.message(StateFilter("*"), Command("docs"))
async def cmd_docs(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)
    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)

    if not _is_admin(user_id):
        await message.answer(t("stats_no_access", lang))
        return

    docs = await list_documents()
    if not docs:
        await message.answer(t("doc_list_empty", lang))
        return

    await message.answer(t("doc_list_header", lang, docs=_format_doc_lines(docs, lang)))


@router.message(StateFilter("*"), Command("del_doc"))
async def cmd_del_doc(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)
    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)

    if not _is_admin(user_id):
        await message.answer(t("stats_no_access", lang))
        return

    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await message.answer(t("doc_del_usage", lang))
        return

    filename = args[1].strip()
    deleted = await delete_document_by_name(filename)
    safe_filename = html.escape(filename)
    if deleted:
        await message.answer(t("doc_deleted", lang, filename=safe_filename))
    else:
        await message.answer(t("doc_not_found", lang, filename=safe_filename))


@router.message(StateFilter("*"), Command("admin"))
@router.callback_query(StateFilter("*"), F.data == "admin:panel")
async def show_admin_panel(
    event: types.Message | types.CallbackQuery,
    state: FSMContext | None = None,
) -> None:
    await _clear_active_state(state)
    user_id = event.from_user.id
    lang = await get_user_language(user_id) or get_lang(event.from_user.language_code)

    if not _is_admin(user_id):
        if isinstance(event, types.CallbackQuery):
            await event.answer(t("stats_no_access", lang), show_alert=True)
        else:
            await event.answer(t("stats_no_access", lang))
        return

    failed_leads_count = await count_pending_leads(pending_older_than_sec=STALE_PENDING_LEAD_SEC)
    text = t("admin_panel_title", lang)
    reply_markup = get_admin_panel_keyboard(lang, failed_leads_count=failed_leads_count)
    if isinstance(event, types.CallbackQuery):
        await event.answer()
        await _safe_edit_text(event.message, text, reply_markup=reply_markup)
    else:
        await event.answer(text, reply_markup=reply_markup)


@router.callback_query(F.data == "admin:stats")
async def cb_admin_stats(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    stats = await get_dialog_stats()
    await callback.answer()
    await _safe_edit_text(
        callback.message,
        t("stats", lang, **stats),
        reply_markup=get_admin_back_keyboard(lang),
    )


@router.callback_query(F.data == "admin:docs")
async def cb_admin_docs(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    docs = await list_documents()
    await callback.answer()
    if not docs:
        await _safe_edit_text(
            callback.message,
            t("doc_list_empty", lang),
            reply_markup=get_admin_back_keyboard(lang),
        )
        return

    await _safe_edit_text(
        callback.message,
        t("doc_list_header", lang, docs=_format_doc_lines(docs, lang)),
        reply_markup=get_admin_docs_keyboard(docs, lang),
    )


@router.callback_query(F.data == "admin:upload_hint")
async def cb_admin_upload_hint(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    await callback.answer()
    await _safe_edit_text(
        callback.message,
        t("admin_upload_hint", lang),
        reply_markup=get_admin_back_keyboard(lang),
    )


@router.callback_query(F.data.startswith("admin:del:"))
async def cb_admin_delete_doc(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    target = callback.data.split("admin:del:", 1)[1].strip()
    docs = await list_documents()
    target_filename = target
    if target.isdigit():
        doc_id = int(target)
        found_doc = next((d for d in docs if d.get("id") == doc_id), None)
        if found_doc:
            target_filename = found_doc["filename"]
        deleted = await delete_document_by_id(doc_id)
    else:
        deleted = await delete_document_by_name(target)

    toast_filename = _truncate_toast_filename(target_filename)
    if deleted:
        await callback.answer(t("doc_deleted_toast", lang, filename=toast_filename))
    else:
        await callback.answer(t("doc_not_found_toast", lang, filename=toast_filename))

    updated_docs = await list_documents()
    if not updated_docs:
        text = t("doc_list_empty", lang)
        markup = get_admin_back_keyboard(lang)
    else:
        text = t("doc_list_header", lang, docs=_format_doc_lines(updated_docs, lang))
        markup = get_admin_docs_keyboard(updated_docs, lang)

    await _safe_edit_text(callback.message, text, reply_markup=markup)


@router.callback_query(F.data == "admin:clear_all_docs")
async def cb_admin_clear_all_docs(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    await callback.answer()
    await _safe_edit_text(
        callback.message,
        t("admin_clear_all_confirm", lang),
        reply_markup=get_admin_clear_confirm_keyboard(lang),
    )


@router.callback_query(F.data == "admin:confirm_clear_all")
async def cb_admin_confirm_clear_all(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    count = await clear_all_documents()
    await callback.answer(t("doc_all_cleared", lang, count=count), show_alert=True)
    await _safe_edit_text(
        callback.message,
        t("doc_list_empty", lang),
        reply_markup=get_admin_back_keyboard(lang),
    )


@router.callback_query(F.data == "admin:cancel_clear_all")
async def cb_admin_cancel_clear_all(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    await callback.answer(t("admin_clear_all_cancelled", lang))
    docs = await list_documents()
    if not docs:
        await _safe_edit_text(
            callback.message,
            t("doc_list_empty", lang),
            reply_markup=get_admin_back_keyboard(lang),
        )
        return
    await _safe_edit_text(
        callback.message,
        t("doc_list_header", lang, docs=_format_doc_lines(docs, lang)),
        reply_markup=get_admin_docs_keyboard(docs, lang),
    )


@router.callback_query(F.data == "admin:retry_leads")
async def cb_admin_retry_leads(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    leads = await get_pending_leads(limit=None, pending_older_than_sec=STALE_PENDING_LEAD_SEC)
    if not leads:
        await callback.answer(t("admin_retry_leads_empty", lang))
        await _safe_edit_text(
            callback.message,
            t("admin_retry_leads_empty", lang),
            reply_markup=get_admin_back_keyboard(lang),
        )
        return

    await callback.answer(t("admin_retry_leads_running", lang, count=len(leads)))
    sent_count, failed_count = await retry_failed_leads(max_attempts=None)

    if isinstance(callback.message, types.Message):
        report_text = t("admin_retry_leads_report", lang, sent=sent_count, failed=failed_count)
        markup = get_admin_back_keyboard(lang)
        try:
            await callback.message.edit_text(report_text, reply_markup=markup)
        except TelegramAPIError:
            await callback.message.answer(report_text, reply_markup=markup)


@router.callback_query(F.data == "admin:back_main")
async def cb_admin_back_main(callback: types.CallbackQuery) -> None:
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)

    if not _is_admin(user_id):
        await callback.answer(t("stats_no_access", lang), show_alert=True)
        return

    await callback.answer()
    name = html.escape(callback.from_user.first_name or "")
    await _safe_edit_text(
        callback.message,
        t("welcome_back", lang, name=name),
        reply_markup=get_main_keyboard(lang, is_admin=True),
    )


@router.message(F.document)
async def handle_document_upload(message: types.Message) -> None:
    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)

    if not _is_admin(user_id):
        await message.answer(t("non_text", lang))
        return

    doc = message.document
    if not doc or not doc.file_name:
        await message.answer(t("doc_unsupported", lang))
        return

    filename = doc.file_name
    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".pdf", ".docx"):
        await message.answer(t("doc_unsupported", lang))
        return

    if isinstance(doc.file_size, (int, float)) and doc.file_size > MAX_UPLOAD_BYTES:
        await message.answer(t("doc_too_large", lang))
        return

    safe_filename = html.escape(filename)
    wait_msg = await message.answer(t("doc_indexing", lang, filename=safe_filename))
    status_text: str | None = None
    try:
        async with _index_lock:
            file_io = await message.bot.download(doc)
            if isinstance(file_io, io.BytesIO):
                file_bytes = file_io.getvalue()
            elif hasattr(file_io, "read"):
                file_bytes = file_io.read()
            else:
                file_bytes = bytes(file_io)

            if len(file_bytes) > MAX_UPLOAD_BYTES:
                status_text = t("doc_too_large", lang)
            else:
                res = await index_document(filename, file_bytes)
                chunks_count = res.get("chunk_count", 0)
                is_replaced = res.get("is_replaced", False)
                msg_key = "doc_indexed_replaced" if is_replaced else "doc_indexed_new"
                status_text = t(msg_key, lang, filename=safe_filename, chunks=chunks_count)
    except ValueError as e:
        config.logger.warning("Empty or invalid document %s: %s", filename, e)
        status_text = t("doc_empty", lang, filename=safe_filename)
    except Exception:  # noqa: BLE001 - catch parser/embedding/storage errors to clear wait status
        config.logger.exception("Failed to index document %s", filename)
        status_text = t("doc_index_error", lang, filename=safe_filename)
    finally:
        final_text = status_text or t("doc_index_error", lang, filename=safe_filename)
        try:
            await wait_msg.edit_text(final_text)
        except (TelegramAPIError, OSError, RuntimeError):
            config.logger.warning("Failed to edit indexing status message for %s", filename)
            try:
                await wait_msg.delete()
            except (TelegramAPIError, OSError, RuntimeError):
                config.logger.debug("Failed to delete indexing status message for %s", filename)
            try:
                await message.answer(final_text)
            except (TelegramAPIError, OSError, RuntimeError):
                config.logger.exception("Failed to send fallback status message for %s", filename)
