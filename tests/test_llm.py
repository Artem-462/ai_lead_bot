import importlib.util
import logging
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from google.genai.errors import APIError

_llm_path = os.path.join(PROJECT_ROOT, "services", "llm.py")
_spec = importlib.util.spec_from_file_location("services.llm.real", _llm_path)
llm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(llm)

from i18n import t


@pytest.fixture(autouse=True)
def reset_llm_cooldowns():
    llm.reset_model_cooldowns()
    yield
    llm.reset_model_cooldowns()


class TestErrorDetection:
    def test_api_error_503(self):
        err = APIError(message="Service Unavailable", code=503)
        assert llm._is_unavailable_error(err) is True

    def test_api_error_429(self):
        err = APIError(message="Too Many Requests", code=429)
        assert llm._is_unavailable_error(err) is True

    def test_api_error_400(self):
        err = APIError(message="Bad Request", code=400)
        assert llm._is_unavailable_error(err) is False

    def test_string_marker_unavailable(self):
        err = Exception("503 UNAVAILABLE: High Demand")
        assert llm._is_unavailable_error(err) is True

    def test_string_marker_resource_exhausted(self):
        err = Exception("RESOURCE_EXHAUSTED: quota exceeded")
        assert llm._is_unavailable_error(err) is True

    def test_unrelated_exception(self):
        err = ValueError("Invalid token configuration")
        assert llm._is_unavailable_error(err) is False

    def test_api_error_404_model_not_found(self):
        err = APIError(message="Model not found", code=404)
        assert llm._is_model_not_found_error(err) is True

    def test_string_marker_not_found(self):
        err = Exception("models/gemini-3.8-flash is NOT_FOUND")
        assert llm._is_model_not_found_error(err) is True

    def test_string_marker_404(self):
        err = Exception("HTTP 404: Not Found")
        assert llm._is_model_not_found_error(err) is True

    def test_unrelated_error_not_model_not_found(self):
        err = APIError(message="Service Unavailable", code=503)
        assert llm._is_model_not_found_error(err) is False


class TestMarkdownCleanup:
    def test_clean_markdown_removes_headers(self):
        raw = "### Важливий заголовок\n## Підзаголовок\nТекст"
        cleaned = llm._clean_markdown(raw)
        assert "###" not in cleaned
        assert "##" not in cleaned
        assert "Важливий заголовок" in cleaned
        assert "Підзаголовок" in cleaned

    def test_clean_markdown_removes_bold_asterisks(self):
        raw = "Це **дуже** важлива **інформація**."
        cleaned = llm._clean_markdown(raw)
        assert "**" not in cleaned
        assert cleaned == "Це дуже важлива інформація."

    def test_clean_markdown_preserves_clean_text(self):
        clean = "📌 Пункт 1\n🔹 Пункт 2"
        assert llm._clean_markdown(clean) == clean

    def test_system_prompt_contains_formatting_rule(self):
        prompt = llm._build_system_instruction("база")
        assert "СУВОРЕ ПРАВИЛО ФОРМАТУВАННЯ" in prompt
        assert "Не використовуй Markdown-теги заголовків ('###', '##')" in prompt
        assert "виділення жирним через подвійні зірочки ('**')" in prompt
        assert "короткий дефіс ('-')" in prompt
        assert "\u2014" not in prompt
        assert "\u2013" not in prompt

    def test_system_prompt_english_contains_dash_rule(self):
        prompt = llm._build_system_instruction("base", "en")
        assert "Never use em-dashes or en-dashes" in prompt
        assert "plain short hyphen ('-')" in prompt

    @pytest.mark.parametrize("raw,expected", [
        ("Бот \u2014 це помічник", "Бот - це помічник"),
        ("bots\u2014unlike websites\u2014work 24/7", "bots - unlike websites - work 24/7"),
        ("Термін: 1\u20133 дні", "Термін: 1-3 дні"),
        ("Ціна \u2015 від 50$", "Ціна - від 50$"),
        ("Різниця \u221210%", "Різниця -10%"),
        ("Пункт 1\n\u2014 Пункт 2", "Пункт 1\n- Пункт 2"),
    ])
    def test_normalize_dashes(self, raw, expected):
        assert llm._normalize_dashes(raw) == expected

    def test_system_prompt_contains_conciseness_and_a2_b1_rules(self):
        uk_prompt = llm._build_system_instruction("база", "uk")
        en_prompt = llm._build_system_instruction("база", "en")
        assert "лаконічн" in uk_prompt
        assert "A2-B1" in en_prompt

    def test_system_prompt_conversational_and_language_purity_rules(self):
        uk_prompt = llm._build_system_instruction("база", "uk")
        assert "наприкінці КОЖНОГО повідомлення" in uk_prompt
        assert "не переказуй увесь прайс-лист" in uk_prompt
        assert "уточнювальне питання" in uk_prompt
        assert "ще НЕ звучало в історії діалогу" in uk_prompt
        assert "технічні чи організаційні реплики" in uk_prompt
        assert "У коротких відповідях на 1-3 речення не використовуй списки зі значками (📌, 🔹)" in uk_prompt
        assert "мовою співрозмовника" in uk_prompt
        assert "суржику" in uk_prompt
        assert "сленг" in uk_prompt
        assert "провокації" in uk_prompt

        en_prompt = llm._build_system_instruction("база", "en")
        assert "at the end of EVERY message" in en_prompt
        assert "reply naturally in the client's language" in en_prompt
        assert "Never mix languages" in en_prompt
        assert "Ukrainian and English" in en_prompt

    def test_knowledge_base_has_no_russian_umny_and_is_ukrainian(self):
        with open(llm.KB_PATH, "r", encoding="utf-8") as f:
            kb_text = f.read()
        assert "Умный" not in kb_text
        assert "Розумний бот зі штучним інтелектом" in kb_text
        assert "Термін:" in kb_text


