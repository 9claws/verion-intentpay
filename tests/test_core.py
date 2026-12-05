import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from mcp.types import CallToolResult
from pydantic import ValidationError

from intentpay.agent import Agent, LlmAdapter
from intentpay.models import ConfirmOffer, Criteria, DomainError, ProductInput, SaveIntent
from intentpay.payments import PaymentStatus, TransactionGuard
from intentpay.reconcile import mark_interrupted
from intentpay.store import Store

BUYER = "buyer-1"
CRITERIA = Criteria(
    budget_minor=2_500_000,
    needs=[
        {"role": "microphone", "quantity": 2},
        {"role": "interface", "quantity": 1, "min_capacity": 2},
        {"role": "headphones", "quantity": 2},
    ],
)


class CoreTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "store.sqlite3")
        self.store.seed_demo()
        self.guard = TransactionGuard(self.store)

    def update_interface(self, price=650_000, stock=5):
        original = self.store.search("studio", "interface-2")[0]
        self.store.put_product("studio", original.pop("sku"), ProductInput.model_validate(
            original | {"unit_price_minor": price, "stock": stock}
        ))

    def ready_order(self):
        saved = self.store.save_intent("studio", BUYER, CRITERIA)
        self.update_interface()
        current = self.store.get_intent("studio", BUYER, saved["id"])
        return self.guard.confirm("studio", BUYER, saved["id"], current["offer"]["version"])

    def test_podcast_offer_changes_when_catalog_changes(self):
        intent = self.store.save_intent("studio", BUYER, CRITERIA)
        self.assertEqual((intent["state"], intent["offer"]["amount_minor"]), ("over_budget", 2_750_000))
        self.update_interface()
        self.store.seed_demo()
        fresh = self.store.get_intent("studio", BUYER, intent["id"])
        self.assertEqual((fresh["state"], fresh["offer"]["version"], fresh["offer"]["amount_minor"]),
                         ("ready", 2, 2_450_000))
        self.assertEqual({line["sku"] for line in fresh["offer"]["lines"]},
                         {"interface-2", "mic-1", "headphones-1"})
        self.assertEqual(self.store.events("studio", BUYER)[-1]["kind"], "intent_assessed")
        self.update_interface(stock=0)
        self.assertEqual(self.store.get_intent("studio", BUYER, intent["id"])["state"], "unavailable")

    def test_store_and_buyer_isolation(self):
        self.assertNotEqual(self.store.search("studio", "mic-1")[0]["name"],
                            self.store.search("brew", "mic-1")[0]["name"])
        brew = self.store.save_intent("brew", BUYER, CRITERIA)
        studio_order = self.ready_order()
        self.assertEqual(self.store.get_intent("brew", BUYER, brew["id"])["offer"]["version"], 1)
        for shop, buyer in (("brew", BUYER), ("studio", "other")):
            with self.assertRaisesRegex(DomainError, "order_not_found"):
                self.guard.get(shop, buyer, studio_order["id"])
            with self.assertRaisesRegex(DomainError, "intent_not_found"):
                self.store.get_intent(shop, buyer, studio_order["intent_id"])
        self.assertEqual(self.store.events("studio", "other"), [])

    def test_require_exact_boolean_for_consent_and_confirmation(self):
        for value in (False, 1, "true", None):
            with self.assertRaises(ValidationError):
                SaveIntent(criteria=CRITERIA, consent=value)
            with self.assertRaises(ValidationError):
                ConfirmOffer(offer_version=1, confirmed=value)

    def test_stale_offer_rejected_after_price_change(self):
        order = self.ready_order()
        self.update_interface(price=670_000)
        with self.assertRaisesRegex(DomainError, "offer_version_changed"):
            self.guard.claim("studio", BUYER, order["id"])
        with self.assertRaisesRegex(DomainError, "offer_version_changed"):
            self.guard.confirm("studio", BUYER, order["intent_id"], order["offer_version"])
        current = self.store.get_intent("studio", BUYER, order["intent_id"])
        confirmed = self.guard.confirm("studio", BUYER, order["intent_id"], current["offer"]["version"])
        self.assertEqual(confirmed["amount_minor"], 2_470_000)

    def test_concurrent_confirmation_and_dispatch(self):
        order = self.ready_order()
        with ThreadPoolExecutor(max_workers=4) as pool:
            same_order = list(pool.map(lambda _: self.guard.confirm(
                "studio", BUYER, order["intent_id"], order["offer_version"]
            )["id"], range(4)))
            claims = list(pool.map(lambda _: self.guard.claim("studio", BUYER, order["id"])[1], range(4)))
        self.assertEqual(set(same_order), {order["id"]})
        self.assertEqual(sum(claims), 1)
        self.assertFalse(self.store.availability("studio", "mic-1", 9)["available"])

    def test_unknown_attempt_is_only_dispatched_once(self):
        class TimedOutAdapter:
            calls = 0

            async def create(self, order_id, amount_minor, *, lines):
                self.calls += 1
                raise TimeoutError("sensitive exception text")

        order = self.ready_order()
        adapter = TimedOutAdapter()

        async def run():
            first = await self.guard.start("studio", BUYER, order["id"], adapter)
            second = await self.guard.start("studio", BUYER, order["id"], adapter)
            self.assertEqual((first["state"], second["state"], adapter.calls), ("unknown", "unknown", 1))
            with self.assertRaisesRegex(DomainError, "provider_id_unavailable"):
                await self.guard.refresh("studio", BUYER, order["id"], adapter)

        with self.assertLogs("intentpay.payments", level="WARNING") as logged:
            asyncio.run(run())
        self.assertNotIn("sensitive exception text", " ".join(logged.output))
        unknown = next(event for event in self.store.events("studio", BUYER)
                       if event["kind"] == "payment_unknown")
        self.assertEqual(unknown["detail"]["code"], "timeout")
        self.assertEqual(unknown["detail"]["stage"], "create")

    def test_catalog_stock_change_reevaluates_other_intents(self):
        first = self.ready_order()
        self.update_interface(stock=1)
        second = self.store.save_intent("studio", "buyer-2", CRITERIA)
        self.assertEqual(second["state"], "ready")
        self.assertTrue(self.guard.claim("studio", BUYER, first["id"])[1])
        self.assertEqual(self.store.get_intent("studio", "buyer-2", second["id"])["state"], "unavailable")

    def test_project_terminal_paid_domain_state_once(self):
        order = self.ready_order()
        self.guard.claim("studio", BUYER, order["id"])
        provider_id = "00000000-0000-0000-0000-000000000001"
        paid = self.guard.record("studio", BUYER, order["id"], PaymentStatus(provider_id, "succeeded", None))
        self.assertEqual(paid["state"], "paid")
        self.assertEqual(self.store.get_intent("studio", BUYER, order["intent_id"])["state"], "converted")
        self.guard.record("studio", BUYER, order["id"], PaymentStatus(provider_id, "pending", None))
        self.assertEqual(self.guard.get("studio", BUYER, order["id"])["state"], "paid")

    def test_cancel_releases_reserved_stock_once(self):
        order = self.ready_order()
        self.guard.claim("studio", BUYER, order["id"])
        status = PaymentStatus("00000000-0000-0000-0000-000000000001", "canceled", None)
        for _ in range(2):
            self.guard.record("studio", BUYER, order["id"], status)
        self.assertTrue(self.store.availability("studio", "mic-1", 10)["available"])
        self.assertFalse(self.store.availability("studio", "mic-1", 11)["available"])

    def test_payment_response_rejects_mismatched_amount(self):
        invalid = CallToolResult(content=[], structuredContent={
            "id": "00000000-0000-0000-0000-000000000001",
            "status": "succeeded", "amount": {"currency": "RUB", "value": "1.00"},
        })
        with self.assertRaisesRegex(ValueError, "amount differs"):
            PaymentStatus.from_mcp(invalid, 2_450_000)

    def test_agent_tools_require_consent_and_respecify_exact_quote(self):
        async def one_run(allow_save):
            def call(name, arguments):
                return {"id": name, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)}}

            class ScriptedModel:
                api_key = "synthetic-llm-secret"
                round = 0

                async def complete(self, client, messages, tools, forbidden_values, *, max_tokens=1024):
                    self.round += 1
                    advertised = {t["function"]["name"] for t in tools}
                    self_test.assertNotIn("save_intent", advertised)
                    self_test.assertNotIn("create_payment", advertised)
                    self_test.assertNotIn(self.api_key, json.dumps(messages))
                    if self.round == 1:
                        return {"tool_calls": [
                            call("search_catalog", {"query": "микрофон", "max_price": 10000}),
                            call("calculate_offer", CRITERIA.model_dump() | {"purpose": "original"}),
                        ]}, {"prompt_tokens": 10, "completion_tokens": 5}, None
                    if self.round == 2:
                        choices = {"quote_id": 2, "budget_source": "25 000 ₽"}
                        return {"tool_calls": [call("select_offer", choices)]}, {}, None
                    return {"content": "ready"}, {}, None

            self_test = self
            agent = Agent(self.store, ScriptedModel())
            return await agent.run("studio", BUYER, "Два микрофона и две пары наушников для подкаста. Бюджет 25 000 ₽.",
                                   allow_save=allow_save)

        without_consent = asyncio.run(one_run(False))
        self.assertIsNone(without_consent["saved_intent"])
        self.assertEqual(self.store.list_intents("studio", BUYER), [])
        with_consent = asyncio.run(one_run(True))
        self.assertEqual(with_consent["saved_intent"]["state"], "over_budget")
        self.assertEqual(with_consent["offer"]["amount_minor"], 2_750_000)
        self.assertEqual(with_consent["usage"]["prompt_tokens"], 10)

    def test_llm_adapter_blocks_secret_in_payload(self):
        adapter = LlmAdapter("http://127.0.0.1:8001/v1", "dev-model", "test-token-secret")
        with patch("httpx.AsyncClient.post") as post:
            with self.assertRaisesRegex(DomainError, "secret_in_agent_context"):
                asyncio.run(adapter.complete(None, [{"content": "test-token-secret"}], [],
                                             (adapter.api_key,)))
            post.assert_not_called()

    def test_llm_payload_limit_counts_encoded_text_without_sending(self):
        adapter = LlmAdapter("http://127.0.0.1:8001/v1", "dev-model", "test-token-secret")
        with patch("httpx.AsyncClient.post") as post:
            with self.assertRaisesRegex(DomainError, "llm_context_limit"):
                asyncio.run(adapter.complete(None, [{"content": "я" * 25000}], [], ()))
            post.assert_not_called()

    def test_interrupted_dispatch_can_only_be_blocked_not_resent(self):
        order = self.ready_order()
        self.assertTrue(self.guard.claim("studio", BUYER, order["id"])[1])
        with self.assertRaisesRegex(ValueError, "five minutes"):
            mark_interrupted(self.store.path, order["id"])
        with self.store.transaction(write=True) as db:
            db.execute("UPDATE events SET created_at='2000-01-01T00:00:00Z' WHERE kind='payment_dispatching'")
        self.assertEqual(mark_interrupted(self.store.path, order["id"])["state"], "unknown")
        self.assertEqual(mark_interrupted(self.store.path, order["id"])["state"], "unknown")
        self.assertFalse(self.guard.claim("studio", BUYER, order["id"])[1])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='payment_unknown'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT stock FROM products WHERE store_id='studio' AND sku='mic-1'").fetchone()[0], 8)


if __name__ == "__main__":
    unittest.main()
