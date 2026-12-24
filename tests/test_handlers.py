import asyncio
import importlib.util
import io
import logging
import os
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from aiogram import types as aiogram_types
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import handlers.admin as admin_handler
import handlers.lead_form as lead_handler
import keyboards
import services.outbox as outbox_module
from i18n import t
from services.models import Lead


class MockMessage(aiogram_types.Message, MagicMock):
    pass


class MockCallbackQuery(aiogram_types.CallbackQuery, MagicMock):
    pass


def make_message(text="hello", user_id=123, lang_code="uk", username="testuser"):
    msg = MockMessage()
    msg.text = text
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.from_user.username = username
    msg.from_user.first_name = "Test"
    msg.from_user.language_code = lang_code
    reply = MockMessage()
    reply.edit_text = AsyncMock()
    reply.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=reply)
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    return msg


def make_callback(data="menu:lead", user_id=123, lang_code="uk", username="testuser"):
    cb = MockCallbackQuery()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.from_user.username = username
    cb.from_user.first_name = "Test"
    cb.from_user.language_code = lang_code
    cb.answer = AsyncMock()
    cb.message = MockMessage()
    cb.message.answer = AsyncMock()
    cb.message.edit_text = AsyncMock()
    return cb


def make_state(current=None, data=None):
    state = AsyncMock()
    state.get_state = AsyncMock(return_value=current)
    state.get_data = AsyncMock(return_value=data or {"lang": "uk"})
    state.update_data = AsyncMock()
    state.set_state = AsyncMock()
    state.clear = AsyncMock()
    return state


@pytest.fixture
def lead_db(real_db, monkeypatch):
    for name in ("create_lead", "mark_lead_sent", "mark_lead_failed"):
        monkeypatch.setattr(lead_handler, name, getattr(real_db, name))
    return real_db


@pytest.fixture
def sheets_module():
    path = os.path.join(PROJECT_ROOT, "services", "sheets.py")
    spec = importlib.util.spec_from_file_location("services.sheets.testing", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hanging_sheets(sheets_module, monkeypatch):
    cancelled = asyncio.Event()

    async def hang(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def short_timeout(awaitable, timeout):
        assert timeout == 10.0
        return await asyncio.wait_for(awaitable, timeout=0.01)

    async_api = SimpleNamespace(
        to_thread=AsyncMock(side_effect=hang),
        wait_for=AsyncMock(side_effect=short_timeout),
    )
    monkeypatch.setattr(sheets_module, "asyncio", async_api)
    return sheets_module, async_api, cancelled


class TestKeyboards:
    def test_language_keyboard(self):
        kb = keyboards.get_language_keyboard()
        assert kb is not None

    def test_main_keyboard_uk(self):
        kb = keyboards.get_main_keyboard("uk")
        assert kb is not None

    def test_main_keyboard_en(self):
        kb = keyboards.get_main_keyboard("en")
        assert kb is not None

    def test_cancel_keyboard(self):
        kb = keyboards.get_cancel_keyboard("uk")
        assert kb is not None

    def test_main_keyboard_is_admin_false(self):
        kb_uk = keyboards.get_main_keyboard("uk", is_admin=False)
        datas_uk = [btn.callback_data for row in kb_uk.inline_keyboard for btn in row]
        assert "admin:panel" not in datas_uk
        texts_uk = [btn.text for row in kb_uk.inline_keyboard for btn in row]
        assert not any("Адмін-панель" in txt for txt in texts_uk)

        kb_en = keyboards.get_main_keyboard("en", is_admin=False)
        datas_en = [btn.callback_data for row in kb_en.inline_keyboard for btn in row]
        assert "admin:panel" not in datas_en
        texts_en = [btn.text for row in kb_en.inline_keyboard for btn in row]
        assert not any("Admin Panel" in txt for txt in texts_en)

    def test_main_keyboard_is_admin_true(self):
        kb_uk = keyboards.get_main_keyboard("uk", is_admin=True)
        datas_uk = [btn.callback_data for row in kb_uk.inline_keyboard for btn in row]
        assert "admin:panel" in datas_uk
        texts_uk = [btn.text for row in kb_uk.inline_keyboard for btn in row]
        assert any("Адмін-панель" in txt for txt in texts_uk)

        kb_en = keyboards.get_main_keyboard("en", is_admin=True)
        datas_en = [btn.callback_data for row in kb_en.inline_keyboard for btn in row]
        assert "admin:panel" in datas_en
        texts_en = [btn.text for row in kb_en.inline_keyboard for btn in row]
        assert any("Admin Panel" in txt for txt in texts_en)

    def test_admin_panel_keyboard(self):
        kb = keyboards.get_admin_panel_keyboard("uk")
        datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert datas == ["admin:stats", "admin:docs", "admin:upload_hint", "admin:back_main"]

    @pytest.mark.parametrize("lang", ["uk", "en"])
    def test_admin_panel_keyboard_with_failed_leads(self, lang):
        kb = keyboards.get_admin_panel_keyboard(lang, failed_leads_count=3)
        buttons = [btn for row in kb.inline_keyboard for btn in row]
        datas = [btn.callback_data for btn in buttons]
        assert datas == [
            "admin:stats",
            "admin:docs",
            "admin:upload_hint",
            "admin:retry_leads",
            "admin:back_main",
        ]
        retry_btn = buttons[3]
        assert retry_btn.text == t("admin_btn_retry_leads", lang, count=3)

    def test_admin_docs_keyboard(self):
        docs = [{"id": 1, "filename": "test1.pdf"}, {"filename": "test2.docx"}]
        kb = keyboards.get_admin_docs_keyboard(docs, "uk")
        datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "admin:del:1" in datas
        assert "admin:del:test2.docx" in datas
        assert "admin:clear_all_docs" in datas
        assert datas[-2] == "admin:clear_all_docs"
        assert datas[-1] == "admin:panel"

    def test_admin_docs_keyboard_empty(self):
        kb = keyboards.get_admin_docs_keyboard([], "uk")
        datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "admin:clear_all_docs" not in datas
        assert datas == ["admin:panel"]

    def test_admin_back_keyboard(self):
        kb = keyboards.get_admin_back_keyboard("uk")
        datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert datas == ["admin:panel"]

    @pytest.mark.parametrize("lang", ["uk", "en"])
    def test_admin_clear_confirm_keyboard(self, lang):
        kb = keyboards.get_admin_clear_confirm_keyboard(lang)
        datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert datas == ["admin:confirm_clear_all", "admin:cancel_clear_all"]


class TestCmdStats:
    @pytest.mark.asyncio
    async def test_non_admin_receives_no_access_uk(self):
        msg = make_message(user_id=999_999, lang_code="uk")
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 111
            await admin_handler.cmd_stats(msg)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("stats_no_access", "uk")

    @pytest.mark.asyncio
    async def test_non_admin_receives_no_access_en(self):
        msg = make_message(user_id=999_999, lang_code="en")
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="en"):
            mock_cfg.ADMIN_ID = 111
            await admin_handler.cmd_stats(msg)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("stats_no_access", "en")

    @pytest.mark.asyncio
    async def test_admin_receives_stats_uk(self):
        admin_id = 42
        msg = make_message(user_id=admin_id, lang_code="uk")
        fake_stats = {"total": 5, "users": 3, "today": 2}
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value=fake_stats):
            mock_cfg.ADMIN_ID = admin_id
            await admin_handler.cmd_stats(msg)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert "5" in call_text
        assert "3" in call_text
        assert "2" in call_text
        assert call_text == t("stats", "uk", **fake_stats)

    @pytest.mark.asyncio
    async def test_admin_receives_stats_en(self):
        admin_id = 42
        msg = make_message(user_id=admin_id, lang_code="en")
        fake_stats = {"total": 5, "users": 3, "today": 2}
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="en"), \
             patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value=fake_stats):
            mock_cfg.ADMIN_ID = admin_id
            await admin_handler.cmd_stats(msg)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("stats", "en", **fake_stats)

    @pytest.mark.asyncio
    async def test_no_admin_id_configured_returns_no_access(self):
        msg = make_message(user_id=42, lang_code="uk")
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = None
            await admin_handler.cmd_stats(msg)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("stats_no_access", "uk")