class TestGetAiAnswer:
    @pytest.fixture(autouse=True)
    def clean_sessions(self):
        llm._sessions.clear()
        yield
        llm._sessions.clear()

    @pytest.mark.asyncio
    async def test_message_too_long(self):
        long_text = "x" * 1001
        result = await llm.get_ai_answer(123, long_text, "uk")
        assert result == t("llm_too_long", "uk")

    @pytest.mark.asyncio
    async def test_success_on_first_try(self):
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "Hello, I can help you build a bot."
            ans = await llm.get_ai_answer(123, "Tell me about bots", "en")
            assert ans == "Hello, I can help you build a bot."
            mock_call.assert_awaited_once()
            assert mock_call.call_args[0][0] == "gemini-4-helium"

    @pytest.mark.asyncio
    async def test_503_triggers_60s_cooldown_and_immediate_failover(self, caplog):
        err_503 = APIError(message="503 UNAVAILABLE High Demand", code=503)
        caplog.set_level(logging.WARNING)
        with (
            patch.object(llm.time, "monotonic", return_value=1000.0),
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [err_503, "Success from flash-lite"]
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == "Success from flash-lite"
            assert mock_call.await_count == 2
            mock_sleep.assert_not_awaited()
            assert mock_call.call_args_list[0][0][0] == "gemini-4-helium"
            assert mock_call.call_args_list[1][0][0] == "gemini-3.5-flash-lite"
            assert llm._model_cooldown_until["gemini-4-helium"] == 1060.0
            assert "gemini-4-helium" in caplog.text
            assert "60s" in caplog.text

    @pytest.mark.asyncio
    async def test_timeout_triggers_60s_cooldown_and_immediate_failover(self, caplog):
        caplog.set_level(logging.WARNING)
        with (
            patch.object(llm.time, "monotonic", return_value=2000.0),
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [TimeoutError("timed out"), "Fast failover reply"]
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == "Fast failover reply"
            assert mock_call.await_count == 2
            mock_sleep.assert_not_awaited()
            assert mock_call.call_args_list[0][0][0] == "gemini-4-helium"
            assert mock_call.call_args_list[1][0][0] == "gemini-3.5-flash-lite"
            assert llm._model_cooldown_until["gemini-4-helium"] == 2060.0
            assert "timeout" in caplog.text
            assert "60s" in caplog.text

    @pytest.mark.asyncio
    async def test_minute_429_triggers_60s_cooldown_and_skips_until_expiry(self, caplog):
        err_429_rpm = APIError(message="429 RESOURCE_EXHAUSTED: RPM limit reached", code=429)
        caplog.set_level(logging.WARNING)
        now = [500.0]
        with (
            patch.object(llm.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [err_429_rpm, "First from flash-lite", "Second from flash-lite", "Back to helium"]
            ans1 = await llm.get_ai_answer(123, "Q1", "uk")
            assert ans1 == "First from flash-lite"
            assert llm._model_cooldown_until["gemini-4-helium"] == 560.0
            assert "60s" in caplog.text

            now[0] = 530.0
            ans2 = await llm.get_ai_answer(123, "Q2", "uk")
            assert ans2 == "Second from flash-lite"

            now[0] = 560.0
            ans3 = await llm.get_ai_answer(123, "Q3", "uk")
            assert ans3 == "Back to helium"

            mock_sleep.assert_not_awaited()
            called_models = [call.args[0] for call in mock_call.call_args_list]
            assert called_models == [
                "gemini-4-helium",
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-4-helium",
            ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("daily_message", [
        "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
        "429 PerDay quota exceeded",
        "429 daily limit reached",
        "429 RPD exceeded for model",
    ])
    async def test_daily_429_sets_1800s_cooldown_and_skips_model_on_next_call(self, daily_message, caplog):
        err_daily = APIError(message=daily_message, code=429)
        caplog.set_level(logging.WARNING)
        now = [100.0]
        with (
            patch.object(llm.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [err_daily, "Answer 1 from flash-lite", "Answer 2 from flash-lite"]
            ans1 = await llm.get_ai_answer(123, "First question", "uk")
            assert ans1 == "Answer 1 from flash-lite"
            assert llm._model_cooldown_until["gemini-4-helium"] == 1900.0
            assert "1800s" in caplog.text
            assert "daily quota" in caplog.text

            now[0] = 1000.0
            ans2 = await llm.get_ai_answer(123, "Second question", "uk")
            assert ans2 == "Answer 2 from flash-lite"

            mock_sleep.assert_not_awaited()
            called_models = [call.args[0] for call in mock_call.call_args_list]
            assert called_models == [
                "gemini-4-helium",
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
            ]
            assert called_models[2:].count("gemini-4-helium") == 0

    @pytest.mark.asyncio
    async def test_fallback_to_third_model(self):
        err_429 = APIError(message="429 Too Many Requests", code=429)
        with (
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [err_429, err_429, "Success from 3rd model"]
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == "Success from 3rd model"
            assert mock_call.await_count == 3
            mock_sleep.assert_not_awaited()
            assert [c.args[0] for c in mock_call.call_args_list] == [
                "gemini-4-helium",
                "gemini-3.5-flash-lite",
                "gemini-3.8-flash",
            ]

    @pytest.mark.asyncio
    async def test_all_models_fail_returns_timeout_message(self):
        err_503 = APIError(message="503 UNAVAILABLE", code=503)
        with (
            patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_call.side_effect = [err_503] * 3
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == t("llm_timeout", "uk")
            assert mock_call.await_count == 3
            mock_sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_all_models_on_cooldown_probes_earliest_expiring_model(self, caplog):
        caplog.set_level(logging.WARNING)
        llm._model_cooldown_until["gemini-4-helium"] = 2000.0
        llm._model_cooldown_until["gemini-3.5-flash-lite"] = 1050.0
        llm._model_cooldown_until["gemini-3.8-flash"] = 1020.0
        with (
            patch.object(llm.time, "monotonic", return_value=1000.0),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="Recovered from 3.8-flash") as mock_call,
        ):
            ans = await llm.get_ai_answer(123, "Still works?", "uk")
            assert ans == "Recovered from 3.8-flash"
            mock_call.assert_awaited_once()
            assert mock_call.call_args.args[0] == "gemini-3.8-flash"
            assert "gemini-3.8-flash" not in llm._model_cooldown_until
            assert "All configured Gemini models are on cooldown" in caplog.text

    @pytest.mark.asyncio
    async def test_markdown_cleaned_in_response(self):
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "### Привіт!\nЦе **гарний** бот."
            ans = await llm.get_ai_answer(123, "Привіт", "uk")
            assert "###" not in ans
            assert "**" not in ans
            assert "Привіт!\nЦе гарний бот." in ans

    @pytest.mark.asyncio
    async def test_long_dashes_normalized_in_response_and_history(self):
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "Бот \u2014 це зручно, термін 1\u20133 дні."
            ans = await llm.get_ai_answer(123, "Розкажи про бота", "uk")
            assert ans == "Бот - це зручно, термін 1-3 дні."
            assert "\u2014" not in ans
            assert "\u2013" not in ans
            history = llm._get_history(123)
            stored_reply = llm._extract_content_text(history[-1])
            assert stored_reply == ans
            assert "\u2014" not in stored_reply
            assert "\u2013" not in stored_reply

    @pytest.mark.asyncio
    async def test_non_retryable_error_fails_immediately(self):
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.side_effect = ValueError("Fatal API format error")
            ans = await llm.get_ai_answer(123, "Hello", "uk")
            assert ans == t("llm_error", "uk")
            mock_call.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_session_history_stored_and_cleared(self):
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "Response 1"
            await llm.get_ai_answer(999, "Msg 1", "uk")
            assert len(llm._get_history(999)) == 2

            llm.clear_history(999)
            assert len(llm._get_history(999)) == 0

    @pytest.mark.asyncio
    async def test_model_not_found_switches_immediately_without_sleep(self):
        err_404 = APIError(message="404 NOT_FOUND", code=404)
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call, \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_call.side_effect = [err_404, "Success from 2nd model"]
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == "Success from 2nd model"
            assert mock_call.await_count == 2
            mock_sleep.assert_not_awaited()
            assert mock_call.call_args_list[0][0][0] == "gemini-4-helium"
            assert mock_call.call_args_list[1][0][0] == "gemini-3.5-flash-lite"

    @pytest.mark.asyncio
    async def test_model_not_found_404_fast_fallback(self):
        err_404 = APIError(message="404 NOT_FOUND: models/gemini-4-helium", code=404)
        with patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call, \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_call.side_effect = [err_404, "Success from flash-lite"]
            ans = await llm.get_ai_answer(123, "Need bot", "uk")
            assert ans == "Success from flash-lite"
            assert mock_call.await_count == 2
            mock_sleep.assert_not_awaited()
            assert mock_call.call_args_list[0][0][0] == "gemini-4-helium"
            assert mock_call.call_args_list[1][0][0] == "gemini-3.5-flash-lite"

    @pytest.mark.asyncio
    async def test_session_capacity_capped_at_500(self):
        llm._sessions.clear()
        for i in range(500):
            llm._get_history(i)
        assert len(llm._sessions) == 500
        assert 0 in llm._sessions

        llm._get_history(500)
        assert len(llm._sessions) == 500
        assert 0 not in llm._sessions
        assert 500 in llm._sessions

        llm._get_history(1)
        assert len(llm._sessions) == 500
        assert 1 in llm._sessions

    @pytest.mark.asyncio
    async def test_has_documents_fast_check_used(self):
        mock_has_docs = AsyncMock(return_value=False)
        with patch("services.db.has_documents", mock_has_docs), \
             patch.object(llm, "has_documents", mock_has_docs, create=True), \
             patch.object(llm, "_call_model", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "Normal KB reply"
            ans = await llm.get_ai_answer(123, "Hello", "uk")
            assert ans == "Normal KB reply"
            mock_has_docs.assert_awaited_once()


class TestHybridKnowledgeBase:
    @pytest.fixture(autouse=True)
    def company_context(self):
        llm._sessions.clear()
        with (
            patch.object(llm, "load_knowledge_base", return_value="Бот збирає заявки цілодобово. Базовий тариф: $100.") as load,
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=True),
        ):
            yield load
        llm._sessions.clear()

    @pytest.mark.asyncio
    async def test_general_consultation_with_documents_and_no_relevant_chunks(self, company_context):
        question = "Чим бот корисний для бізнесу?"
        answer = "Бот збирає заявки цілодобово й допомагає не втрачати звернення клієнтів."
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=[]) as search,
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=answer) as model,
        ):
            result = await llm.get_ai_answer(123, question, "uk")
        assert result == answer
        assert "📄" not in result
        company_context.assert_called_once_with()
        search.assert_awaited_once_with(question)
        model.assert_awaited_once()
        prompt = model.call_args.args[2]
        assert "Бот збирає заявки цілодобово" in prompt
        assert "knowledge_base.txt" in prompt
        assert "не є причиною" in prompt

    @pytest.mark.asyncio
    async def test_general_answer_does_not_cite_unused_document(self, company_context):
        chunks = [{"content": "Підтримка коштує $50.", "filename": "price.pdf", "page_number": 2}]
        answer = "Бот приймає заявки цілодобово."
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=f"BASE_ANSWER\n{answer}") as model,
        ):
            result = await llm.get_ai_answer(123, "Чим бот корисний для бізнесу?", "uk")
        assert result == answer
        assert "BASE_ANSWER" not in result
        assert "📄" not in result
        company_context.assert_called_once_with()
        assert "Підтримка коштує $50." in model.call_args.args[2]
        assert "Бот збирає заявки цілодобово" in model.call_args.args[2]

    @pytest.mark.parametrize("lang,question,answer,footer", [
        ("uk", "Яка ціна бота?", "Ціна бота - $300.", "📄 Джерело: price.pdf (стор. 2)"),
        ("en", "What is the bot price?", "The bot price is $300.", "📄 Source: price.pdf (p. 2)"),
    ])
    @pytest.mark.asyncio
    async def test_document_facts_take_priority_and_have_exact_source(self, company_context, lang, question, answer, footer):
        chunks = [{"content": "Ціна бота: $300.", "filename": "price.pdf", "page_number": 2}]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=f"DOCUMENT_ANSWER: 1\n{answer}") as model,
        ):
            result = await llm.get_ai_answer(123, question, lang)
        assert result == f"{answer}\n\n{footer}"
        company_context.assert_called_once_with()
        prompt = model.call_args.args[2]
        assert "Базовий тариф: $100." in prompt
        assert "Ціна бота: $300." in prompt
        assert "Фрагменти документів мають пріоритет" in prompt
        assert "DOCUMENT_ANSWER" not in result

    @pytest.mark.asyncio
    async def test_only_used_retrieved_fragment_is_cited(self):
        chunks = [
            {"content": "Графік роботи", "filename": "schedule.pdf", "page_number": 1, "score": 0.95},
            {"content": "Ціна: $300", "filename": "price.pdf", "page_number": 4, "score": 0.90},
        ]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="DOCUMENT_ANSWER: 2\nЦіна - $300."),
        ):
            result = await llm.get_ai_answer(123, "Яка ціна?", "uk")
        assert result == "Ціна - $300.\n\n📄 Джерело: price.pdf (стор. 4)"
        assert "schedule.pdf" not in result

    @pytest.mark.asyncio
    async def test_sources_from_all_used_documents_are_preserved(self):
        chunks = [
            {"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2, "score": 0.96},
            {"content": "Підтримка: $50/міс.", "filename": "support.docx", "page_number": 3, "score": 0.89},
        ]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock,
                         return_value="DOCUMENT_ANSWER: 1, 2\nБот - $300, підтримка - $50/міс."),
        ):
            result = await llm.get_ai_answer(123, "Яка вартість бота та підтримки?", "uk")
        assert "📄 Джерело: price.pdf (стор. 2), support.docx (стор. 3)" in result

    @pytest.mark.asyncio
    async def test_price_from_company_context_is_available_without_document_match(self):
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=[]),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="Базовий тариф - $100.") as model,
        ):
            result = await llm.get_ai_answer(123, "Який базовий тариф?", "uk")
        assert result == "Базовий тариф - $100."
        assert "Базовий тариф: $100." in model.call_args.args[2]
        assert "📄" not in result

    @pytest.mark.parametrize("documents_available", [True, False])
    @pytest.mark.parametrize("lang", ["uk", "en"])
    @pytest.mark.asyncio
    async def test_unknown_specific_facts_return_honest_refusal(self, documents_available, lang):
        with (
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=documents_available),
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=[]) as search,
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="NO_RAG_ANSWER") as model,
        ):
            result = await llm.get_ai_answer(123, "What is the enterprise SLA penalty?", lang)
        assert result == t("rag_no_answer", lang)
        assert "NO_RAG_ANSWER" in model.call_args.args[2]
        assert "ані в документах, ані в knowledge_base.txt" in model.call_args.args[2]
        assert not llm._get_history(123)
        assert search.await_count == int(documents_available)

    @pytest.mark.asyncio
    async def test_unknown_fact_is_not_invented_from_unrelated_documents(self):
        chunks = [{"content": "Ціна бота: $300.", "filename": "price.pdf", "page_number": 2}]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="NO_RAG_ANSWER"),
        ):
            result = await llm.get_ai_answer(123, "Який штраф передбачений корпоративним SLA?", "uk")
        assert result == t("rag_no_answer", "uk")
        assert "📄" not in result

    @pytest.mark.asyncio
    async def test_search_failure_does_not_disable_general_consultation(self, caplog):
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, side_effect=RuntimeError("Embedding failed")),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="Бот збирає заявки цілодобово.") as model,
        ):
            result = await llm.get_ai_answer(123, "Чим корисний бот?", "uk")
        assert result == "Бот збирає заявки цілодобово."
        assert "Бот збирає заявки цілодобово" in model.call_args.args[2]
        assert "Document search failed" in caplog.text

    @pytest.mark.parametrize("error", [SQLAlchemyError("Database unavailable"), OSError("Database unavailable")])
    @pytest.mark.asyncio
    async def test_database_failure_keeps_company_context(self, error):
        with (
            patch.object(llm, "has_documents", new_callable=AsyncMock, side_effect=error),
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock) as search,
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="Бот збирає заявки цілодобово."),
        ):
            result = await llm.get_ai_answer(123, "Чим корисний бот?", "uk")
        assert result == "Бот збирає заявки цілодобово."
        search.assert_not_awaited()

    @pytest.mark.parametrize("identifiers", ["0", "2", "price.pdf", "knowledge_base.txt", ""])
    @pytest.mark.asyncio
    async def test_invalid_document_citations_are_stripped_with_warning(self, identifiers, caplog):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        caplog.set_level(logging.WARNING)
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(
                llm,
                "_call_model",
                new_callable=AsyncMock,
                return_value=f"DOCUMENT_ANSWER: {identifiers}\nЦіна - $300.",
            ),
        ):
            result = await llm.get_ai_answer(123, "Яка ціна?", "uk")
        assert result == "Ціна - $300."
        assert "DOCUMENT_ANSWER" not in result
        assert "📄" not in result
        assert "Invalid document source identifiers" in caplog.text
        assert llm._get_history(123)

    @pytest.mark.parametrize("identifiers", ["1, 99", "1, knowledge_base.txt", "0, 1"])
    @pytest.mark.asyncio
    async def test_mixed_valid_and_invalid_citations_keep_only_valid_sources(self, identifiers, caplog):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        caplog.set_level(logging.WARNING)
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(
                llm,
                "_call_model",
                new_callable=AsyncMock,
                return_value=f"DOCUMENT_ANSWER: {identifiers}\nЦіна - $300.",
            ),
        ):
            result = await llm.get_ai_answer(123, "Яка ціна?", "uk")
        assert result == "Ціна - $300.\n\n📄 Джерело: price.pdf (стор. 2)"
        assert "DOCUMENT_ANSWER" not in result
        assert "Invalid document source identifiers" in caplog.text

    @pytest.mark.asyncio
    async def test_base_answer_with_suffix_returns_clean_body(self):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(
                llm,
                "_call_model",
                new_callable=AsyncMock,
                return_value="BASE_ANSWER: knowledge_base.txt\nБазовий тариф - $100.",
            ),
        ):
            result = await llm.get_ai_answer(123, "Який базовий тариф?", "uk")
        assert result == "Базовий тариф - $100."
        assert "BASE_ANSWER" not in result
        assert "📄" not in result

    @pytest.mark.asyncio
    async def test_source_marker_without_answer_returns_empty_response_message(self):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="BASE_ANSWER\n"),
        ):
            result = await llm.get_ai_answer(123, "Яка ціна?", "uk")
        assert result == t("llm_empty", "uk")

    def test_sources_deduplicate_and_sort_page_numbers(self):
        chunks = [
            {"filename": "price.pdf", "page_number": 4},
            {"filename": "price.pdf", "page_number": 2},
            {"filename": "price.pdf", "page_number": 4},
        ]
        assert llm.format_sources(chunks, "uk") == "price.pdf (стор. 2, 4)"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["", ": knowledge_base.txt", ": none"])
    async def test_base_answer_at_end_is_stripped_and_omits_sources(self, suffix):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        model_reply = f"Базовий тариф - $100.\nBASE_ANSWER{suffix}"
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=model_reply),
        ):
            result = await llm.get_ai_answer(123, "Який базовий тариф?", "uk")
        assert result == "Базовий тариф - $100."
        assert "BASE_ANSWER" not in result
        assert "📄" not in result

    @pytest.mark.asyncio
    async def test_sources_marker_is_stripped_from_response(self):
        chunks = [{"content": "Ціна: $300", "filename": "price.pdf", "page_number": 2}]
        model_reply = "DOCUMENT_ANSWER: 1\nЦіна бота - $300.\nSOURCES: price.pdf (стор. 2)"
        with (
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=model_reply),
        ):
            result = await llm.get_ai_answer(123, "Яка ціна?", "uk")
        assert "SOURCES:" not in result
        assert result == "Ціна бота - $300.\n\n📄 Джерело: price.pdf (стор. 2)"

    def test_format_sources_english(self):
        chunks = [
            {"filename": "catalog.pdf", "page_number": 5},
            {"filename": "catalog.pdf", "page_number": 3},
        ]
        assert llm.format_sources(chunks, "en") == "catalog.pdf (p. 3, 5)"

    def test_system_prompt_localized_button_and_strict_language(self):
        uk_prompt = llm._build_system_instruction("База", "uk")
        assert '"📝 Залишити заявку"' in uk_prompt
        assert "мовою співрозмовника" in uk_prompt
        assert "українською та англійською" in uk_prompt

        en_prompt = llm._build_system_instruction("База", "en")
        assert '"📝 Leave a request"' in en_prompt
        assert "reply naturally in the client's language" in en_prompt
        assert "A2-B1" in en_prompt


