import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import Field
from jsonschema import Draft202012Validator
from mcp import types
from mcp.shared.exceptions import McpError
from referencing import Registry

from yookassa_mcp import call_read_tool, connect, list_tools

from .models import Criteria, DomainError, Input
from .store import Store, evaluate, event

PAYMENT_ID = re.compile(r"[a-zA-Z0-9-]{36}")
ACTIVE_ORDER_STATES = {"dispatching", "unknown", "awaiting_payment", "paid"}


logger = logging.getLogger(__name__)
ERROR_CODES = {
    "invalid_request", "invalid_parameter", "invalid_credentials", "unauthorized",
    "forbidden", "not_found", "too_many_requests", "internal_server_error",
}


class PaymentFailure(ValueError):
    def __init__(self, stage, code, message):
        super().__init__(message)
        self.stage, self.code = stage, code

    def detail(self):
        return {"stage": self.stage, "code": self.code, "message": str(self)}

    @classmethod
    def from_error(cls, stage, exc):
        if isinstance(exc, cls):
            return exc
        if isinstance(exc, BaseExceptionGroup):
            failures = [cls.from_error(stage, child) for child in exc.exceptions]
            return next((failure for failure in failures if failure.code != "unexpected_error"), failures[0])
        if isinstance(exc, httpx.HTTPStatusError):
            return cls(stage, f"http_{exc.response.status_code}", "MCP returned an HTTP error")
        if isinstance(exc, McpError):
            code = exc.error.code
            return cls(stage, f"rpc_{code}" if type(code) is int else "rpc_error", "MCP request failed")
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return cls(stage, "timeout", "Timed out waiting for MCP")
        if isinstance(exc, httpx.TransportError):
            return cls(stage, "transport_error", "Could not communicate with MCP")
        return cls(stage, "unexpected_error", "Payment operation could not be completed")


def result_object(response):
    payload = response.structuredContent
    if payload is None:
        objects = []
        for block in response.content:
            if block.type != "text":
                continue
            content = block.text.strip()
            fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", content, re.DOTALL | re.IGNORECASE)
            try:
                value = json.loads(fenced[1] if fenced else content)
            except ValueError:
                continue
            if isinstance(value, dict):
                objects.append(value)
        if len(objects) == 1:
            payload = objects[0]

    error_payload = isinstance(payload, dict) and (
        payload.get("type") == "error" or payload.get("object") == "error" or "error" in payload
    )
    if response.isError or error_payload:
        data = payload if isinstance(payload, dict) else {}
        if isinstance(data.get("error"), dict):
            data = data["error"]
        code = data.get("code")
        code = code if isinstance(code, str) and code in ERROR_CODES else "tool_error"
        fragments = [block.text for block in response.content if block.type == "text"]
        fragments.extend(data.get(key, "") for key in ("parameter", "message", "description"))
        if any(isinstance(text, str) and re.search(r"\breceipt\b|чек", text, re.IGNORECASE)
               for text in fragments):
            raise PaymentFailure("tool_result", code, "MCP rejected the request and mentioned receipt data")
        raise PaymentFailure("tool_result", code, "MCP reported a tool error")
    if not isinstance(payload, dict):
        raise PaymentFailure("tool_result", "invalid_payload", "MCP returned no unambiguous JSON object")
    return payload


def amount_rub(minor):
    return {"currency": "RUB", "value": format(Decimal(minor).scaleb(-2), ".2f")}


class ReceiptSettings(Input):
    customer_email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", repr=False)
    tax_system_code: int = Field(ge=1, le=6)
    vat_code: int = Field(ge=1, le=12)
    measure: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")
    payment_mode: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")
    payment_subject: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")

    def build(self, lines, amount_minor):
        if not 1 <= len(lines) <= 100 or any(
            type(line["quantity"]) is not int or line["quantity"] < 1
            or type(line["unit_price_minor"]) is not int or line["unit_price_minor"] < 1
            or not 1 <= len(line["name"]) <= 128 for line in lines
        ):
            raise PaymentFailure("prepare", "invalid_receipt_items", "Order lines do not meet the receipt contract")
        if sum(line["unit_price_minor"] * line["quantity"] for line in lines) != amount_minor:
            raise PaymentFailure("prepare", "receipt_amount_mismatch", "Receipt total differs from the order")
        return {
            "customer": {"email": self.customer_email}, "internet": True,
            "tax_system_code": self.tax_system_code,
            "items": [{
                "description": line["name"], "amount": amount_rub(line["unit_price_minor"]),
                "quantity": line["quantity"], "vat_code": self.vat_code, "measure": self.measure,
                "payment_mode": self.payment_mode, "payment_subject": self.payment_subject,
            } for line in lines],
        }


