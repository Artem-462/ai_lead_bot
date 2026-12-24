import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

import config
from i18n import get_lang, t
from services.db import get_user_language

TTL_SECONDS = 120
CLEANUP_INTERVAL_SECONDS = 300


class AntiSpamMiddleware(BaseMiddleware):
    def __init__(self, limit_seconds: float = 2):
        self.limit_seconds = limit_seconds
        self.users_time: dict[int, float] = {}
        self.warned_time: dict[int, float] = {}
        self._last_cleanup: float = time.monotonic()

    def _cleanup(self) -> None:
        now = time.monotonic()
        if now - self._last_cleanup < CLEANUP_INTERVAL_SECONDS:
            return
        cutoff = now - TTL_SECONDS
        self.users_time = {uid: ts for uid, ts in self.users_time.items() if ts > cutoff}
        self.warned_time = {uid: ts for uid, ts in self.warned_time.items() if ts > cutoff}
        self._last_cleanup = now

    async def __call__(
        self,
        handler: Callable[[Message | CallbackQuery, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        self._cleanup()
        if event.from_user is None:
            return await handler(event, data)

        user_id = event.from_user.id
        admin_id = getattr(config, "ADMIN_ID", None)
        admin_ids = getattr(config, "ADMIN_IDS", None)
        if (isinstance(admin_id, int) and not isinstance(admin_id, bool) and user_id == admin_id) or (
            isinstance(admin_ids, (tuple, list, set, frozenset)) and user_id in admin_ids
        ):
            return await handler(event, data)

        now = time.monotonic()

        if user_id in self.users_time and (now - self.users_time[user_id]) < self.limit_seconds:
            last_warn = self.warned_time.get(user_id, 0.0)
            if now - last_warn > 30:
                lang = await get_user_language(user_id) or get_lang(event.from_user.language_code)
                await event.answer(t("antispam_warn", lang))
                self.warned_time[user_id] = now
            elif isinstance(event, CallbackQuery):
                await event.answer()
            return

        self.users_time[user_id] = now
        return await handler(event, data)
