import os
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, SecretStr, TypeAdapter, ValidationError

from yookassa_mcp import BEARER_TOKEN, ENDPOINT

from .agent import LlmAdapter
from .models import DomainError, Identifier, Input
from .payments import McpPayments, ReceiptSettings


class ShopAccess(Input):
    admin: SecretStr
    buyers: dict[Identifier, SecretStr] = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)


class ConfigurationError(ValueError):
    """Startup diagnostics containing parameter names and fixed hints only."""


@dataclass(frozen=True)
class Settings:
    database: Path
    access: dict[str, ShopAccess] = field(repr=False)
    llm: LlmAdapter | None = None
    payment_store: str | None = None
    payment_adapter: McpPayments | None = field(default=None, repr=False)
    payments_enabled: bool = False
    demo_enabled: bool = False
    demo_payment_limit: int = 0

    @classmethod
    def from_env(cls):
        problems = []
        demo_flag = os.getenv("INTENTPAY_PUBLIC_DEMO", "0")
        access_json = os.getenv("INTENTPAY_ACCESS_JSON", "")
        access = {}
        if not access_json.strip():
            if demo_flag != "1":
                problems.append("INTENTPAY_ACCESS_JSON: required")
        else:
            try:
                access = TypeAdapter(dict[Identifier, ShopAccess]).validate_json(access_json)
            except ValidationError:
                problems.append("INTENTPAY_ACCESS_JSON: expected a JSON object with admin and buyers per store")
            else:
                if any(store.startswith("demo-") for store in access):
                    problems.append("INTENTPAY_ACCESS_JSON: store prefix demo- is reserved")
                if not access and demo_flag != "1":
                    problems.append("INTENTPAY_ACCESS_JSON: configure at least one store")
        tokens = [secret.get_secret_value() for shop in access.values()
                  for secret in (shop.admin, *shop.buyers.values())]
        if any(not (24 <= len(token) <= 512 and token.isascii() and token.isalnum()) for token in tokens):
            problems.append("INTENTPAY_ACCESS_JSON: tokens must be 24–512 ASCII letters or digits")
        if len(tokens) != len(set(tokens)):
            problems.append("INTENTPAY_ACCESS_JSON: tokens must be unique across principals and stores")

        llm_keys = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")
        base_url, _, api_key = llm_values = tuple(os.getenv(key, "") for key in llm_keys)
        if any(llm_values):
            for key, value in zip(llm_keys, llm_values):
                if not value.strip():
                    problems.append(f"{key}: required when LLM is configured")
            if base_url.strip() and not LlmAdapter.valid_base_url(base_url):
                problems.append("LLM_BASE_URL: expected HTTPS or loopback HTTP without credentials, query or fragment")
            if api_key.strip() and any(not 33 <= ord(char) <= 126 for char in api_key):
                problems.append("LLM_API_KEY: expected printable ASCII without whitespace")

        payment_store = os.getenv("INTENTPAY_PAYMENT_STORE") or None
        payment_flag = os.getenv("INTENTPAY_ENABLE_PAYMENTS", "")
        if payment_flag not in ("", "0", "1"):
            problems.append("INTENTPAY_ENABLE_PAYMENTS: expected 0 or 1")
        enabled = payment_flag == "1"
        shop_id = os.getenv("YOOKASSA_SHOP_ID", "")
        test_shop_id = os.getenv("INTENTPAY_TEST_SHOP_ID", "")
        url = os.getenv("YOOKASSA_MCP_URL", "")
        token = os.getenv("YOOKASSA_MCP_TOKEN", "")
        receipt_json = os.getenv("INTENTPAY_RECEIPT_JSON", "")
        receipt = None
        if receipt_json:
            try:
                receipt = ReceiptSettings.model_validate_json(receipt_json)
            except ValidationError:
                problems.append("INTENTPAY_RECEIPT_JSON: invalid receipt configuration")
        if payment_store is not None or enabled:
            for key, value in (
                ("INTENTPAY_PAYMENT_STORE", payment_store), ("YOOKASSA_SHOP_ID", shop_id),
                ("INTENTPAY_TEST_SHOP_ID", test_shop_id), ("YOOKASSA_MCP_URL", url),
                ("YOOKASSA_MCP_TOKEN", token),
            ):
                if not value or not value.strip():
                    problems.append(f"{key}: required for a payment store binding")
            if payment_store and payment_store.strip() and payment_store not in access:
                problems.append("INTENTPAY_PAYMENT_STORE: expected a store from INTENTPAY_ACCESS_JSON")
            if shop_id.strip() and test_shop_id.strip() and test_shop_id != shop_id:
                problems.append("INTENTPAY_TEST_SHOP_ID: must match YOOKASSA_SHOP_ID")
            if url.strip() and url != ENDPOINT:
                problems.append("YOOKASSA_MCP_URL: expected the exact contest endpoint")
            if token.strip() and not BEARER_TOKEN.fullmatch(token):
                problems.append("YOOKASSA_MCP_TOKEN: invalid Bearer token format")

        if demo_flag not in ("0", "1"):
            problems.append("INTENTPAY_PUBLIC_DEMO: expected 0 or 1")
        demo_limit = os.getenv("INTENTPAY_DEMO_PAYMENT_LIMIT", "0")
        if demo_limit not in tuple(str(value) for value in range(51)):
            problems.append("INTENTPAY_DEMO_PAYMENT_LIMIT: expected an integer from 0 to 50")
        elif demo_limit != "0" and (demo_flag != "1" or not enabled or payment_store != "studio"):
            problems.append("INTENTPAY_DEMO_PAYMENT_LIMIT: requires public demo and payment writes for studio")

        database = os.getenv("INTENTPAY_DB", "data/intentpay.sqlite3")
        if not database.strip() or "\0" in database:
            problems.append("INTENTPAY_DB: expected a SQLite file path")
        if problems:
            raise ConfigurationError("Invalid IntentPay configuration\n- " + "\n- ".join(problems))

        return cls(
            Path(database), access, LlmAdapter(*llm_values) if any(llm_values) else None,
            payment_store, McpPayments(token, receipt) if payment_store is not None else None, enabled,
            demo_flag == "1", int(demo_limit),
        )

    def secrets_for_agent(self):
        tokens = [secret.get_secret_value() for shop in self.access.values()
                  for secret in (shop.admin, *shop.buyers.values())]
        if self.payment_adapter is not None:
            tokens.append(self.payment_adapter.token)
            if self.payment_adapter.receipt is not None:
                tokens.append(self.payment_adapter.receipt.customer_email)
        else:
            tokens.append(os.getenv("YOOKASSA_MCP_TOKEN", ""))
        return tokens

    def payment_for(self, store_id, *, write):
        if self.payment_store != store_id or self.payment_adapter is None:
            raise DomainError("payments_not_configured_for_store", 503)
        if write and not self.payments_enabled:
            raise DomainError("live_payment_disabled", 403)
        return self.payment_adapter