@dataclass(frozen=True)
class PaymentStatus:
    id: str
    status: str
    confirmation_url: str | None

    @classmethod
    def from_mcp(cls, response, amount_minor, *, expected_id=None):
        data = result_object(response)

        payment_id, status, amount = (data.get(key) for key in ("id", "status", "amount"))
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            raise ValueError("Invalid provider payment identifier")
        if expected_id is not None and payment_id != expected_id:
            raise ValueError("Unexpected provider payment identifier")
        if status not in ("pending", "succeeded", "canceled", "waiting_for_capture"):
            raise ValueError("Unknown provider payment status")
        if not isinstance(amount, dict) or amount.get("currency") != "RUB":
            raise ValueError("Unexpected provider currency")
        value = amount.get("value")
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}\.[0-9]{2}", value):
            raise ValueError("Invalid provider amount")
        if Decimal(value) * 100 != amount_minor:
            raise ValueError("Provider amount differs from the order")

        link = data.get("confirmation_url")
        if link is not None:
            if not isinstance(link, str) or len(link) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in link) or "\\" in link:
                raise ValueError("Invalid confirmation URL")
            url = urlsplit(link)
            if url.scheme != "https" or not url.hostname or url.username is not None or url.port not in (None, 443):
                raise ValueError("Invalid confirmation URL")
        return cls(payment_id, status, link)


@dataclass(frozen=True)
class McpPayments:
    token: str = field(repr=False)

    receipt: ReceiptSettings | None = field(default=None, repr=False)

    async def create(self, order_id, amount_minor, *, lines=()):
        arguments = {
            "amount": amount_rub(amount_minor),
            "description": f"IntentPay test order {order_id}",
        }
        if self.receipt is not None:
            arguments["receipt"] = self.receipt.build(lines, amount_minor)
        return await self._payment("create_payment", arguments, amount_minor)

    async def read(self, provider_id, amount_minor):
        return await self._payment("get_payment", {"id": provider_id}, amount_minor, expected_id=provider_id)

    async def _payment(self, name, arguments, amount_minor, *, expected_id=None):
        stage = "connect"
        try:
            async with asyncio.timeout(30), connect(self.token) as session:
                stage = "initialize"
                await session.initialize()
                stage = "tools/list"
                tools = await list_tools(session)
                stage = "validate_input"
                tool = tools.get(name)
                if tool is None:
                    raise PaymentFailure(stage, "tool_unavailable", "MCP did not advertise the required tool")
                if not Draft202012Validator(tool.inputSchema, registry=Registry()).is_valid(arguments):
                    raise PaymentFailure(stage, "schema_mismatch", "Arguments do not match the advertised schema")
                stage = "tools/call"
                if name == "get_payment":
                    response = await call_read_tool(session, tools, name, arguments)
                else:
                    # Dispatch once. The advertised contract has no idempotency key.
                    response = await session.send_request(
                        types.ClientRequest(types.CallToolRequest(
                            params=types.CallToolRequestParams(name=name, arguments=arguments),
                        )),
                        types.CallToolResult,
                    )
                stage = "validate_result"
                try:
                    payment = PaymentStatus.from_mcp(response, amount_minor, expected_id=expected_id)
                except PaymentFailure:
                    raise
                except ValueError as exc:
                    raise PaymentFailure(stage, "invalid_payment", "Payment ID, state, amount or URL is invalid") from exc
                stage = "close"
                return payment
        except Exception as exc:
            raise PaymentFailure.from_error(stage, exc) from None