class TestContextualSearchAndTokenLimits:
    @pytest.fixture(autouse=True)
    def clean_sessions(self):
        llm._sessions.clear()
        yield
        llm._sessions.clear()

    @pytest.mark.asyncio
    async def test_followup_question_builds_contextual_search_query_and_preserves_llm_input(self):
        chunks = [{"content": "Стандарт ($300): бот + CRM + підтримка", "filename": "price.pdf", "page_number": 2}]
        with (
            patch.object(llm, "load_knowledge_base", return_value="Базовий опис"),
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=True),
            patch("services.rag.search_knowledge_base", new_callable=AsyncMock, return_value=chunks) as search,
            patch.object(llm, "_call_model", new_callable=AsyncMock) as model,
        ):
            model.side_effect = [
                "DOCUMENT_ANSWER: 1\nЄ 3 тарифи: Базовий ($100), Стандарт ($300), Преміум ($600).",
                "DOCUMENT_ANSWER: 1\nУ тариф Стандарт входять бот, CRM та підтримка.",
            ]
            await llm.get_ai_answer(42, "Які є тарифи на ботів?", "uk")
            followup = "А що входить у другий варіант?"
            await llm.get_ai_answer(42, followup, "uk")

        assert search.await_count == 2
        assert search.await_args_list[0].args == ("Які є тарифи на ботів?",)
        enriched_query = search.await_args_list[1].args[0]
        assert "Які є тарифи на ботів?" in enriched_query
        assert "Стандарт ($300)" in enriched_query
        assert followup in enriched_query
        assert "📄" not in enriched_query
        assert len(enriched_query) <= 500

        llm_contents = model.await_args_list[1].args[1]
        assert len(llm_contents) == 3
        assert llm._extract_content_text(llm_contents[-1]) == followup

    def test_contextual_search_query_caps_length_at_500_chars(self):
        history = [
            llm.genai_types.Content(role="user", parts=[llm.genai_types.Part(text="Питання " * 80)]),
            llm.genai_types.Content(role="model", parts=[llm.genai_types.Part(text="Відповідь " * 80)]),
        ]
        followup = "А другий варіант?"
        query = llm._build_search_query(followup, history)
        assert len(query) <= 500
        assert query.endswith(followup)

    @pytest.mark.asyncio
    async def test_history_is_trimmed_to_max_history_chars_keeping_recent_turns(self, monkeypatch):
        monkeypatch.setattr(llm.config, "MAX_HISTORY_CHARS", 120)
        llm._update_history(77, "Old question " + "a" * 40, "Old answer " + "b" * 40)
        llm._update_history(77, "Mid question " + "c" * 30, "Mid answer " + "d" * 30)
        llm._update_history(77, "Recent question", "Recent answer")

        with (
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=False),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value="Final answer") as model,
        ):
            await llm.get_ai_answer(77, "New question", "uk")

        sent_contents = model.await_args.args[1]
        sent_texts = [llm._extract_content_text(item) for item in sent_contents]
        assert sent_texts[-1] == "New question"
        prior_history = sent_contents[:-1]
        assert prior_history[0].role == "user"
        assert sum(len(llm._extract_content_text(item)) for item in prior_history) <= 120
        assert "Recent question" in sent_texts
        assert "Recent answer" in sent_texts
        assert not any(text.startswith("Old question") for text in sent_texts)

    @pytest.mark.asyncio
    async def test_call_model_passes_max_output_tokens_and_thinking_level_low(self, monkeypatch):
        monkeypatch.setattr(llm.config, "MAX_OUTPUT_TOKENS", 777)
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", "low")
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_BUDGET", 0)
        fake_response = type("Resp", (), {"text": "Answer"})()
        mock_generate = AsyncMock(return_value=fake_response)
        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.genai_types, "ThinkingConfig", wraps=llm.genai_types.ThinkingConfig) as mock_thinking,
            patch.object(llm.genai_types, "GenerateContentConfig", wraps=llm.genai_types.GenerateContentConfig) as mock_cfg,
        ):
            result = await llm._call_model("gemini-4-helium", [], "system prompt")

        assert result == "Answer"
        mock_thinking.assert_called_once_with(thinking_level="LOW")
        mock_cfg.assert_called_once()
        assert mock_cfg.call_args.kwargs["max_output_tokens"] == 777
        assert mock_cfg.call_args.kwargs["system_instruction"] == "system prompt"
        assert "thinking_config" in mock_cfg.call_args.kwargs

    @pytest.mark.asyncio
    async def test_call_model_falls_back_to_legacy_thinking_budget_when_level_unset(self, monkeypatch):
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", None)
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_BUDGET", 0)
        fake_response = type("Resp", (), {"text": "Answer"})()
        mock_generate = AsyncMock(return_value=fake_response)
        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.genai_types, "ThinkingConfig", wraps=llm.genai_types.ThinkingConfig) as mock_thinking,
            patch.object(llm.genai_types, "GenerateContentConfig", wraps=llm.genai_types.GenerateContentConfig) as mock_cfg,
        ):
            result = await llm._call_model("gemini-2.5-flash", [], "system prompt")

        assert result == "Answer"
        mock_thinking.assert_called_once_with(thinking_budget=0)
        mock_cfg.assert_called_once()
        assert "thinking_config" in mock_cfg.call_args.kwargs

    @pytest.mark.asyncio
    async def test_call_model_omits_thinking_config_when_level_unset_and_budget_negative(self, monkeypatch):
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", None)
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_BUDGET", -1)
        fake_response = type("Resp", (), {"text": "Answer"})()
        mock_generate = AsyncMock(return_value=fake_response)
        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.genai_types, "GenerateContentConfig", wraps=llm.genai_types.GenerateContentConfig) as mock_cfg,
        ):
            result = await llm._call_model("gemini-4-helium", [], "system prompt")

        assert result == "Answer"
        mock_cfg.assert_called_once()
        assert "thinking_config" not in mock_cfg.call_args.kwargs

    @pytest.mark.asyncio
    async def test_call_model_omits_thinking_config_when_sdk_lacks_class(self, monkeypatch):
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", "low")
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_BUDGET", 0)
        monkeypatch.setattr(llm.genai_types, "ThinkingConfig", None)
        fake_response = type("Resp", (), {"text": "Answer"})()
        mock_generate = AsyncMock(return_value=fake_response)
        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.genai_types, "GenerateContentConfig", wraps=llm.genai_types.GenerateContentConfig) as mock_cfg,
        ):
            result = await llm._call_model("gemini-4-helium", [], "system prompt")

        assert result == "Answer"
        mock_cfg.assert_called_once()
        assert "thinking_config" not in mock_cfg.call_args.kwargs

    @pytest.mark.asyncio
    @pytest.mark.parametrize("err_msg", [
        "400 INVALID_ARGUMENT: thinking_config is not supported by this model",
        "400 INVALID_ARGUMENT: thinking_level is not supported",
    ])
    async def test_call_model_retries_without_thinking_config_when_unsupported(self, monkeypatch, err_msg):
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", "low")
        unsupported_err = APIError(message=err_msg, code=400)
        fake_response = type("Resp", (), {"text": "Fallback without thinking"})()
        mock_generate = AsyncMock(side_effect=[unsupported_err, fake_response])
        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.genai_types, "GenerateContentConfig", wraps=llm.genai_types.GenerateContentConfig) as mock_cfg,
        ):
            result = await llm._call_model("gemini-3.5-flash-lite", [], "system prompt")

        assert result == "Fallback without thinking"
        assert mock_generate.await_count == 2
        assert mock_cfg.call_count == 2
        assert "thinking_config" in mock_cfg.call_args_list[0].kwargs
        assert "thinking_config" not in mock_cfg.call_args_list[1].kwargs

    @pytest.mark.asyncio
    async def test_call_model_uses_configured_gemini_timeout_sec(self, monkeypatch):
        monkeypatch.setattr(llm.config, "GEMINI_TIMEOUT_SEC", 9.5)
        fake_response = type("Resp", (), {"text": "Answer"})()
        mock_generate = AsyncMock(return_value=fake_response)
        captured_timeouts: list[float] = []

        async def fake_wait_for(coro, timeout):
            captured_timeouts.append(timeout)
            return await coro

        with (
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch.object(llm.asyncio, "wait_for", side_effect=fake_wait_for),
        ):
            result = await llm._call_model("gemini-4-helium", [], "system prompt")

        assert result == "Answer"
        assert captured_timeouts == [9.5]

    @pytest.mark.asyncio
    async def test_fallback_preserved_when_thinking_config_unsupported_and_next_model_succeeds(self, monkeypatch):
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_LEVEL", None)
        monkeypatch.setattr(llm.config, "GEMINI_THINKING_BUDGET", 0)
        unsupported_err = APIError(
            message="400 INVALID_ARGUMENT: thinkingBudget is not supported",
            code=400,
        )
        err_503 = APIError(message="503 UNAVAILABLE", code=503)
        fake_response = type("Resp", (), {"text": "Second model reply"})()
        mock_generate = AsyncMock(side_effect=[unsupported_err, err_503, fake_response])
        with (
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=False),
            patch.object(llm.client.aio.models, "generate_content", mock_generate),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await llm.get_ai_answer(88, "Hello", "en")

        assert result == "Second model reply"
        mock_sleep.assert_not_awaited()
        assert mock_generate.await_count == 3
        assert mock_generate.await_args_list[-1].kwargs["model"] == "gemini-3.5-flash-lite"

    def test_clean_service_markers_preserves_normal_english_word_sources(self):
        text = "You can connect multiple data sources to the bot, including CRM and sheets."
        assert llm._clean_service_markers(text) == text

    def test_sessions_evict_lru_not_fifo(self, monkeypatch):
        monkeypatch.setattr(llm, "MAX_SESSIONS", 2)
        llm._sessions.clear()
        llm._get_history(1)
        llm._get_history(2)
        llm._get_history(1)  # touch user 1 -> user 2 becomes LRU
        llm._get_history(3)
        assert list(llm._sessions.keys()) == [1, 3]
        llm._sessions.clear()

    @pytest.mark.asyncio
    async def test_empty_safety_response_does_not_retry_other_models(self):
        with (
            patch.object(llm, "has_documents", new_callable=AsyncMock, return_value=False),
            patch.object(llm, "_call_model", new_callable=AsyncMock, return_value=None) as mock_call,
        ):
            result = await llm.get_ai_answer(77, "Hello", "en")

        assert result == t("llm_empty", "en")
        mock_call.assert_awaited_once()
