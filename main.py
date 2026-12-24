import asyncio
import html
import signal
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

import config
from handlers import admin, lead_form
from i18n import LANG_SELECT_MSG, get_lang, t
from keyboards import get_language_keyboard, get_main_keyboard
from middlewares.antispam import AntiSpamMiddleware
from services import db
from services.db import (
    clear_user_history,
    count_user_messages_today,
    get_user_language,
    init_db,
    log_dialog,
    set_user_language,
)
from services.fsm_storage import SQLAlchemyStorage
from services.llm import clear_history, get_ai_answer
from services.outbox import OutboxWorker

bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=SQLAlchemyStorage(), events_isolation=SimpleEventIsolation())
user_router = Router()
user_router.message.filter(F.chat.type == ChatType.PRIVATE)
user_router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

dp.message.middleware(AntiSpamMiddleware(limit_seconds=2))
dp.callback_query.middleware(AntiSpamMiddleware(limit_seconds=0.7))
dp.include_router(lead_form.router)
dp.include_router(admin.router)
dp.include_router(user_router)

_NON_LOGGED_LLM_KEYS = ("llm_too_long", "llm_empty", "llm_timeout", "llm_error")
HEARTBEAT_INTERVAL_SEC = 15.0


def _get_heartbeat_path() -> Path:
    db_file = getattr(db, "DB_FILE", None)
    if db_file and db_file != ":memory:":
        return Path(db_file).resolve().parent / ".heartbeat"
    data_dir = getattr(db, "DATA_DIR", "data")
    return Path(data_dir) / ".heartbeat"


def _write_heartbeat(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
    except OSError as exc:
        config.logger.debug("Failed to write heartbeat file %s: %s", path, exc)


def _remove_heartbeat(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        config.logger.debug("Failed to remove heartbeat file %s: %s", path, exc)


async def _heartbeat_loop(
    polling_task: asyncio.Task[None],
    path: Path,
    interval_sec: float = HEARTBEAT_INTERVAL_SEC,
) -> None:
    while not polling_task.done():
        _write_heartbeat(path)
        try:
            await asyncio.sleep(interval_sec)
        except asyncio.CancelledError:
            break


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


async def _clear_active_state(state: FSMContext | None) -> None:
    if state is not None and await state.get_state() is not None:
        await state.clear()


@dp.errors()
async def global_error_handler(event: types.ErrorEvent) -> bool:
    update_id = getattr(event.update, "update_id", None)
    config.logger.error(
        "Unhandled error while processing update %s: %s",
        update_id,
        event.exception,
        exc_info=event.exception,
    )
    return True


@user_router.message(StateFilter("*"), CommandStart())
async def cmd_start(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)

    user_id = message.from_user.id
    admin_ids = _get_admin_ids()
    if admin_ids and user_id not in admin_ids:
        config.logger.info("User %s connected", user_id)

    lang = await get_user_language(user_id)
    if not lang:
        await message.answer(LANG_SELECT_MSG, reply_markup=get_language_keyboard())
        return

    name = html.escape(message.from_user.first_name or "")
    is_admin = user_id in admin_ids
    await message.answer(
        t("welcome_back", lang, name=name),
        reply_markup=get_main_keyboard(lang, is_admin=is_admin),
    )


@user_router.message(StateFilter("*"), Command("language"))
async def cmd_language(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)
    await message.answer(LANG_SELECT_MSG, reply_markup=get_language_keyboard())


@user_router.callback_query(StateFilter("*"), F.data.startswith("lang:"))
async def handle_language_choice(
    callback: types.CallbackQuery, state: FSMContext | None = None
) -> None:
    await _clear_active_state(state)
    selected_lang = callback.data.split(":")[1]
    if selected_lang not in ("uk", "en"):
        selected_lang = "uk"

    user_id = callback.from_user.id
    await set_user_language(user_id, selected_lang)
    await callback.answer()
    if not isinstance(callback.message, types.Message):
        return

    name = html.escape(callback.from_user.first_name or "")
    is_admin = _is_admin(user_id)
    await callback.message.answer(
        t("welcome", selected_lang, name=name),
        reply_markup=get_main_keyboard(selected_lang, is_admin=is_admin),
    )


@user_router.callback_query(StateFilter("*"), F.data == "menu:ask_ai")
async def handle_menu_ask_ai(
    callback: types.CallbackQuery, state: FSMContext | None = None
) -> None:
    await _clear_active_state(state)
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)
    await callback.answer()
    if not isinstance(callback.message, types.Message):
        return
    await callback.message.answer(t("ask_ai_hint", lang))


@user_router.callback_query(StateFilter("*"), F.data == "menu:about")
async def handle_menu_about(
    callback: types.CallbackQuery, state: FSMContext | None = None
) -> None:
    await _clear_active_state(state)
    user_id = callback.from_user.id
    lang = await get_user_language(user_id) or get_lang(callback.from_user.language_code)
    await callback.answer()
    if not isinstance(callback.message, types.Message):
        return
    is_admin = _is_admin(user_id)
    await callback.message.answer(t("about", lang), reply_markup=get_main_keyboard(lang, is_admin=is_admin))


@user_router.callback_query(StateFilter("*"), F.data == "menu:language")
async def handle_menu_language(
    callback: types.CallbackQuery, state: FSMContext | None = None
) -> None:
    await _clear_active_state(state)
    await callback.answer()
    if not isinstance(callback.message, types.Message):
        return
    await callback.message.answer(LANG_SELECT_MSG, reply_markup=get_language_keyboard())


@user_router.message(StateFilter("*"), Command("help"))
async def cmd_help(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)

    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)
    is_admin = _is_admin(user_id)
    await message.answer(
        t("help", lang),
        reply_markup=get_main_keyboard(lang, is_admin=is_admin),
    )