class TestStartLeadForm:
    @pytest.mark.asyncio
    async def test_start_via_command(self):
        msg = make_message(text="/lead")
        state = make_state()
        with patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="uk"):
            await lead_handler.start_lead_form(msg, state)
        state.set_state.assert_awaited_once_with(lead_handler.LeadForm.waiting_for_name)
        msg.answer.assert_awaited_once()
        assert UUID(state.update_data.call_args.kwargs["lead_uuid"])

    @pytest.mark.asyncio
    async def test_start_via_callback(self):
        cb = make_callback(data="menu:lead")
        state = make_state()
        with patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="uk"):
            await lead_handler.start_lead_form(cb, state)
        cb.answer.assert_awaited_once()
        state.set_state.assert_awaited_once_with(lead_handler.LeadForm.waiting_for_name)
        cb.message.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_via_callback_inaccessible_message_returns_safely(self):
        cb = make_callback(data="menu:lead")
        cb.message = MagicMock()  # Not an instance of types.Message
        state = make_state()
        await lead_handler.start_lead_form(cb, state)
        cb.answer.assert_awaited_once()
        state.set_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_lead_blocked_by_daily_limit(self):
        msg = make_message(text="/lead", user_id=123)
        state = make_state()
        with (
            patch("handlers.lead_form.config.ADMIN_ID", 999),
            patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="uk"),
            patch("handlers.lead_form.get_user_lead_rate_status", new_callable=AsyncMock, return_value=(3, None)),
        ):
            await lead_handler.start_lead_form(msg, state)
        state.set_state.assert_not_awaited()
        msg.answer.assert_awaited_once()
        assert msg.answer.call_args.args[0] == t("lead_daily_limit", "uk")

    @pytest.mark.asyncio
    async def test_start_lead_blocked_by_cooldown(self):
        from datetime import timedelta

        from services.models import utc_now

        msg = make_message(text="/lead", user_id=123)
        state = make_state()
        recent_ts = utc_now() - timedelta(seconds=60)
        with (
            patch("handlers.lead_form.config.ADMIN_ID", 999),
            patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="en"),
            patch("handlers.lead_form.get_user_lead_rate_status", new_callable=AsyncMock, return_value=(1, recent_ts)),
        ):
            await lead_handler.start_lead_form(msg, state)
        state.set_state.assert_not_awaited()
        msg.answer.assert_awaited_once()
        assert "wait" in msg.answer.call_args.args[0].lower()

    @pytest.mark.asyncio
    async def test_start_lead_admin_bypasses_rate_limits(self):
        from services.models import utc_now

        msg = make_message(text="/lead", user_id=999)
        state = make_state()
        with (
            patch("handlers.lead_form.config.ADMIN_ID", 999),
            patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="uk"),
            patch(
                "handlers.lead_form.get_user_lead_rate_status",
                new_callable=AsyncMock,
                return_value=(10, utc_now()),
            ) as mock_rate,
        ):
            await lead_handler.start_lead_form(msg, state)
        mock_rate.assert_not_awaited()
        state.set_state.assert_awaited_once_with(lead_handler.LeadForm.waiting_for_name)


class TestProcessName:
    @pytest.mark.asyncio
    async def test_valid_name_calls_update_data(self):
        msg = make_message(text="Anna")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_valid_name_advances_state(self):
        msg = make_message(text="Anna")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        state.set_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_numeric_input_rejected(self):
        msg = make_message(text="1234")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        msg.answer.assert_awaited_once()
        assert t("lead_bad_name", "uk") in msg.answer.call_args[0][0]
        state.update_data.assert_not_awaited()
        state.set_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_single_char_name_rejected(self):
        msg = make_message(text="a")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        msg.answer.assert_awaited_once()
        assert t("lead_bad_name", "uk") in msg.answer.call_args[0][0]
        state.set_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_too_long_name_rejected(self):
        msg = make_message(text="x" * 51)
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        msg.answer.assert_awaited_once()
        assert t("lead_bad_name", "uk") in msg.answer.call_args[0][0]
        state.set_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_name_en_lang(self):
        msg = make_message(text="John", lang_code="en")
        state = make_state(data={"lang": "en"})
        await lead_handler.process_name(msg, state)
        state.update_data.assert_awaited()
        state.set_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exactly_2_chars_accepted(self):
        msg = make_message(text="Jo")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_exactly_50_chars_accepted(self):
        msg = make_message(text="A" * 50)
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_name_html_escaped_in_reply_and_stored_raw(self):
        raw_name = "<b>Bob</b> & <script>"
        msg = make_message(text=raw_name)
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_name(msg, state)
        state.update_data.assert_awaited_once_with(name=raw_name)
        reply_text = msg.answer.call_args[0][0]
        assert "&lt;b&gt;Bob&lt;/b&gt; &amp; &lt;script&gt;" in reply_text
        assert "<b>Bob</b>" not in reply_text
        assert "<script>" not in reply_text


