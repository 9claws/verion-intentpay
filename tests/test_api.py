import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from intentpay.api import create_app
from intentpay.settings import Settings, ShopAccess


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_body_limit_on_length_and_stream(self):
        from intentpay.body_limit import MAX_BODY

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(Path(directory) / "db", {}))
            async def chunks():
                yield b"x" * MAX_BODY
                yield b"x"

            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                for content in [b"x" * (MAX_BODY + 1), chunks()]:
                    result = await client.post("/v1/stores/studio/chat", content=content)
                    self.assertEqual(result.status_code, 413)
                    self.assertEqual(result.json(), {"error": "request_too_large"})
                self.assertEqual((await client.get("/health")).status_code, 200)

    async def test_api_demo_and_payment_default_off(self):
        def access(prefix):
            return ShopAccess(
                admin=SecretStr(prefix + "-admin-test-token"),
                buyers={"buyer": SecretStr(prefix + "-buyer-test-token")},
            )

        with tempfile.TemporaryDirectory() as directory:
            studio, brew = access("studio"), access("brew")
            config = Settings(Path(directory) / "db", {"studio": studio, "brew": brew})
            app = create_app(config)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                buyer = {"Authorization": f"Bearer {studio.buyers['buyer'].get_secret_value()}"}
                admin = {"Authorization": f"Bearer {studio.admin.get_secret_value()}"}
                brew_buyer = {"Authorization": f"Bearer {brew.buyers['buyer'].get_secret_value()}"}
                studio_path = "/v1/stores/studio"
                self.assertEqual((await client.get("/health")).status_code, 200)
                self.assertEqual((await client.get(studio_path + "/catalog")).status_code, 401)
                self.assertEqual((await client.get(studio_path + "/catalog", headers=brew_buyer)).status_code, 401)
                self.assertEqual((await client.get(
                    studio_path + "/catalog", params={"max_price": 10000, "query": "микрофон"}, headers=buyer,
                )).status_code, 200)
                intent = {
                    "consent": True, "criteria": {"budget_minor": 2500000, "needs": [
                        {"role": "microphone", "quantity": 2},
                        {"role": "interface", "quantity": 1, "min_capacity": 2},
                        {"role": "headphones", "quantity": 2},
                    ]},
                }
                result = await client.post(studio_path + "/intents", json=intent, headers=buyer)
                self.assertEqual(result.status_code, 201)
                data = result.json()
                self.assertEqual(data["state"], "over_budget")
                self.assertEqual((await client.get(
                    "/v1/stores/brew/intents/" + data["id"], headers=brew_buyer,
                )).status_code, 404)
                product = {
                    "name": "Аудиоинтерфейс с двумя входами XLR и двумя выходами для наушников",
                    "role": "interface", "family": "xlr", "capacity": 2, "unit_price_minor": 650000, "stock": 5,
                }
                change_path = studio_path + "/catalog/interface-2"
                self.assertEqual((await client.put(change_path, json=product, headers=buyer)).status_code, 403)
                self.assertEqual((await client.put(change_path, json=product, headers=admin)).json()["reassessed"], 1)
                intent_path = studio_path + "/intents/" + data["id"]
                offer = (await client.get(intent_path, headers=buyer)).json()["offer"]
                self.assertEqual((offer["state"], offer["amount_minor"]), ("ready", 2450000))
                confirm = await client.post(intent_path + "/confirm", json={
                    "confirmed": True, "offer_version": offer["version"],
                }, headers=buyer)
                self.assertEqual(confirm.status_code, 200)
                order_path = studio_path + "/orders/" + confirm.json()["id"]
                self.assertEqual((await client.post(order_path + "/pay", headers=buyer)).status_code, 503)
                self.assertEqual((await client.get(order_path, headers=buyer)).json()["state"], "confirmed")

    async def test_startup_error_names_invalid_setting_without_exposing_its_contents(self):
        secret = "startup-sensitive-marker"
        with patch.dict(os.environ, {"INTENTPAY_ACCESS_JSON": secret}, clear=True):
            app = create_app()
            with self.assertRaisesRegex(RuntimeError, "INTENTPAY_ACCESS_JSON") as caught:
                async with app.router.lifespan_context(app):
                    self.fail("Startup should fail closed")
        self.assertNotIn(secret, str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)
