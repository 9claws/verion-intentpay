import json
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData

from intentpay.mcp_diagnose import diagnose, safe_error
from intentpay.reconcile import reconcile
from yookassa_mcp import ENDPOINT

WHEN = datetime(2026, 12, 5, 11, 22, 29, 405000, tzinfo=UTC)
ORDER = "10000000-0000-0000-0000-000000000001"
PAYMENT = "00000000-0000-0000-0000-000000000001"


class DiagnoseTest(unittest.IsolatedAsyncioTestCase):
    def test_rpc_evidence_does_not_repeat_provider_text(self):
        exc = McpError(ErrorData(code=-32603, message="Internal error for secret@private.invalid", data={
            "errors": [{"parameter": "created_at_lte", "message": "invalid datetime bearer token-secret",
                        "http_status": 400, "code": "invalid_parameter", "secret-key": "pasted-secret"}],
        }))
        output = safe_error("get_payments", exc)
        self.assertEqual(output["code"], "rpc_-32603")
        self.assertEqual(output["rpc_evidence"]["argument_names"], ["created_at_lte"])
        self.assertEqual(output["rpc_evidence"]["http_statuses"], [400])
        for secret in ("secret@private.invalid", "token-secret", "pasted-secret", "secret-key"):
            self.assertNotIn(secret, json.dumps(output))

    async def test_sdk_wire_and_filtered_diagnostic(self):
        requests = []
        reports = []
        factory = httpx.AsyncClient

        def handle(request):
            self.assertEqual(str(request.url), ENDPOINT)
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic-test-token")
            if request.method == "GET":
                return httpx.Response(405)
            if request.method == "DELETE":
                return httpx.Response(204)
            body = json.loads(request.content)
            method = body["method"]
            if method == "initialize":
                result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "local-test", "version": "1"}}
            elif method == "notifications/initialized":
                return httpx.Response(202)
            elif method == "tools/list":
                result = {"tools": [{
                    "name": "get_payments", "inputSchema": {"type": "object", "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "created_at_gte": {"type": "string", "format": "date-time"},
                        "created_at_lte": {"type": "string", "format": "date-time"},
                        "cursor": {"type": "string"},
                    }},
                }]}
            else:
                self.assertEqual(method, "tools/call")
                self.assertEqual(body["params"]["name"], "get_payments")
                self.assertEqual(request.headers["MCP-Protocol-Version"], "2025-11-25")
                arguments = body["params"]["arguments"]
                requests.append(arguments)
                if arguments.get("created_at_lte", "").endswith("000Z"):
                    return httpx.Response(200, json={
                        "jsonrpc": "2.0", "id": body["id"],
                        "error": {"code": -32603, "message": "invalid datetime", "data": {
                            "parameter": "created_at_lte",
                        }},
                    })
                result = {"content": [], "structuredContent": {
                    "items": [{"description": "private-customer"}], "next_cursor": "opaque-cursor",
                }}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        with patch.object(httpx, "AsyncClient", side_effect=lambda **kw: factory(
            transport=httpx.MockTransport(handle), **kw
        )):
            self.assertFalse(await diagnose("synthetic-test-token", WHEN, emit=reports.append))
        self.assertEqual(requests[0], {})
        self.assertEqual(requests[1:3], [{"limit": 1}, {"limit": 100}])
        self.assertEqual(requests[-1]["cursor"], "opaque-cursor")
        failure = next(row for row in reports if row["step"] == "get_payments.original_request")
        self.assertFalse(failure["ok"])
        self.assertTrue(next(row for row in reports if row["step"] == "get_payments.millisecond_request")["ok"])
        for sensitive in ("opaque-cursor", "private-customer", "synthetic-test-token"):
            self.assertNotIn(sensitive, json.dumps(reports))

    async def test_reconcile_falls_back_to_minimal_and_filters_locally(self):
        calls = []

        class FakeSession:
            async def initialize(self):
                pass

        @asynccontextmanager
        async def open_session(token):
            yield FakeSession()

        async def catalog(session):
            return {}

        async def call(session, tools, name, args):
            calls.append((name, args.copy()))
            if name == "get_payments":
                if "created_at_gte" in args:
                    raise McpError(ErrorData(code=-32603, message="internal error"))
                record = {"description": f"IntentPay test order {ORDER}", "id": PAYMENT}
                if "cursor" not in args:
                    result = {"items": [record | {"created_at": "2026-12-05T07:00:00Z"}], "next_cursor": "next"}
                else:
                    result = {"items": [record | {"created_at": "2026-12-05T11:24:00Z"}]}
            else:
                result = {"id": PAYMENT, "amount": {"currency": "RUB", "value": "24500.00"}, "status": "pending"}
            return CallToolResult(content=[], structuredContent=result)

        with patch("intentpay.reconcile.connect", open_session), patch("intentpay.reconcile.list_tools", catalog), \
                patch("intentpay.reconcile.call_read_tool", call):
            report = await reconcile({
                "id": ORDER, "state": "unknown", "amount_minor": 2450000, "dispatch": WHEN, "provider_id": None,
            }, "synthetic")
        self.assertEqual(calls[2:4], [("get_payments", {}), ("get_payments", {"cursor": "next"})])
        self.assertEqual(calls[-1], ("get_payment", {"id": PAYMENT}))
        self.assertEqual(report["query"], "unfiltered_list_local_time_window")
        self.assertEqual(report["payments"][0]["payment_id"], PAYMENT)
        self.assertEqual(len(report["fallback"]), 2)
