import json
import os
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent, Tool

from deploy.smoke import smoke_client
from intentpay.payments import McpPayments, PaymentFailure, PaymentStatus, ReceiptSettings
from intentpay.reconcile import reconcile

PAYMENT_ID = "00000000-0000-0000-0000-000000000001"
ORDER = "10000000-0000-0000-0000-000000000001"
DATA = {"id": PAYMENT_ID, "status": "pending", "amount": {"currency": "RUB", "value": "24500.00"},
        "confirmation_url": "https://yookassa.ru/checkout"}
LINES = [
    {"name": "Микрофон", "quantity": 2, "unit_price_minor": 850000},
    {"name": "Интерфейс", "quantity": 1, "unit_price_minor": 750000},
]


def text(payload):
    return TextContent(type="text", text=payload)


class PaymentMcpTest(unittest.IsolatedAsyncioTestCase):
    def test_wire_result_encodings_and_errors(self):
        for result in (
            CallToolResult(content=[], structuredContent=DATA),
            CallToolResult(content=[text(json.dumps(DATA))]),
            CallToolResult(content=[text("Payment object"), text("```json\n" + json.dumps(DATA) + "\n```")]),
        ):
            self.assertEqual(PaymentStatus.from_mcp(result, 2450000).id, PAYMENT_ID)
        result = CallToolResult(isError=True, structuredContent=DATA, content=[
            text('receipt.customer includes a private-marker credential'),
        ])
        with self.assertRaises(PaymentFailure) as failed:
            PaymentStatus.from_mcp(result, 2450000)
        self.assertEqual(failed.exception.stage, "tool_result")
        self.assertIn("receipt", str(failed.exception))
        self.assertNotIn("private-marker", str(failed.exception))
        with self.assertRaisesRegex(PaymentFailure, "unambiguous"):
            PaymentStatus.from_mcp(CallToolResult(content=[text(json.dumps(DATA))] * 2), 2450000)
        with self.assertRaisesRegex(ValueError, "identifier"):
            PaymentStatus.from_mcp(CallToolResult(content=[], structuredContent=DATA), 2450000,
                                   expected_id=ORDER)
        with self.assertRaisesRegex(ValueError, "confirmation URL"):
            PaymentStatus.from_mcp(CallToolResult(content=[], structuredContent=DATA | {
                "confirmation_url": "https://trusted.example\\@other.example/",
            }), 2450000)

    async def test_receipt_uses_unit_price_and_exactly_one_dispatch(self):
        receipt = ReceiptSettings(customer_email="buyer@example.invalid", tax_system_code=1, vat_code=1,
                                  measure="piece", payment_mode="full_payment", payment_subject="commodity")
        captured = []
        tool = Tool(name="create_payment", inputSchema={"type": "object", "required": ["amount", "receipt"]})

        class Session:
            async def initialize(self):
                pass

            async def list_tools(self, **kwargs):
                from mcp.types import ListToolsResult
                return ListToolsResult(tools=[tool])

            async def send_request(self, request, result_type):
                captured.append(request.root.params.arguments)
                return CallToolResult(isError=True, structuredContent={
                    "type": "error", "code": "invalid_request", "parameter": "receipt",
                    "description": "private-marker",
                }, content=[])

        @asynccontextmanager
        async def open_session(token):
            yield Session()

        with patch("intentpay.payments.connect", open_session):
            with self.assertRaises(PaymentFailure) as failed:
                await McpPayments("synthetic-token", receipt).create(ORDER, 2450000, lines=LINES)
        self.assertEqual(failed.exception.code, "invalid_request")
        self.assertNotIn("private-marker", str(failed.exception))
        self.assertEqual(len(captured), 1)
        payload = captured[0]
        self.assertEqual(payload["amount"]["value"], "24500.00")
        self.assertEqual(payload["receipt"]["items"][0]["amount"]["value"], "8500.00")
        self.assertEqual(payload["receipt"]["items"][0]["quantity"], 2)
        with self.assertRaisesRegex(PaymentFailure, "Receipt total"):
            receipt.build(LINES, 100)

    async def test_reconciliation_sends_only_read_calls(self):
        names = []

        class Session:
            async def initialize(self):
                pass

        @asynccontextmanager
        async def open_session(token):
            yield Session()

        async def list_stub(session):
            return {}

        async def call_stub(session, tools, name, args):
            names.append((name, args))
            if name == "get_payments":
                data = {"items": [{"description": "Another order", "id": ORDER},
                                  {"description": f"IntentPay test order {ORDER}", "id": PAYMENT_ID}]}
            else:
                data = DATA
            return CallToolResult(content=[], structuredContent=data)

        order = {"id": ORDER, "state": "unknown", "amount_minor": 2450000, "provider_id": None,
                 "dispatch": datetime(2026, 12, 5, 11, 22, tzinfo=UTC)}
        with patch("intentpay.reconcile.connect", open_session), patch("intentpay.reconcile.list_tools", list_stub), \
                patch("intentpay.reconcile.call_read_tool", call_stub):
            result = await reconcile(order, "synthetic-token")
        self.assertEqual([name for name, _ in names], ["get_payments", "get_payment"])
        self.assertEqual(result["payments"][0]["payment_id"], PAYMENT_ID)
        self.assertNotIn(DATA["confirmation_url"], json.dumps(result))

    def test_loopback_smoke_bypasses_proxy(self):
        with patch.dict(os.environ, {"http_proxy": "http://proxy.invalid:8080"}, clear=True):
            for url in ("http://127.0.0.1:8001", "http://localhost:8001", "http://[::1]:8001"):
                self.assertFalse(any(getattr(h, "proxies", {}) for h in smoke_client(url).handlers))
            self.assertTrue(any(getattr(h, "proxies", {}) for h in smoke_client("http://public.invalid").handlers))
