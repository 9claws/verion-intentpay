import json
import os
import unittest
from unittest.mock import patch

from intentpay.models import DomainError
from intentpay.settings import ConfigurationError, Settings
from yookassa_mcp import ENDPOINT

ACCESS = json.dumps({"studio": {"admin": "a" * 24, "buyers": {"demo": "b" * 24}}})


class SettingsTest(unittest.TestCase):
    def test_missing_and_partial_settings_name_the_variables(self):
        with patch.dict(os.environ, {"LLM_MODEL": "demo"}, clear=True):
            with self.assertRaises(ConfigurationError) as caught:
                Settings.from_env()
        message = str(caught.exception)
        for key in ("INTENTPAY_ACCESS_JSON", "LLM_BASE_URL", "LLM_API_KEY"):
            self.assertIn(f"{key}: required", message)

    def test_invalid_settings_do_not_expose_values(self):
        marker = "sensitive-marker"
        env = {
            "INTENTPAY_ACCESS_JSON": json.dumps({marker: {"admin": {marker: marker}}}),
            "LLM_BASE_URL": f"https://{marker}@example.invalid/v1",
            "LLM_MODEL": "demo",
            "LLM_API_KEY": f"invalid {marker}",
            "INTENTPAY_ENABLE_PAYMENTS": marker,
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ConfigurationError) as caught:
                Settings.from_env()
        message = str(caught.exception)
        for key in ("INTENTPAY_ACCESS_JSON", "LLM_BASE_URL", "LLM_API_KEY", "INTENTPAY_ENABLE_PAYMENTS"):
            self.assertIn(f"{key}:", message)
        self.assertNotIn(marker, message)

    def test_demo_ignores_unbound_yookassa_credentials(self):
        env = {
            "INTENTPAY_ACCESS_JSON": ACCESS,
            "YOOKASSA_MCP_TOKEN": "synthetic-bearer",
            "YOOKASSA_MCP_URL": "https://example.invalid",
        }
        with patch.dict(os.environ, env, clear=True):
            config = Settings.from_env()
        self.assertFalse(config.payments_enabled)
        self.assertIsNone(config.llm)
        with self.assertRaisesRegex(DomainError, "payments_not_configured_for_store"):
            config.payment_for("studio", write=True)

    def test_payment_write_requires_complete_binding(self):
        env = {"INTENTPAY_ACCESS_JSON": ACCESS, "INTENTPAY_ENABLE_PAYMENTS": "1"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ConfigurationError) as caught:
                Settings.from_env()
        for key in ("INTENTPAY_PAYMENT_STORE", "INTENTPAY_TEST_SHOP_ID",
                    "YOOKASSA_SHOP_ID", "YOOKASSA_MCP_URL", "YOOKASSA_MCP_TOKEN"):
            self.assertIn(f"{key}:", str(caught.exception))

    def test_read_only_binding_does_not_enable_writes(self):
        env = {
            "INTENTPAY_ACCESS_JSON": ACCESS, "INTENTPAY_PAYMENT_STORE": "studio",
            "INTENTPAY_TEST_SHOP_ID": "demo-id", "YOOKASSA_SHOP_ID": "demo-id",
            "YOOKASSA_MCP_URL": ENDPOINT, "YOOKASSA_MCP_TOKEN": "synthetic-bearer",
        }
        with patch.dict(os.environ, env, clear=True):
            config = Settings.from_env()
        self.assertIsNotNone(config.payment_for("studio", write=False))
        with self.assertRaisesRegex(DomainError, "live_payment_disabled"):
            config.payment_for("studio", write=True)