class TestProcessPhone:
    @pytest.mark.asyncio
    async def test_valid_phone_calls_update_data(self):
        msg = make_message(text="+380991234567")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_valid_phone_advances_state(self):
        msg = make_message(text="+380991234567")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        state.set_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_phone_abc_rejected(self):
        msg = make_message(text="abc")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        msg.answer.assert_awaited_once()
        assert t("lead_bad_phone", "uk") in msg.answer.call_args[0][0]
        state.update_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invalid_phone_too_short_rejected(self):
        msg = make_message(text="123")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        msg.answer.assert_awaited_once()
        state.set_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_international_phone(self):
        msg = make_message(text="+44 7700 900123")
        state = make_state(data={"lang": "en"})
        await lead_handler.process_phone(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_valid_phone_en_lang(self):
        msg = make_message(text="+380991234567", lang_code="en")
        state = make_state(data={"lang": "en"})
        await lead_handler.process_phone(msg, state)
        state.update_data.assert_awaited()

    @pytest.mark.asyncio
    async def test_phone_with_surrounding_whitespace_and_balanced_parens_accepted(self):
        msg = make_message(text="  +38 (099) 123-45-67  ")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        state.update_data.assert_awaited_once_with(phone="+38 (099) 123-45-67")
        state.set_state.assert_awaited_once_with(lead_handler.LeadForm.waiting_for_request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_phone",
        [
            "(380991234567",
            "380991234567)",
            ")380(991234567",
            "((380)991234567",
            "+38 () 1234567",
        ],
    )
    async def test_phone_with_unbalanced_or_empty_parens_rejected(self, bad_phone):
        msg = make_message(text=bad_phone)
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_phone(msg, state)
        msg.answer.assert_awaited_once()
        assert t("lead_bad_phone", "uk") in msg.answer.call_args[0][0]
        state.update_data.assert_not_awaited()
        state.set_state.assert_not_awaited()


class TestProcessRequest:
    @pytest.mark.asyncio
    async def test_short_request_rejected(self):
        msg = make_message(text="hi")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        await lead_handler.process_request(msg, state)
        msg.answer.assert_awaited()
        first_call_text = msg.answer.call_args_list[0][0][0]
        assert first_call_text == t("lead_bad_request", "uk")

    @pytest.mark.asyncio
    async def test_single_char_request_rejected(self):
        msg = make_message(text="x")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        await lead_handler.process_request(msg, state)
        first_call_text = msg.answer.call_args_list[0][0][0]
        assert first_call_text == t("lead_bad_request", "uk")

    @pytest.mark.asyncio
    async def test_exactly_2_chars_rejected(self):
        msg = make_message(text="ab")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        await lead_handler.process_request(msg, state)
        first_call_text = msg.answer.call_args_list[0][0][0]
        assert first_call_text == t("lead_bad_request", "uk")

    @pytest.mark.asyncio
    async def test_valid_request_edits_saving_message_into_final_status(self):
        msg = make_message(text="I need a Telegram bot for my shop")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = None
            await lead_handler.process_request(msg, state)
        msg.answer.assert_awaited_once_with(t("lead_saving", "uk"))
        saving_msg = msg.answer.return_value
        saving_msg.edit_text.assert_awaited_once()
        assert saving_msg.edit_text.call_args.args[0] == t("lead_success", "uk")
        assert "reply_markup" in saving_msg.edit_text.call_args.kwargs

    @pytest.mark.asyncio
    async def test_valid_request_on_success_clears_state(self):
        msg = make_message(text="I need a Telegram bot")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = None
            await lead_handler.process_request(msg, state)
        state.clear.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_valid_request_on_failure_confirms_and_clears_state(self, lead_db):
        msg = make_message(text="I need a bot")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=False), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = None
            await lead_handler.process_request(msg, state)
        state.clear.assert_awaited_once()
        assert msg.answer.return_value.edit_text.call_args.args[0] == t("lead_success", "uk")
        saved = (await lead_db.get_pending_leads())[0]
        assert saved.status == "failed"
        assert saved.attempts == 1

    @pytest.mark.asyncio
    async def test_admin_notification_html_escaped(self):
        msg = make_message(text="<script>alert(1)</script>", user_id=777, username="hack<er>&co")
        state = make_state(data={"lang": "uk", "name": "<b>Bob</b> & Co", "phone": "+380991234567<tag>"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = 999999
            await lead_handler.process_request(msg, state)

        msg.bot.send_message.assert_awaited_once()
        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert "&lt;b&gt;Bob&lt;/b&gt; &amp; Co" in admin_text
        assert "+380991234567&lt;tag&gt;" in admin_text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in admin_text
        assert "@hack&lt;er&gt;&amp;co" in admin_text
        assert "<script>" not in admin_text

    @pytest.mark.asyncio
    async def test_lead_form_html_escaping_name_and_request(self):
        msg = make_message(text="<script>alert(1)</script> & < 500$", user_id=123)
        state = make_state(data={"lang": "uk", "name": "<b>John</b>", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = 999999
            await lead_handler.process_request(msg, state)

        msg.bot.send_message.assert_awaited_once()
        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert "&lt;b&gt;John&lt;/b&gt;" in admin_text
        assert "&lt;script&gt;" in admin_text
        assert "&lt; 500$" in admin_text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("admin_lang,expected_title,expected_name_label", [
        ("uk", "Нова заявка", "Ім'я:"),
        ("en", "New request", "Name:"),
    ])
    async def test_admin_notification_uses_admin_language_from_db(
        self, monkeypatch, admin_lang, expected_title, expected_name_label
    ):
        msg = make_message(text="Bot for sales", user_id=123, username="user_sales")
        state = make_state(data={"lang": "uk", "name": "Maria", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.get_user_language", new_callable=AsyncMock) as mock_get_lang, \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = 999
            mock_get_lang.side_effect = lambda uid: admin_lang if uid == 999 else "uk"
            await lead_handler.process_request(msg, state)

        msg.bot.send_message.assert_awaited_once()
        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert expected_title in admin_text
        assert expected_name_label in admin_text
        assert "Maria" in admin_text
        assert "@user_sales" in admin_text

    @pytest.mark.asyncio
    async def test_admin_notification_sync_failed_in_english(self, monkeypatch):
        msg = make_message(text="Bot for sales", user_id=123)
        state = make_state(data={"lang": "uk", "name": "Maria", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", side_effect=RuntimeError("Sheets down")), \
             patch("handlers.lead_form.get_user_language", new_callable=AsyncMock) as mock_get_lang, \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = 999
            mock_get_lang.side_effect = lambda uid: "en" if uid == 999 else "uk"
            await lead_handler.process_request(msg, state)

        msg.bot.send_message.assert_awaited_once()
        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert "New request" in admin_text
        assert "Name:" in admin_text
        assert "Google Sheets" in admin_text
        assert "saved locally" in admin_text


    async def test_persists_pending_lead_before_sending_and_marks_sent(self, lead_db, monkeypatch):
        msg = make_message(text="A Telegram bot for my shop")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})

        async def send(name, phone, request, *, lead_uuid):
            pending = await lead_db.get_pending_leads()
            assert len(pending) == 1
            assert pending[0].status == "pending"
            assert pending[0].attempts == 0
            assert pending[0].lead_uuid == lead_uuid
            assert (name, phone, request) == (pending[0].name, pending[0].phone, pending[0].request_text)
            return True

        send_mock = AsyncMock(side_effect=send)
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", send_mock)
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", 999)
        await lead_handler.process_request(msg, state)

        async with lead_db.async_session() as session:
            saved = (await session.scalars(select(Lead))).one()
        assert saved.status == "sent"
        assert saved.attempts == 1
        assert saved.sent_at is not None
        assert saved.last_error is None
        assert await lead_db.get_pending_leads() == []
        send_mock.assert_awaited_once()
        msg.bot.send_message.assert_awaited_once()
        assert "⚠️" not in msg.bot.send_message.call_args.kwargs["text"]
        assert msg.answer.return_value.edit_text.call_args.args[0] == t("lead_success", "uk")
        state.clear.assert_awaited_once()

    async def test_sheets_timeout_keeps_lead_and_notifies_admin(self, lead_db, hanging_sheets, monkeypatch):
        sheets, async_api, cancelled = hanging_sheets
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", sheets.add_lead_to_sheet)
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", 999)
        msg = make_message(text="A Telegram bot for my shop")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})

        await lead_handler.process_request(msg, state)

        saved = (await lead_db.get_pending_leads())[0]
        assert saved.status == "failed"
        assert saved.attempts == 1
        assert "TimeoutError" in saved.last_error
        assert saved.sent_at is None
        assert saved.name == "Anna"
        assert saved.phone == "+380991234567"
        assert saved.request_text == msg.text
        assert UUID(saved.lead_uuid)
        async_api.wait_for.assert_awaited_once()
        assert cancelled.is_set()
        msg.bot.send_message.assert_awaited_once()
        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert "⚠️" in admin_text
        assert "Google Sheets" in admin_text
        assert saved.lead_uuid in admin_text
        assert msg.answer.return_value.edit_text.call_args.args[0] == t("lead_success", "uk")
        state.clear.assert_awaited_once()

    @pytest.mark.parametrize("error", [OSError("Offline"), ValueError("Invalid credentials"), RuntimeError("Unavailable")])
    async def test_any_sheet_error_keeps_lead_and_confirms_acceptance(self, lead_db, monkeypatch, error):
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", AsyncMock(side_effect=error))
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", 999)
        msg = make_message(text="A Telegram bot", lang_code="en")
        state = make_state(data={"lang": "en", "name": "John", "phone": "+380991234567"})

        await lead_handler.process_request(msg, state)

        saved = (await lead_db.get_pending_leads())[0]
        assert saved.status == "failed"
        assert saved.last_error == f"{type(error).__name__}: {error}"
        assert msg.answer.return_value.edit_text.call_args.args[0] == t("lead_success", "en")
        assert "⚠️" in msg.bot.send_message.call_args.kwargs["text"]
        state.clear.assert_awaited_once()

    @pytest.mark.parametrize("success", [True, False])
    async def test_admin_notification_failure_does_not_block_confirmation(self, lead_db, monkeypatch, success):
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", AsyncMock(return_value=success))
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", 999)
        msg = make_message(text="A Telegram bot")
        msg.bot.send_message.side_effect = RuntimeError("Telegram unavailable")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})

        await lead_handler.process_request(msg, state)

        async with lead_db.async_session() as session:
            saved = (await session.scalars(select(Lead))).one()
        assert saved.status == ("sent" if success else "failed")
        assert msg.answer.return_value.edit_text.call_args.args[0] == t("lead_success", "uk")
        state.clear.assert_awaited_once()

    async def test_fsm_is_cleared_if_confirmation_cannot_be_sent(self, lead_db, monkeypatch):
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", AsyncMock(return_value=True))
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", 999)
        msg = make_message(text="A Telegram bot")
        msg.answer.side_effect = [None, RuntimeError("Telegram unavailable")]
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})

        with pytest.raises(RuntimeError, match="Telegram unavailable"):
            await lead_handler.process_request(msg, state)

        msg.bot.send_message.assert_awaited_once()
        state.clear.assert_awaited_once()
        async with lead_db.async_session() as session:
            assert (await session.scalars(select(Lead))).one().status == "sent"

    async def test_already_sent_uuid_is_not_sent_twice(self, lead_db, monkeypatch):
        lead = await lead_db.create_lead(123, "Anna", "+380991234567", "A Telegram bot", lead_uuid="same-key")
        await lead_db.mark_lead_sent(lead.id)
        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", sheet_mock)
        monkeypatch.setattr(lead_handler.config, "ADMIN_ID", None)
        msg = make_message(text="A Telegram bot")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567", "lead_uuid": "same-key"})

        await lead_handler.process_request(msg, state)

        sheet_mock.assert_not_awaited()
        async with lead_db.async_session() as session:
            assert await session.scalar(select(func.count()).select_from(Lead)) == 1
            assert (await session.get(Lead, lead.id)).attempts == 1
        state.clear.assert_awaited_once()

    async def test_local_storage_failure_does_not_claim_acceptance(self, monkeypatch):
        monkeypatch.setattr(lead_handler, "create_lead", AsyncMock(side_effect=SQLAlchemyError("Database unavailable")))
        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(lead_handler, "add_lead_to_sheet", sheet_mock)
        msg = make_message(text="A Telegram bot")
        state = make_state(data={"lang": "uk", "name": "Anna", "phone": "+380991234567"})

        await lead_handler.process_request(msg, state)

        sheet_mock.assert_not_awaited()
        msg.bot.send_message.assert_not_awaited()
        assert msg.answer.call_args.args[0] == t("lead_error", "uk")
        state.clear.assert_not_awaited()