class TransactionGuard:
    def __init__(self, store: Store):
        self.store = store

    def list(self, store_id, buyer):
        with self.store.transaction() as db:
            rows = db.execute("""
                SELECT o.* FROM orders o JOIN intents i ON o.store_id=i.store_id AND o.intent_id=i.id
                WHERE o.store_id=? AND (? IS NULL OR i.buyer=?) ORDER BY o.rowid DESC LIMIT 50
                """, (store_id, buyer, buyer)).fetchall()
            return [self.view(row) for row in rows]

    def current_offer(self, db, intent, version):
        if intent["current_version"] != version:
            raise DomainError("offer_version_changed")
        offer = self.store.offer(db, intent)
        if intent["state"] != "ready" or offer is None or offer["state"] != "ready":
            raise DomainError("offer_not_payable")
        # Recompute after acquiring the write transaction, immediately before accepting or sending.
        criteria = Criteria.model_validate_json(intent["criteria"])
        fresh = evaluate(self.store.products(db, intent["store_id"]), criteria)
        if any(offer[key] != value for key, value in fresh.items()):
            raise DomainError("offer_version_changed")
        return offer

    @staticmethod
    def order(db, store_id, buyer, order_id):
        row = db.execute("""
            SELECT o.* FROM orders o JOIN intents i ON o.store_id=i.store_id AND o.intent_id=i.id
            WHERE o.store_id=? AND o.id=? AND i.buyer=?
            """, (store_id, order_id, buyer)).fetchone()
        if row is None:
            raise DomainError("order_not_found", 404)
        return row

    @staticmethod
    def view(row):
        return dict(row) | {"currency": "RUB"}

    def get(self, store_id, buyer, order_id):
        with self.store.transaction() as db:
            return self.view(self.order(db, store_id, buyer, order_id))

    def confirm(self, store_id, buyer, intent_id, version):
        with self.store.transaction(write=True) as db:
            intent = self.store.intent(db, store_id, buyer, intent_id)
            active = db.execute("""
                SELECT * FROM orders WHERE store_id=? AND intent_id=? AND offer_version=?
                """, (store_id, intent_id, version)).fetchone()
            if active is not None and active["state"] in ACTIVE_ORDER_STATES:
                return self.view(active)
            offer = self.current_offer(db, intent, version)
            if active is not None:
                if active["state"] == "canceled":
                    raise DomainError("order_canceled")
                return self.view(active)
            order_id = str(uuid4())
            db.execute("""
                INSERT INTO orders(store_id,id,intent_id,offer_version,state,amount_minor)
                VALUES (?, ?, ?, ?, 'confirmed', ?)
                """, (store_id, order_id, intent_id, version, offer["amount_minor"]))
            event(db, store_id, "offer_confirmed", order_id, buyer=buyer,
                  intent_id=intent_id, offer_version=version, amount_minor=offer["amount_minor"])
            return self.view(self.order(db, store_id, buyer, order_id))

    def claim(self, store_id, buyer, order_id, *, before_dispatch=None):
        with self.store.transaction(write=True) as db:
            order = self.order(db, store_id, buyer, order_id)
            if order["state"] != "confirmed":
                return self.view(order), False
            intent = self.store.intent(db, store_id, buyer, order["intent_id"])
            offer = self.current_offer(db, intent, order["offer_version"])
            if offer["amount_minor"] != order["amount_minor"]:
                raise DomainError("offer_version_changed")
            if before_dispatch is not None:
                before_dispatch(db, order["amount_minor"])
            for line in offer["lines"]:
                reserved = db.execute(
                    "UPDATE products SET stock=stock-? WHERE store_id=? AND sku=? AND stock>=?",
                    (line["quantity"], store_id, line["sku"], line["quantity"]),
                ).rowcount
                if reserved != 1:
                    raise DomainError("stock_changed")
            db.execute("UPDATE intents SET state='checkout' WHERE store_id=? AND id=?",
                       (store_id, intent["id"]))
            db.execute("UPDATE orders SET state='dispatching' WHERE store_id=? AND id=?", (store_id, order_id))
            event(db, store_id, "payment_dispatching", order_id, buyer=buyer)
            self.store.reassess_catalog(db, store_id)
            return self.view(self.order(db, store_id, buyer, order_id)), True

    def mark_unknown(self, store_id, buyer, order_id, failure):
        with self.store.transaction(write=True) as db:
            order = self.order(db, store_id, buyer, order_id)
            if order["state"] == "dispatching":
                db.execute("UPDATE orders SET state='unknown' WHERE store_id=? AND id=?", (store_id, order_id))
                event(db, store_id, "payment_unknown", order_id, buyer=buyer, **failure.detail())
            return self.view(self.order(db, store_id, buyer, order_id))

    def record(self, store_id, buyer, order_id, payment):
        with self.store.transaction(write=True) as db:
            order = self.order(db, store_id, buyer, order_id)
            if order["state"] in {"paid", "canceled"}:
                return self.view(order)
            if order["state"] not in {"dispatching", "unknown", "awaiting_payment"}:
                raise DomainError("order_not_dispatched")
            if order["provider_id"] not in (None, payment.id):
                raise DomainError("provider_id_mismatch")
            state = {
                "pending": "awaiting_payment", "succeeded": "paid",
                "canceled": "canceled", "waiting_for_capture": "unknown",
            }[payment.status]
            url = (payment.confirmation_url or order["confirmation_url"]) if state == "awaiting_payment" else None
            if (state, payment.id, url, payment.status) == (
                order["state"], order["provider_id"], order["confirmation_url"], order["provider_status"]
            ):
                return self.view(order)

            db.execute("""
                UPDATE orders SET state=?, provider_id=?, confirmation_url=?, provider_status=?
                WHERE store_id=? AND id=?
                """, (state, payment.id, url, payment.status, store_id, order_id))
            event(db, store_id, f"payment_{state}", order_id, buyer=buyer)

            intent_id = order["intent_id"]
            if state == "paid":
                db.execute("UPDATE intents SET state='converted' WHERE store_id=? AND id=?", (store_id, intent_id))
            elif state == "canceled":
                intent = self.store.intent(db, store_id, buyer, intent_id)
                for line in self.store.offer(db, intent, order["offer_version"])["lines"]:
                    db.execute("UPDATE products SET stock=stock+? WHERE store_id=? AND sku=?",
                               (line["quantity"], store_id, line["sku"]))
                db.execute("UPDATE intents SET state='ready' WHERE store_id=? AND id=?", (store_id, intent_id))
                self.store.reassess_catalog(db, store_id)
            return self.view(self.order(db, store_id, buyer, order_id))

    async def start(self, store_id, buyer, order_id, adapter: McpPayments, *, before_dispatch=None):
        order, claimed = self.claim(store_id, buyer, order_id, before_dispatch=before_dispatch)
        if not claimed:
            return order
        stage = "prepare"
        try:
            with self.store.transaction() as db:
                intent = self.store.intent(db, store_id, buyer, order["intent_id"])
                lines = self.store.offer(db, intent, order["offer_version"])["lines"]
            stage = "create"
            payment = await adapter.create(order_id, order["amount_minor"], lines=lines)
            stage = "record"
            return self.record(store_id, buyer, order_id, payment)
        except asyncio.CancelledError:
            self.mark_unknown(store_id, buyer, order_id,
                              PaymentFailure(stage, "canceled", "Payment task was canceled"))
            raise
        except Exception as exc:
            failure = PaymentFailure.from_error(stage, exc)
            logger.warning("create_payment order=%s %s", order_id, failure.detail())
            return self.mark_unknown(store_id, buyer, order_id, failure)

    async def refresh(self, store_id, buyer, order_id, adapter: McpPayments):
        order = self.get(store_id, buyer, order_id)
        if order["state"] in {"paid", "canceled"}:
            return order
        if not order["provider_id"]:
            raise DomainError("provider_id_unavailable")
        try:
            payment = await adapter.read(order["provider_id"], order["amount_minor"])
            return self.record(store_id, buyer, order_id, payment)
        except Exception as exc:
            failure = PaymentFailure.from_error("refresh", exc)
            logger.warning("get_payment order=%s %s", order_id, failure.detail())
            raise DomainError("payment_status_unavailable", 502) from None
