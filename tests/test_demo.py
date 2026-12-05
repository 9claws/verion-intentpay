import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from intentpay.agent import LlmAdapter
from intentpay.api import create_app
from intentpay.demo import COOKIE
from intentpay.models import DomainError
from intentpay.settings import Settings, ShopAccess

CRITERIA = {
    "budget_minor": 2500000, "needs": [
        {"role": "microphone", "quantity": 2},
        {"role": "interface", "quantity": 1, "min_capacity": 2},
        {"role": "headphones", "quantity": 2},
    ],
}
BASE = "/v1/stores/studio"


class PublicDemoTest(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_session_and_payment_quotas(self):
        from intentpay.demo import Demo
        from intentpay.store import Store

        with tempfile.TemporaryDirectory() as folder, patch("intentpay.demo.time", return_value=1_800_000_000):
            store = Store(Path(folder) / "db")
            demo = Demo(store, payment_limit=50)
            session = demo.resolve(demo.open(None, "127.0.0.1"))
            self.assertIsNotNone(session)
            for _ in range(8):
                demo.request(session, "127.0.0.1", chat=True)
            restarted = Demo(store, payment_limit=50)
            with self.assertRaisesRegex(DomainError, "demo_chat_session_limit"):
                restarted.request(session, "127.0.0.1", chat=True)
            restarted.request(session, "127.0.0.1")
            with store.transaction(write=True) as db:
                db.execute("UPDATE demo_limits SET hits=80 WHERE scope='chat-global'")
                restarted.charge_payment(db, session, 2450000)
            with self.assertRaisesRegex(DomainError, "demo_chat_daily_limit"):
                restarted.request("different-session", "127.0.0.1", chat=True)
            restarted.request("different-session", "127.0.0.1")
            with self.assertRaisesRegex(DomainError, "demo_payment_session_limit"):
                with store.transaction(write=True) as db:
                    restarted.charge_payment(db, session, 2450000)
            with self.assertRaisesRegex(DomainError, "demo_payment_disabled"):
                with store.transaction(write=True) as db:
                    restarted.charge_payment(db, "over-amount", 2500001)
            for index in range(49):
                with store.transaction(write=True) as db:
                    restarted.charge_payment(db, f"separate-session-{index}", 2500000)
            with self.assertRaisesRegex(DomainError, "demo_payment_daily_limit"):
                with store.transaction(write=True) as db:
                    restarted.charge_payment(db, "session-51", 2450000)

    async def test_jury_path_and_session_store_isolation(self):
        def call(id_, name, args):
            return {"id": id_, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}

        model_responses = [
            ({"tool_calls": [
                call("one", "search_catalog", {"query": "микрофон"}),
                call("two", "check_availability", {"sku": "mic-1", "quantity": 2}),
            ]}, {"prompt_tokens": 70, "completion_tokens": 20}, None),
            ({"tool_calls": [call("three", "calculate_offer", CRITERIA | {"purpose": "original"})]},
             {"prompt_tokens": 90, "completion_tokens": 20}, None),
            ({"tool_calls": [call("four", "select_offer", {"quote_id": 3, "budget_source": "25 000 ₽"})]},
             {"prompt_tokens": 100, "completion_tokens": 5}, None),
        ]
        secret = "local-synthetic-provider-key"
        with tempfile.TemporaryDirectory() as folder:
            config = Settings(Path(folder) / "db", {}, LlmAdapter("http://127.0.0.1/v1", "test", secret),
                              demo_enabled=True)
            app = create_app(config)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://test"
            ) as first, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as second:
                self.assertEqual((await first.get(BASE + "/catalog")).status_code, 401)
                boot = await first.get("/v1/workspace")
                self.assertEqual([x["id"] for x in boot.json()["stores"]], ["studio", "brew"])
                self.assertIn("HttpOnly", boot.headers["set-cookie"])
                self.assertIn("Secure", boot.headers["set-cookie"])
                self.assertNotIn(secret, boot.text)
                self.assertEqual((await second.get("/v1/workspace")).status_code, 200)
                self.assertNotEqual(first.cookies[COOKIE], second.cookies[COOKIE])
                with patch.object(LlmAdapter, "complete", side_effect=model_responses):
                    chat = await first.post(BASE + "/chat", json={
                        "message": "Два микрофона, две пары наушников и аудиоинтерфейс на два входа. Бюджет 25 000 ₽.",
                    })
                self.assertEqual(chat.status_code, 200, chat.text)
                quote = chat.json()["offer"]
                self.assertEqual((quote["state"], quote["amount_minor"]), ("over_budget", 2750000))
                self.assertIn({"sku": "interface-1", "name": "Аудиоинтерфейс с одним входом XLR",
                               "reason": "capacity"}, quote["excluded"])
                self.assertEqual([step["round"] for step in chat.json()["tool_calls"]], [1, 1, 2, 3])
                self.assertEqual(chat.json()["tool_calls"][1]["result"]["available"], True)

                save = await first.post(BASE + "/intents", json={"consent": True, "criteria": quote["criteria"]})
                self.assertEqual(save.status_code, 201)
                item = BASE + "/intents/" + save.json()["id"]
                self.assertEqual((await second.get(item)).status_code, 404)
                self.assertEqual((await first.get(item.replace("studio", "brew"))).status_code, 404)
                first_overview = (await first.get(BASE + "/overview")).json()
                self.assertEqual((first_overview["tracked"], first_overview["potential_minor"]), (1, 2750000))
                self.assertEqual((await second.get(BASE + "/overview")).json()["tracked"], 0)
                self.assertEqual((await first.post(BASE + "/demo-reprice", headers={
                    "Origin": "https://another.invalid",
                })).status_code, 403)
                self.assertTrue((await first.post(BASE + "/demo-reprice")).json()["changed"])
                self.assertFalse((await first.post(BASE + "/demo-reprice")).json()["changed"])
                current = (await first.get(item)).json()["offer"]
                self.assertEqual((current["state"], current["amount_minor"], current["version"]),
                                 ("ready", 2450000, 2))
                self.assertEqual((await first.get(item)).json()["previous_amount_minor"], 2750000)
                overview = (await first.get(BASE + "/overview")).json()
                self.assertEqual((overview["recovered"], overview["potential_minor"]), (1, 2450000))
                stale = await first.post(item + "/confirm", json={"confirmed": True, "offer_version": 1})
                self.assertEqual(stale.status_code, 409)
                confirmations = await asyncio.gather(*[
                    first.post(item + "/confirm", json={"confirmed": True, "offer_version": 2})
                    for _ in range(3)
                ])
                self.assertEqual({reply.status_code for reply in confirmations}, {200})
                order_ids = {reply.json()["id"] for reply in confirmations}
                self.assertEqual(len(order_ids), 1)
                order_path = BASE + "/orders/" + order_ids.pop()
                self.assertEqual((await first.post(order_path + "/pay")).json()["error"], "demo_payment_disabled")
                self.assertEqual((await first.get(order_path)).json()["state"], "confirmed")
                self.assertEqual((await second.get(order_path)).status_code, 404)
                self.assertEqual((await second.get(BASE + "/orders")).json(), [])
                self.assertEqual((await first.get(BASE + "/orders")).json()[0]["amount_minor"], 2450000)
                overview = (await first.get(BASE + "/overview")).json()
                self.assertEqual((overview["confirmed"], overview["paid"]), (1, 0))
                catalogue = (await second.get(BASE + "/catalog")).json()
                self.assertEqual(next(p["unit_price_minor"] for p in catalogue if p["sku"] == "interface-2"), 950000)
                denied = await first.put(BASE + "/catalog/interface-2", json=catalogue[-1] | {})
                self.assertEqual(denied.status_code, 403)
                self.assertTrue((await first.get("/v1/stores/brew/catalog")).json())
                with patch.object(LlmAdapter, "complete", side_effect=DomainError("llm_unavailable", 502)):
                    failure = await first.post(BASE + "/chat", json={"message": "Сценарий сбоя"})
                self.assertEqual(failure.status_code, 502)
                self.assertEqual(failure.json(), {"error": "llm_unavailable"})

    async def test_private_provisioning_by_configuration(self):
        access = ShopAccess(name="Новый магазин", admin=SecretStr("owner-demo-key"),
                            buyers={"buyer": SecretStr("buyer-demo-key")})
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Settings(Path(folder) / "db", {"custom-shop": access}, demo_enabled=True))
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://test"
            ) as client:
                admin = {"Authorization": "Bearer owner-demo-key"}
                buyer = {"Authorization": "Bearer buyer-demo-key"}
                workspace = (await client.get("/v1/workspace", headers=admin)).json()
                self.assertEqual(workspace["stores"][0]["role"], "admin")
                self.assertEqual(workspace["stores"][0]["name"], "Новый магазин")
                base = "/v1/stores/custom-shop"
                product = {"name": "Пробный товар", "role": "part", "family": "demo",
                           "capacity": 1, "unit_price_minor": 100000, "stock": 2}
                self.assertEqual((await client.put(base + "/catalog/part", headers=admin, json=product)).status_code, 200)
                self.assertEqual(len((await client.get(base + "/catalog", headers=buyer)).json()), 1)
                self.assertEqual((await client.get(base + "/catalog")).status_code, 401)

                for index in range(21):
                    item = product | {"name": f"Позиция {index:02}"}
                    response = await client.put(f"{base}/catalog/part-{index:02}", headers=admin, json=item)
                    self.assertEqual(response.status_code, 200)
                response = await client.get(base + "/catalog?limit=20&offset=20", headers=admin)
                self.assertEqual([item["sku"] for item in response.json()], ["part-19", "part-20"])
                response = await client.get(base + "/catalog?query=Позиция+20&limit=1", headers=admin)
                self.assertEqual([item["sku"] for item in response.json()], ["part-20"])
                self.assertEqual((await client.get(base + "/catalog?limit=51", headers=admin)).status_code, 422)
                self.assertEqual((await client.get("/v1/stores/studio/catalog?offset=20",
                                                   headers=admin)).status_code, 401)