class TestSheets:
    def test_client_has_network_timeout(self, sheets_module, monkeypatch):
        client = MagicMock()
        service_account = MagicMock(return_value=client)
        monkeypatch.setattr(sheets_module.gspread, "service_account", service_account)
        assert sheets_module.get_gc() is client
        assert sheets_module.get_gc() is client
        client.set_timeout.assert_called_once_with(10.0)
        service_account.assert_called_once()

    async def test_success_keeps_row_format_and_does_not_log_personal_data(self, sheets_module, monkeypatch, caplog):
        client = MagicMock()
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)
        caplog.set_level(logging.INFO, logger=sheets_module.__name__)

        assert await sheets_module.add_lead_to_sheet(
            "Private Name", "+380991234567", "Private request", lead_uuid="lead-identifier"
        ) is True

        worksheet = client.open.return_value.sheet1
        worksheet.col_values.assert_not_called()
        worksheet.append_row.assert_called_once_with(
            ["Private Name", "'+380991234567", "Private request", "lead-identifier"],
            value_input_option="RAW",
        )
        assert "lead-identifier" in caplog.text
        assert "Private Name" not in caplog.text
        assert "+380991234567" not in caplog.text
        assert "Private request" not in caplog.text

    async def test_check_duplicate_skips_existing_uuid(self, sheets_module, monkeypatch, caplog):
        client = MagicMock()
        worksheet = client.open.return_value.sheet1
        worksheet.col_values.return_value = ["lead_uuid", "existing-uuid"]
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)
        caplog.set_level(logging.INFO, logger=sheets_module.__name__)

        assert await sheets_module.add_lead_to_sheet(
            "Private Name",
            "+380991234567",
            "Private request",
            lead_uuid="existing-uuid",
            check_duplicate=True,
        ) is True

        worksheet.col_values.assert_called_once_with(4)
        worksheet.append_row.assert_not_called()
        assert "skipped duplicate" in caplog.text
        assert "existing-uuid" in caplog.text
        assert "Private Name" not in caplog.text

    async def test_check_duplicate_appends_when_uuid_missing(self, sheets_module, monkeypatch):
        client = MagicMock()
        worksheet = client.open.return_value.sheet1
        worksheet.col_values.return_value = ["lead_uuid", "other-uuid"]
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)

        assert await sheets_module.add_lead_to_sheet(
            "Anna",
            "+380991234567",
            "Need bot",
            lead_uuid="new-uuid",
            check_duplicate=True,
        ) is True

        worksheet.col_values.assert_called_once_with(4)
        worksheet.append_row.assert_called_once_with(
            ["Anna", "'+380991234567", "Need bot", "new-uuid"],
            value_input_option="RAW",
        )

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
            ("+380991234567", "'+380991234567"),
            ("-1+1", "'-1+1"),
            ("@admin", "'@admin"),
            ("\tcmd", "'\tcmd"),
            ("\rcmd", "'\rcmd"),
            ("Normal text", "Normal text"),
            ("", ""),
        ],
    )
    def test_sanitize_cell_guards_against_formula_injection(self, sheets_module, raw, expected):
        assert sheets_module._sanitize_cell(raw) == expected

    def test_get_worksheet_uses_sheet_id_and_caches(self, sheets_module, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", "sheet-key-123")

        ws1 = sheets_module.get_worksheet()
        ws2 = sheets_module.get_worksheet()

        assert ws1 is ws2
        client.open_by_key.assert_called_once_with("sheet-key-123")
        client.open.assert_not_called()

    def test_get_worksheet_falls_back_to_sheet_name(self, sheets_module, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_NAME", "Leads")

        ws = sheets_module.get_worksheet()

        assert ws is client.open.return_value.sheet1
        client.open.assert_called_once_with("Leads")
        client.open_by_key.assert_not_called()

    async def test_worksheet_cache_resets_on_error(self, sheets_module, monkeypatch):
        client = MagicMock()
        worksheet = client.open.return_value.sheet1
        worksheet.append_row.side_effect = [OSError("boom"), None]
        monkeypatch.setattr(sheets_module, "get_gc", lambda: client)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)

        with pytest.raises(OSError):
            await sheets_module.add_lead_to_sheet("Anna", "1234567", "Req", lead_uuid="u1")

        assert sheets_module._worksheet is None
        assert await sheets_module.add_lead_to_sheet("Anna", "1234567", "Req", lead_uuid="u2") is True
        assert client.open.call_count == 2

    async def test_errors_propagate_without_logging_personal_data(self, sheets_module, monkeypatch, caplog):
        monkeypatch.setattr(sheets_module, "get_gc", MagicMock(side_effect=OSError("Private Name +380991234567")))
        caplog.set_level(logging.INFO, logger=sheets_module.__name__)

        with pytest.raises(OSError):
            await sheets_module.add_lead_to_sheet("Private Name", "+380991234567", "Request", lead_uuid="lead-identifier")

        assert "lead-identifier" in caplog.text
        assert "OSError" in caplog.text
        assert "Private Name" not in caplog.text
        assert "+380991234567" not in caplog.text

    async def test_cold_start_add_lead_does_not_deadlock(self, sheets_module, monkeypatch):
        client = MagicMock()
        service_account = MagicMock(return_value=client)
        monkeypatch.setattr(sheets_module.gspread, "service_account", service_account)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_ID", None)
        monkeypatch.setattr(sheets_module.config, "GOOGLE_SHEET_NAME", "Leads")
        assert sheets_module._gc is None
        assert sheets_module._worksheet is None

        result = await sheets_module.add_lead_to_sheet(
            "Alex", "+380501234567", "Need a bot", lead_uuid="cold-start-uuid"
        )

        assert result is True
        service_account.assert_called_once()
        client.set_timeout.assert_called_once_with(10.0)
        client.open.return_value.sheet1.append_row.assert_called_once_with(
            ["Alex", "'+380501234567", "Need a bot", "cold-start-uuid"],
            value_input_option="RAW",
        )

    async def test_hanging_sheet_call_times_out(self, hanging_sheets):
        sheets, async_api, cancelled = hanging_sheets
        with pytest.raises(TimeoutError):
            await sheets.add_lead_to_sheet("Test", "1234567", "Request", lead_uuid="lead-identifier")
        async_api.wait_for.assert_awaited_once()
        async_api.to_thread.assert_awaited_once_with(
            sheets._append_lead, "Test", "1234567", "Request", "lead-identifier", False
        )
        assert cancelled.is_set()


class TestCancelHandler:
    @pytest.mark.asyncio
    async def test_no_active_state_answers_cancel_nothing(self):
        msg = make_message(text="/cancel", lang_code="uk")
        state = make_state(current=None)
        await lead_handler.cancel_handler(msg, state)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("cancel_nothing", "uk")

    @pytest.mark.asyncio
    async def test_no_active_state_does_not_clear(self):
        msg = make_message(text="/cancel", lang_code="uk")
        state = make_state(current=None)
        await lead_handler.cancel_handler(msg, state)
        state.clear.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_active_state_clears_state(self):
        msg = make_message(text="/cancel", lang_code="uk")
        state = make_state(current="LeadForm:waiting_for_name")
        await lead_handler.cancel_handler(msg, state)
        state.clear.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_active_state_answers_cancel_form(self):
        msg = make_message(text="/cancel", lang_code="uk")
        state = make_state(current="LeadForm:waiting_for_phone")
        await lead_handler.cancel_handler(msg, state)
        msg.answer.assert_awaited_once()
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("cancel_form", "uk")

    @pytest.mark.asyncio
    async def test_cancel_nothing_en_lang(self):
        msg = make_message(text="/cancel", lang_code="en")
        state = make_state(current=None, data={"lang": "en"})
        await lead_handler.cancel_handler(msg, state)
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("cancel_nothing", "en")

    @pytest.mark.asyncio
    async def test_cancel_form_en_lang(self):
        msg = make_message(text="/cancel", lang_code="en")
        state = make_state(current="LeadForm:waiting_for_request", data={"lang": "en"})
        await lead_handler.cancel_handler(msg, state)
        call_text = msg.answer.call_args[0][0]
        assert call_text == t("cancel_form", "en")

    @pytest.mark.asyncio
    async def test_cancel_via_inline_callback(self):
        cb = make_callback(data="form:cancel")
        state = make_state(current="LeadForm:waiting_for_name")
        await lead_handler.cancel_handler(cb, state)
        cb.answer.assert_awaited_once()
        state.clear.assert_awaited_once()
        cb.message.answer.assert_awaited_once()
        call_text = cb.message.answer.call_args[0][0]
        assert call_text == t("cancel_form", "uk")

    def test_lead_form_handlers_allow_slash_commands_to_escape_fsm(self):
        by_func: dict[object, list[tuple[object, ...]]] = {}
        for handler_fn, filters, _ in lead_handler.router.message.handlers:
            by_func.setdefault(handler_fn, []).append(filters)

        for handler in (
            lead_handler.process_name,
            lead_handler.process_phone,
            lead_handler.process_request,
        ):
            filter_reprs = [repr(flt) for flt in by_func[handler][0]]
            assert "~F.text.startswith('/')" in filter_reprs

        for filters in by_func[lead_handler.handle_non_text_in_form]:
            filter_reprs = [repr(flt) for flt in filters]
            assert "~F.text" in filter_reprs


class TestAdminPanel:
    @pytest.mark.asyncio
    async def test_show_admin_panel_command_non_admin(self):
        msg = make_message(user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.show_admin_panel(msg)
        msg.answer.assert_awaited_once()
        assert t("stats_no_access", "uk") in msg.answer.call_args[0][0]

    @pytest.mark.asyncio
    async def test_show_admin_panel_command_admin(self):
        msg = make_message(user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.show_admin_panel(msg)
        msg.answer.assert_awaited_once()
        assert t("admin_panel_title", "uk") in msg.answer.call_args[0][0]

    @pytest.mark.asyncio
    async def test_show_admin_panel_callback_admin(self):
        cb = make_callback(data="admin:panel", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.show_admin_panel(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert t("admin_panel_title", "uk") in cb.message.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_show_admin_panel_callback_non_admin(self):
        cb = make_callback(data="admin:panel", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.show_admin_panel(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_show_admin_panel_callback_no_admin_configured(self):
        cb = make_callback(data="admin:panel", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = None
            await admin_handler.show_admin_panel(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)

    @pytest.mark.asyncio
    async def test_admin_stats_callback(self):
        cb = make_callback(data="admin:stats", user_id=999)
        stats = {"total": 10, "users": 5, "today": 2}
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value=stats):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_stats(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert "10" in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_stats_callback_non_admin(self):
        cb = make_callback(data="admin:stats", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_stats(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_docs_callback_empty(self):
        cb = make_callback(data="admin:docs", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, return_value=[]):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_docs(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert t("doc_list_empty", "uk") in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_docs_callback_non_empty(self):
        cb = make_callback(data="admin:docs", user_id=999)
        sample_docs = [{"id": 1, "filename": "sample.pdf", "file_type": "pdf", "chunk_count": 3, "uploaded_at": "2026-10-22 12:00:00"}]
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, return_value=sample_docs):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_docs(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert "sample.pdf" in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:del:1" in callbacks
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_docs_callback_non_admin(self):
        cb = make_callback(data="admin:docs", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_docs(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_upload_hint_callback(self):
        cb = make_callback(data="admin:upload_hint", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_upload_hint(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert t("admin_upload_hint", "uk") in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_upload_hint_callback_non_admin(self):
        cb = make_callback(data="admin:upload_hint", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_upload_hint(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_del_doc_by_id_callback(self):
        cb = make_callback(data="admin:del:1", user_id=999)
        sample_docs = [{"id": 1, "filename": "sample.pdf", "file_type": "pdf", "chunk_count": 3, "uploaded_at": "2026-10-22"}]
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, side_effect=[sample_docs, []]), \
             patch("handlers.admin.delete_document_by_id", new_callable=AsyncMock, return_value=True) as mock_del:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_delete_doc(cb)
        mock_del.assert_awaited_once_with(1)
        cb.answer.assert_awaited_once_with(t("doc_deleted_toast", "uk", filename="sample.pdf"))
        assert "<b>" not in cb.answer.call_args.args[0]
        cb.message.edit_text.assert_awaited_once()
        assert t("doc_list_empty", "uk") in cb.message.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_admin_del_doc_by_name_callback(self):
        cb = make_callback(data="admin:del:sample.pdf", user_id=999)
        sample_docs = [{"id": 1, "filename": "sample.pdf", "file_type": "pdf", "chunk_count": 3, "uploaded_at": "2026-10-22"}]
        remaining_docs = [{"id": 2, "filename": "other.docx", "file_type": "docx", "chunk_count": 2, "uploaded_at": "2026-10-22"}]
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, side_effect=[sample_docs, remaining_docs]), \
             patch("handlers.admin.delete_document_by_name", new_callable=AsyncMock, return_value=True) as mock_del:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_delete_doc(cb)
        mock_del.assert_awaited_once_with("sample.pdf")
        cb.answer.assert_awaited_once_with(t("doc_deleted_toast", "uk", filename="sample.pdf"))
        assert "<b>" not in cb.answer.call_args.args[0]
        cb.message.edit_text.assert_awaited_once()
        assert "other.docx" in cb.message.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_admin_del_doc_toast_truncates_long_filename_without_html(self):
        long_name = "a" * 120 + ".pdf"
        cb = make_callback(data="admin:del:1", user_id=999)
        sample_docs = [{"id": 1, "filename": long_name, "file_type": "pdf", "chunk_count": 1, "uploaded_at": "2026-10-22"}]
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="en"), \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, side_effect=[sample_docs, []]), \
             patch("handlers.admin.delete_document_by_id", new_callable=AsyncMock, return_value=True):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_delete_doc(cb)
        toast = cb.answer.call_args.args[0]
        assert "<b>" not in toast
        assert "..." in toast
        assert len(toast) <= 200

    @pytest.mark.asyncio
    async def test_admin_del_doc_callback_non_admin(self):
        cb = make_callback(data="admin:del:1", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_delete_doc(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_back_main_callback(self):
        cb = make_callback(data="admin:back_main", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_back_main(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert t("welcome_back", "uk", name="Test") in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_back_main_callback_non_admin(self):
        cb = make_callback(data="admin:back_main", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_back_main(cb)
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_back_main_escapes_html_first_name(self):
        cb = make_callback(data="admin:back_main", user_id=999)
        cb.from_user.first_name = "<i>Admin</i> & <tag>"
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_back_main(cb)
        rendered = cb.message.edit_text.call_args[0][0]
        assert "&lt;i&gt;Admin&lt;/i&gt; &amp; &lt;tag&gt;" in rendered
        assert "<i>Admin</i>" not in rendered

    @pytest.mark.asyncio
    async def test_upload_non_admin_rejected(self):
        msg = make_message(user_id=123)
        msg.document = MagicMock()
        msg.document.file_name = "test.pdf"
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.handle_document_upload(msg)
        msg.answer.assert_awaited_once_with(t("non_text", "uk"))

    @pytest.mark.asyncio
    async def test_admin_clear_all_docs_asks_confirmation_without_deleting(self):
        cb = make_callback(data="admin:clear_all_docs", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.clear_all_documents", new_callable=AsyncMock) as mock_clear:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_clear_all_docs(cb)
        mock_clear.assert_not_awaited()
        cb.answer.assert_awaited_once_with()
        cb.message.edit_text.assert_awaited_once()
        assert cb.message.edit_text.call_args[0][0] == t("admin_clear_all_confirm", "uk")
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert callbacks == ["admin:confirm_clear_all", "admin:cancel_clear_all"]

    @pytest.mark.asyncio
    async def test_admin_clear_all_docs_callback_non_admin(self):
        cb = make_callback(data="admin:clear_all_docs", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.clear_all_documents", new_callable=AsyncMock) as mock_clear:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_clear_all_docs(cb)
        mock_clear.assert_not_awaited()
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_confirm_clear_all_deletes_documents(self):
        cb = make_callback(data="admin:confirm_clear_all", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.clear_all_documents", new_callable=AsyncMock, return_value=3) as mock_clear:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_confirm_clear_all(cb)
        mock_clear.assert_awaited_once()
        cb.answer.assert_awaited_once_with(t("doc_all_cleared", "uk", count=3), show_alert=True)
        cb.message.edit_text.assert_awaited_once()
        assert t("doc_list_empty", "uk") in cb.message.edit_text.call_args[0][0]
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        assert markup is not None
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert "admin:panel" in callbacks

    @pytest.mark.asyncio
    async def test_admin_confirm_clear_all_non_admin_forbidden(self):
        cb = make_callback(data="admin:confirm_clear_all", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.clear_all_documents", new_callable=AsyncMock) as mock_clear:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_confirm_clear_all(cb)
        mock_clear.assert_not_awaited()
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_cancel_clear_all_keeps_documents(self):
        cb = make_callback(data="admin:cancel_clear_all", user_id=999)
        sample_docs = [{"id": 1, "filename": "price.pdf", "file_type": "pdf", "chunk_count": 4, "uploaded_at": "2026-10-22"}]
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.clear_all_documents", new_callable=AsyncMock) as mock_clear, \
             patch("handlers.admin.list_documents", new_callable=AsyncMock, return_value=sample_docs):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_cancel_clear_all(cb)
        mock_clear.assert_not_awaited()
        cb.answer.assert_awaited_once_with(t("admin_clear_all_cancelled", "uk"))
        cb.message.edit_text.assert_awaited_once()
        assert "price.pdf" in cb.message.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_handle_document_upload_uses_index_lock(self):
        msg = make_message(user_id=999)
        msg.document = MagicMock()
        msg.document.file_name = "test.pdf"
        msg.document.file_size = 1024
        msg.bot.download = AsyncMock(return_value=io.BytesIO(b"dummy pdf bytes"))
        wait_msg = MagicMock()
        wait_msg.edit_text = AsyncMock()
        msg.answer = AsyncMock(return_value=wait_msg)

        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.index_document", new_callable=AsyncMock, return_value={"is_replaced": False, "chunk_count": 5}) as mock_idx:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.handle_document_upload(msg)

        mock_idx.assert_awaited_once_with("test.pdf", b"dummy pdf bytes")
        wait_msg.edit_text.assert_awaited_once()
        assert "5" in wait_msg.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            zipfile.BadZipFile("File is not a zip file"),
            RuntimeError("Corrupted PDF stream"),
            Exception("Unexpected embedding failure"),
        ],
    )
    async def test_handle_document_upload_corrupted_or_api_error_updates_wait_msg(self, exc):
        msg = make_message(user_id=999)
        msg.document = MagicMock()
        msg.document.file_name = "broken<1>.docx"
        msg.document.file_size = 512
        msg.bot.download = AsyncMock(return_value=io.BytesIO(b"not a valid zip"))
        wait_msg = MagicMock()
        wait_msg.edit_text = AsyncMock()
        wait_msg.delete = AsyncMock()
        msg.answer = AsyncMock(return_value=wait_msg)

        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.index_document", new_callable=AsyncMock, side_effect=exc):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.handle_document_upload(msg)

        wait_msg.edit_text.assert_awaited_once_with(
            t("doc_index_error", "uk", filename="broken&lt;1&gt;.docx")
        )

    @pytest.mark.asyncio
    async def test_handle_document_upload_deletes_wait_msg_when_edit_fails(self):
        msg = make_message(user_id=999)
        msg.document = MagicMock()
        msg.document.file_name = "broken.pdf"
        msg.document.file_size = 512
        msg.bot.download = AsyncMock(return_value=io.BytesIO(b"bad pdf"))
        wait_msg = MagicMock()
        wait_msg.edit_text = AsyncMock(side_effect=RuntimeError("message cannot be edited"))
        wait_msg.delete = AsyncMock()
        msg.answer = AsyncMock(side_effect=[wait_msg, None])

        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.index_document", new_callable=AsyncMock, side_effect=zipfile.BadZipFile("corrupt")):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.handle_document_upload(msg)

        wait_msg.delete.assert_awaited_once()
        assert msg.answer.await_count == 2
        assert msg.answer.call_args_list[1].args[0] == t("doc_index_error", "uk", filename="broken.pdf")

    @pytest.mark.asyncio
    async def test_batch_document_upload_concurrent(self):
        doc_names = ["doc1.pdf", "doc2.pdf", "doc3.docx"]
        messages = []
        wait_messages = []
        for name in doc_names:
            msg = make_message(user_id=999)
            msg.document = MagicMock()
            msg.document.file_name = name
            msg.document.file_size = 1024
            wait_msg = MagicMock()
            wait_msg.edit_text = AsyncMock()
            msg.answer = AsyncMock(return_value=wait_msg)
            msg.bot.download = AsyncMock(return_value=io.BytesIO(b"content"))
            messages.append(msg)
            wait_messages.append(wait_msg)

        async def fake_index(filename, file_bytes):
            await asyncio.sleep(0.01)
            return {"is_replaced": False, "chunk_count": 3}

        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.index_document", side_effect=fake_index) as mock_index:
            mock_cfg.ADMIN_ID = 999
            await asyncio.gather(*[admin_handler.handle_document_upload(m) for m in messages])

        assert mock_index.await_count == 3
        for name, wait_msg in zip(doc_names, wait_messages):
            wait_msg.edit_text.assert_awaited_once()
            assert t("doc_indexed_new", "uk", filename=name, chunks=3) in wait_msg.edit_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_show_admin_panel_includes_retry_button_when_failed_leads_exist(self):
        cb = make_callback(data="admin:panel", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.count_pending_leads", new_callable=AsyncMock, return_value=2):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.show_admin_panel(cb)
        markup = cb.message.edit_text.call_args.kwargs.get("reply_markup")
        buttons = [btn for row in markup.inline_keyboard for btn in row]
        callbacks = [btn.callback_data for btn in buttons]
        assert "admin:retry_leads" in callbacks
        retry_btn = next(btn for btn in buttons if btn.callback_data == "admin:retry_leads")
        assert retry_btn.text == t("admin_btn_retry_leads", "uk", count=2)

    @pytest.mark.asyncio
    async def test_admin_retry_leads_non_admin_forbidden(self):
        cb = make_callback(data="admin:retry_leads", user_id=123)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.get_pending_leads", new_callable=AsyncMock) as mock_pending, \
             patch("handlers.admin.retry_failed_leads", new_callable=AsyncMock) as mock_retry:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_retry_leads(cb)
        mock_pending.assert_not_awaited()
        mock_retry.assert_not_awaited()
        cb.answer.assert_awaited_once_with(t("stats_no_access", "uk"), show_alert=True)
        cb.message.edit_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_retry_leads_empty(self):
        cb = make_callback(data="admin:retry_leads", user_id=999)
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.get_pending_leads", new_callable=AsyncMock, return_value=[]), \
             patch("handlers.admin.retry_failed_leads", new_callable=AsyncMock) as mock_retry:
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_retry_leads(cb)
        mock_retry.assert_not_awaited()
        cb.answer.assert_awaited_once_with(t("admin_retry_leads_empty", "uk"))
        cb.message.edit_text.assert_awaited_once()
        assert cb.message.edit_text.call_args[0][0] == t("admin_retry_leads_empty", "uk")

    @pytest.mark.asyncio
    async def test_admin_retry_leads_success(self, real_db, monkeypatch):
        from datetime import timedelta

        from services.models import utc_now

        first = await real_db.create_lead(101, "Anna", "+380991234567", "Need a bot")
        second = await real_db.create_lead(102, "Oleh", "+380991234568", "Need RAG")
        await real_db.mark_lead_failed(first.id, "TimeoutError: initial")
        async with real_db.async_session.begin() as session:
            stale_row = await session.get(Lead, second.id)
            stale_row.created_at = utc_now() - timedelta(seconds=120)

        for fn_name in ("get_pending_leads", "mark_lead_sent", "mark_lead_failed"):
            monkeypatch.setattr(outbox_module.db, fn_name, getattr(real_db, fn_name))
        monkeypatch.setattr(admin_handler, "get_pending_leads", real_db.get_pending_leads)
        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(outbox_module.sheets, "add_lead_to_sheet", sheet_mock)
        monkeypatch.setattr(admin_handler.config, "ADMIN_ID", 999)

        cb = make_callback(data="admin:retry_leads", user_id=999)
        with patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            await admin_handler.cb_admin_retry_leads(cb)

        assert sheet_mock.await_count == 2
        assert sheet_mock.call_args_list[0].args == ("Oleh", "+380991234568", "Need RAG")
        assert sheet_mock.call_args_list[0].kwargs == {"lead_uuid": second.lead_uuid, "check_duplicate": True}
        assert sheet_mock.call_args_list[1].args == ("Anna", "+380991234567", "Need a bot")
        assert sheet_mock.call_args_list[1].kwargs == {"lead_uuid": first.lead_uuid, "check_duplicate": True}

        assert await real_db.count_pending_leads(pending_older_than_sec=60) == 0
        async with real_db.async_session() as session:
            saved_first = await session.get(Lead, first.id)
            saved_second = await session.get(Lead, second.id)
        assert saved_first.status == "sent"
        assert saved_first.attempts == 2
        assert saved_first.last_error is None
        assert saved_first.sent_at is not None
        assert saved_second.status == "sent"
        assert saved_second.attempts == 1
        assert saved_second.last_error is None

        cb.answer.assert_awaited_once_with(t("admin_retry_leads_running", "uk", count=2))
        cb.message.edit_text.assert_awaited_once()
        assert cb.message.edit_text.call_args[0][0] == t("admin_retry_leads_report", "uk", sent=2, failed=0)

    @pytest.mark.asyncio
    async def test_admin_retry_leads_sheets_failure_updates_attempts_and_error(self, real_db, monkeypatch):
        first = await real_db.create_lead(101, "Anna", "+380991234567", "Need a bot")
        second = await real_db.create_lead(102, "Oleh", "+380991234568", "Need RAG")
        await real_db.mark_lead_failed(first.id, "OSError: first error")
        await real_db.mark_lead_failed(second.id, "OSError: first error")

        for fn_name in ("get_pending_leads", "mark_lead_sent", "mark_lead_failed"):
            monkeypatch.setattr(outbox_module.db, fn_name, getattr(real_db, fn_name))
        monkeypatch.setattr(admin_handler, "get_pending_leads", real_db.get_pending_leads)
        sheet_mock = AsyncMock(side_effect=[True, RuntimeError("Google Sheets 503")])
        monkeypatch.setattr(outbox_module.sheets, "add_lead_to_sheet", sheet_mock)
        monkeypatch.setattr(admin_handler.config, "ADMIN_ID", 999)

        cb = make_callback(data="admin:retry_leads", user_id=999)
        with patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="en"):
            await admin_handler.cb_admin_retry_leads(cb)

        assert await real_db.count_failed_leads() == 1
        async with real_db.async_session() as session:
            saved_first = await session.get(Lead, first.id)
            saved_second = await session.get(Lead, second.id)
        assert saved_first.status == "sent"
        assert saved_first.attempts == 2
        assert saved_first.last_error is None
        assert saved_second.status == "failed"
        assert saved_second.attempts == 2
        assert saved_second.last_error == "RuntimeError: Google Sheets 503"
        assert saved_second.sent_at is None

        cb.message.edit_text.assert_awaited_once()
        assert cb.message.edit_text.call_args[0][0] == t("admin_retry_leads_report", "en", sent=1, failed=1)

    @pytest.mark.asyncio
    async def test_admin_retry_leads_respects_sheets_timeout(self, real_db, hanging_sheets, monkeypatch):
        sheets, async_api, cancelled = hanging_sheets
        lead = await real_db.create_lead(101, "Anna", "+380991234567", "Need a bot")
        await real_db.mark_lead_failed(lead.id, "OSError: initial")

        for fn_name in ("get_pending_leads", "mark_lead_sent", "mark_lead_failed"):
            monkeypatch.setattr(outbox_module.db, fn_name, getattr(real_db, fn_name))
        monkeypatch.setattr(admin_handler, "get_pending_leads", real_db.get_pending_leads)
        monkeypatch.setattr(outbox_module.sheets, "add_lead_to_sheet", sheets.add_lead_to_sheet)
        monkeypatch.setattr(admin_handler.config, "ADMIN_ID", 999)

        cb = make_callback(data="admin:retry_leads", user_id=999)
        with patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"):
            await admin_handler.cb_admin_retry_leads(cb)

        async_api.wait_for.assert_awaited_once()
        assert cancelled.is_set()
        async with real_db.async_session() as session:
            saved = await session.get(Lead, lead.id)
        assert saved.status == "failed"
        assert saved.attempts == 2
        assert saved.last_error.startswith("TimeoutError:")
        assert cb.message.edit_text.call_args[0][0] == t("admin_retry_leads_report", "uk", sent=0, failed=1)

    @pytest.mark.asyncio
    async def test_admin_commands_clear_active_fsm_and_del_doc_usage_hint(self):
        with (
            patch("handlers.admin.config") as mock_cfg,
            patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"),
            patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value={"total": 0, "users": 0, "today": 0}),
            patch("handlers.admin.list_documents", new_callable=AsyncMock, return_value=[]),
            patch("handlers.admin.count_pending_leads", new_callable=AsyncMock, return_value=0),
        ):
            mock_cfg.ADMIN_ID = 999
            for handler_fn, cmd in (
                (admin_handler.show_admin_panel, "/admin"),
                (admin_handler.cmd_stats, "/stats"),
                (admin_handler.cmd_docs, "/docs"),
                (admin_handler.cmd_del_doc, "/del_doc"),
            ):
                msg = make_message(text=cmd, user_id=999)
                state = make_state(current="LeadForm:waiting_for_name")
                await handler_fn(msg, state)
                state.clear.assert_awaited_once()
                if cmd == "/del_doc":
                    assert msg.answer.call_args.args[0] == t("doc_del_usage", "uk")

    @pytest.mark.asyncio
    async def test_second_admin_has_panel_access_and_receives_lead_notification(self):
        cb = make_callback(data="admin:panel", user_id=6564579842)
        with (
            patch("handlers.admin.config.ADMIN_ID", 999),
            patch("handlers.admin.config.ADMIN_IDS", (999, 6564579842)),
            patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="en"),
            patch("handlers.admin.count_pending_leads", new_callable=AsyncMock, return_value=0),
        ):
            await admin_handler.show_admin_panel(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert t("admin_panel_title", "en") in cb.message.edit_text.call_args.args[0]

        msg = make_message(text="Need a CRM bot", user_id=123, username="client")
        state = make_state(data={"lang": "en", "name": "Alex", "phone": "+380991234567"})
        with (
            patch("handlers.lead_form.add_lead_to_sheet", new_callable=AsyncMock, return_value=True),
            patch("handlers.lead_form.get_user_language", new_callable=AsyncMock, return_value="en"),
            patch("handlers.lead_form.config.ADMIN_ID", 999),
            patch("handlers.lead_form.config.ADMIN_IDS", (999, 6564579842)),
        ):
            await lead_handler.process_request(msg, state)

        notified_chats = [call.kwargs["chat_id"] for call in msg.bot.send_message.await_args_list]
        assert notified_chats == [999, 6564579842]

    @pytest.mark.asyncio
    async def test_admin_callbacks_ignore_inaccessible_message(self):
        cb = make_callback(data="admin:stats", user_id=999)
        cb.message = MagicMock()  # Not types.Message
        with (
            patch("handlers.admin.config") as mock_cfg,
            patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"),
            patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value={"total": 1, "users": 1, "today": 1}),
        ):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_stats(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_not_called()

    @pytest.mark.asyncio
    async def test_admin_callback_double_click_ignores_not_modified_error(self):
        from aiogram.exceptions import TelegramAPIError

        cb = make_callback(data="admin:stats", user_id=999)
        cb.message.edit_text = AsyncMock(side_effect=TelegramAPIError("message is not modified"))
        with patch("handlers.admin.config") as mock_cfg, \
             patch("handlers.admin.get_user_language", new_callable=AsyncMock, return_value="uk"), \
             patch("handlers.admin.get_dialog_stats", new_callable=AsyncMock, return_value={"total": 1, "users": 1, "today": 1}):
            mock_cfg.ADMIN_ID = 999
            await admin_handler.cb_admin_stats(cb)
        cb.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_admin_notify_lead_escapes_long_html_within_telegram_limit(self):
        msg = make_message(text="<" * 2500, user_id=777, username="user")
        state = make_state(data={"lang": "uk", "name": "Bob", "phone": "+380991234567"})
        with patch("handlers.lead_form.add_lead_to_sheet", return_value=True), \
             patch("handlers.lead_form.config") as mock_cfg:
            mock_cfg.ADMIN_ID = 999999
            await lead_handler.process_request(msg, state)

        admin_text = msg.bot.send_message.call_args.kwargs["text"]
        assert len(admin_text) <= 4096
        assert "......" not in admin_text
        assert "<" not in admin_text.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "")

    def test_escape_truncated_never_produces_double_ellipsis(self):
        result = lead_handler._escape_truncated("<" * 2500, 2500, max_raw_len=2000)
        assert result.endswith("...")
        assert not result.endswith("......")
        assert len(result) <= 2500

        dots_result = lead_handler._escape_truncated("a" * 1998 + ".....", 2500, max_raw_len=2000)
        assert dots_result.endswith("...")
        assert not dots_result.endswith("......")

    @pytest.mark.asyncio
    async def test_process_request_handles_missing_fsm_fields(self):
        msg = make_message(text="Need a bot")
        state = make_state(data={"lang": "uk"})
        await lead_handler.process_request(msg, state)
        state.clear.assert_awaited_once()
        assert msg.answer.call_args.args[0] == t("lead_error", "uk")

    def test_get_admin_docs_keyboard_caps_buttons_at_50(self):
        from keyboards import get_admin_docs_keyboard

        docs = [{"id": i, "filename": f"doc_{i}.pdf"} for i in range(80)]
        markup = get_admin_docs_keyboard(docs, "uk")
        del_buttons = [
            btn for row in markup.inline_keyboard for btn in row
            if btn.callback_data.startswith("admin:del:")
        ]
        assert len(del_buttons) == 50
