import importlib
import os
from unittest.mock import patch

import pytest


def reload_config(env_vars: dict[str, str]):
    base_env = {
        "BOT_TOKEN": "token123",
        "GEMINI_API_KEY": "key123",
    }
    base_env.update(env_vars)
    with patch.dict(os.environ, base_env, clear=True):
        import config
        return importlib.reload(config)


class TestConfig:
    def test_default_gemini_models_order(self):
        cfg = reload_config({})
        assert cfg.DEFAULT_GEMINI_MODELS == (
            "gemini-4-helium",
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
        )
        assert cfg.GEMINI_MODELS == [
            "gemini-4-helium",
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
        ]
        assert cfg.GEMINI_MODEL == "gemini-4-helium"
        assert cfg.GEMINI_TIMEOUT_SEC == 12.0
        assert cfg.GEMINI_THINKING_LEVEL == "low"
        assert cfg.GEMINI_THINKING_BUDGET == -1
        assert cfg.MAX_OUTPUT_TOKENS == 2048

    def test_custom_gemini_models_env(self):
        cfg = reload_config({"GEMINI_MODELS": "custom-1, custom-2"})
        assert cfg.GEMINI_MODELS == ["custom-1", "custom-2"]
        assert cfg.GEMINI_MODEL == "custom-1"

    def test_single_gemini_model_env_reorders_default(self):
        cfg = reload_config({"GEMINI_MODEL": "gemini-3.8-flash"})
        assert cfg.GEMINI_MODELS == [
            "gemini-3.8-flash",
            "gemini-4-helium",
            "gemini-3.5-flash-lite",
        ]
        assert cfg.GEMINI_MODEL == "gemini-3.8-flash"

    @pytest.mark.parametrize("level,expected", [
        ("minimal", "minimal"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("LOW", "low"),
        (" default ", None),
    ])
    def test_valid_gemini_thinking_level(self, level, expected):
        cfg = reload_config({"GEMINI_THINKING_LEVEL": level})
        assert cfg.GEMINI_THINKING_LEVEL == expected

    def test_invalid_gemini_thinking_level_raises(self):
        with pytest.raises(ValueError, match="GEMINI_THINKING_LEVEL"):
            reload_config({"GEMINI_THINKING_LEVEL": "turbo"})

    def test_legacy_thinking_budget_disables_default_thinking_level(self):
        cfg = reload_config({"GEMINI_THINKING_BUDGET": "0"})
        assert cfg.GEMINI_THINKING_LEVEL is None
        assert cfg.GEMINI_THINKING_BUDGET == 0

    def test_thinking_level_takes_precedence_over_budget(self):
        cfg = reload_config({
            "GEMINI_THINKING_LEVEL": "medium",
            "GEMINI_THINKING_BUDGET": "0",
        })
        assert cfg.GEMINI_THINKING_LEVEL == "medium"
        assert cfg.GEMINI_THINKING_BUDGET == 0

    @pytest.mark.parametrize("budget", ["-1", "0", "256"])
    def test_valid_gemini_thinking_budget(self, budget):
        cfg = reload_config({"GEMINI_THINKING_BUDGET": budget})
        assert cfg.GEMINI_THINKING_BUDGET == int(budget)

    def test_invalid_gemini_thinking_budget_raises(self):
        with pytest.raises(ValueError, match="GEMINI_THINKING_BUDGET"):
            reload_config({"GEMINI_THINKING_BUDGET": "-2"})

    def test_defaults_for_outbox_and_quota(self):
        cfg = reload_config({})
        assert cfg.OUTBOX_RETRY_INTERVAL_SEC == 300
        assert cfg.OUTBOX_MAX_ATTEMPTS == 5
        assert cfg.DAILY_USER_MESSAGE_LIMIT == 30

    def test_custom_outbox_and_quota(self):
        cfg = reload_config({
            "OUTBOX_RETRY_INTERVAL_SEC": "60",
            "OUTBOX_MAX_ATTEMPTS": "10",
            "DAILY_USER_MESSAGE_LIMIT": "50",
        })
        assert cfg.OUTBOX_RETRY_INTERVAL_SEC == 60
        assert cfg.OUTBOX_MAX_ATTEMPTS == 10
        assert cfg.DAILY_USER_MESSAGE_LIMIT == 50

    @pytest.mark.parametrize("invalid_val", ["0", "-1"])
    def test_invalid_outbox_params_raise(self, invalid_val):
        with pytest.raises(ValueError, match="positive"):
            reload_config({"OUTBOX_RETRY_INTERVAL_SEC": invalid_val})

        with pytest.raises(ValueError, match="positive"):
            reload_config({"OUTBOX_MAX_ATTEMPTS": invalid_val})

    def test_invalid_daily_limit_negative_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            reload_config({"DAILY_USER_MESSAGE_LIMIT": "-1"})

    def test_daily_limit_zero_is_valid(self):
        cfg = reload_config({"DAILY_USER_MESSAGE_LIMIT": "0"})
        assert cfg.DAILY_USER_MESSAGE_LIMIT == 0

    def test_admin_id_strips_whitespace(self):
        cfg = reload_config({"ADMIN_ID": " 123456 "})
        assert cfg.ADMIN_ID == 123456

    def test_admin_id_empty_defaults_to_none(self):
        assert reload_config({}).ADMIN_ID is None
        assert reload_config({"ADMIN_ID": "   "}).ADMIN_ID is None

    @pytest.mark.parametrize("invalid_val", ["abc", "12.34", "admin_user"])
    def test_admin_id_non_integer_raises(self, invalid_val):
        with pytest.raises(ValueError, match="ADMIN_ID must be an integer"):
            reload_config({"ADMIN_ID": invalid_val})

    def test_admin_ids_merges_with_admin_id_and_deduplicates(self):
        cfg = reload_config({"ADMIN_ID": "111", "ADMIN_IDS": "222, 111, 333"})
        assert cfg.ADMIN_ID == 111
        assert cfg.ADMIN_IDS == (111, 222, 333)
        assert cfg.is_admin_user(111) is True
        assert cfg.is_admin_user(222) is True
        assert cfg.is_admin_user(333) is True
        assert cfg.is_admin_user(444) is False

    def test_admin_ids_without_admin_id_sets_primary(self):
        cfg = reload_config({"ADMIN_IDS": "6564579842, 777"})
        assert cfg.ADMIN_ID == 6564579842
        assert cfg.ADMIN_IDS == (6564579842, 777)

    def test_admin_ids_invalid_value_raises(self):
        with pytest.raises(ValueError, match="ADMIN_IDS must contain integers"):
            reload_config({"ADMIN_ID": "111", "ADMIN_IDS": "222, nope"})

    def test_empty_numeric_env_falls_back_to_default(self):
        cfg = reload_config({"DAILY_USER_MESSAGE_LIMIT": "   "})
        assert cfg.DAILY_USER_MESSAGE_LIMIT == 30

    def test_non_integer_numeric_env_raises_descriptive_error(self):
        with pytest.raises(ValueError, match="DAILY_USER_MESSAGE_LIMIT must be an integer"):
            reload_config({"DAILY_USER_MESSAGE_LIMIT": "abc"})

    def test_empty_gemini_models_list_raises(self):
        with pytest.raises(ValueError, match="GEMINI_MODELS"):
            reload_config({"GEMINI_MODELS": " , , "})

    def test_custom_gemini_timeout_sec(self):
        cfg = reload_config({"GEMINI_TIMEOUT_SEC": "8.5"})
        assert cfg.GEMINI_TIMEOUT_SEC == 8.5

    def test_empty_gemini_timeout_sec_falls_back_to_default(self):
        cfg = reload_config({"GEMINI_TIMEOUT_SEC": "   "})
        assert cfg.GEMINI_TIMEOUT_SEC == 12.0

    @pytest.mark.parametrize("invalid_val", ["0", "-3.5", "nan", "inf"])
    def test_invalid_gemini_timeout_sec_value_raises(self, invalid_val):
        with pytest.raises(ValueError, match="GEMINI_TIMEOUT_SEC"):
            reload_config({"GEMINI_TIMEOUT_SEC": invalid_val})

    def test_non_numeric_gemini_timeout_sec_raises(self):
        with pytest.raises(ValueError, match="GEMINI_TIMEOUT_SEC must be a number"):
            reload_config({"GEMINI_TIMEOUT_SEC": "fast"})

    def test_google_sheet_id_defaults_to_none(self):
        cfg = reload_config({})
        assert cfg.GOOGLE_SHEET_ID is None
        assert cfg.GOOGLE_SHEET_NAME == "Leads"

    def test_google_sheet_id_whitespace_falls_back_to_none(self):
        cfg = reload_config({"GOOGLE_SHEET_ID": "   "})
        assert cfg.GOOGLE_SHEET_ID is None

    def test_google_sheet_id_strips_value(self):
        cfg = reload_config({"GOOGLE_SHEET_ID": " 1abcXYZ_sheet_id "})
        assert cfg.GOOGLE_SHEET_ID == "1abcXYZ_sheet_id"
        # Reset module-level config so subsequent test modules see the default None.
        reload_config({})