@user_router.message(StateFilter("*"), Command("clear"))
async def cmd_clear(message: types.Message, state: FSMContext | None = None) -> None:
    await _clear_active_state(state)

    user_id = message.from_user.id
    await clear_user_history(user_id)
    clear_history(user_id)

    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)
    is_admin = _is_admin(user_id)
    await message.answer(
        t("history_cleared", lang),
        reply_markup=get_main_keyboard(lang, is_admin=is_admin),
    )


@user_router.message(StateFilter(None), ~F.text)
async def handle_non_text(message: types.Message) -> None:
    user_id = message.from_user.id
    lang = await get_user_language(user_id) or get_lang(message.from_user.language_code)
    await message.answer(t("non_text", lang))


@user_router.message(StateFilter(None), F.text)
async def handle_user_message(message: types.Message) -> None:
    user_id = message.from_user.id
    lang = await get_user_language(user_id)
    if not lang:
        await message.answer(LANG_SELECT_MSG, reply_markup=get_language_keyboard())
        return

    is_admin = _is_admin(user_id)
    limit = getattr(config, "DAILY_USER_MESSAGE_LIMIT", 30)
    if not is_admin and limit > 0:
        count = await count_user_messages_today(user_id)
        if count >= limit:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=t("ibtn_lead", lang), callback_data="menu:lead")]
                ]
            )
            await message.answer(t("daily_limit_reached", lang), reply_markup=keyboard)
            return

    wait_message = await message.answer(t("thinking", lang))
    try:
        answer = await get_ai_answer(user_id, message.text, lang)
        answer = f"{answer[:4000]}..." if len(answer) > 4000 else answer
        await wait_message.edit_text(answer, parse_mode=None)

        non_logged = {t(key, lang) for key in _NON_LOGGED_LLM_KEYS}
        if answer not in non_logged:
            username = message.from_user.username or message.from_user.first_name
            await log_dialog(user_id, username, message.text, answer)
    except Exception:  # noqa: BLE001 - catch RAG/LLM/API errors to clear thinking status
        config.logger.exception("Failed to process user message for user %s", user_id)
        try:
            await wait_message.edit_text(t("server_error", lang))
        except (TelegramAPIError, OSError, RuntimeError):
            try:
                await wait_message.delete()
            except (TelegramAPIError, OSError, RuntimeError):
                config.logger.debug("Failed to delete thinking message for user %s", user_id)
            try:
                await message.answer(t("server_error", lang))
            except (TelegramAPIError, OSError, RuntimeError):
                config.logger.exception("Failed to send error fallback for user %s", user_id)


async def main() -> None:
    await init_db()
    worker = OutboxWorker()
    worker.start()
    heartbeat_path = _get_heartbeat_path()
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        config.logger.info("Bot started successfully, listening for updates...")
        await bot.delete_webhook(drop_pending_updates=False)
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Start / Main menu"),
                    BotCommand(command="lead", description="Leave a request"),
                    BotCommand(command="help", description="Bot features"),
                    BotCommand(command="clear", description="Clear dialog history"),
                    BotCommand(command="language", description="Switch language"),
                    BotCommand(command="cancel", description="Cancel active form"),
                ]
            )
        except TelegramAPIError as exc:
            config.logger.warning("Failed to set bot commands: %s", exc)
        polling_task = asyncio.create_task(dp.start_polling(bot), name="telegram_polling")
        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(polling_task, heartbeat_path),
            name="heartbeat_loop",
        )
        await polling_task
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
        _remove_heartbeat(heartbeat_path)
        await worker.stop()
        await db.engine.dispose()


if __name__ == "__main__":
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        config.logger.info("Bot stopped by interrupt signal")
