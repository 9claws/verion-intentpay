"""Read-only reconciliation of an existing IntentPay order against the contest MCP."""

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp.shared.exceptions import McpError

from yookassa_mcp import BEARER_TOKEN, ENDPOINT, call_read_tool, connect, list_tools

from .payments import PAYMENT_ID, PaymentFailure, PaymentStatus, TransactionGuard, result_object
from .store import Store


def lookup_order(path, prefix):
    if not re.fullmatch(r"[a-fA-F0-9-]{8,36}", prefix):
        raise ValueError("Supply the order UUID or a prefix of at least eight characters")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT o.id, o.store_id, o.state, o.amount_minor, o.provider_id, i.buyer "
            "FROM orders o JOIN intents i ON i.store_id=o.store_id AND i.id=o.intent_id "
            "WHERE o.id LIKE ? LIMIT 2",
            (prefix.lower() + "%",),
        ).fetchall()
        if len(rows) != 1:
            raise ValueError("Order was not found or the prefix is ambiguous")
        order = dict(rows[0])
        dispatch = db.execute("""
            SELECT created_at FROM events WHERE store_id=? AND entity_id=? AND kind='payment_dispatching'
            ORDER BY sequence DESC LIMIT 1
            """, (order["store_id"], order["id"])).fetchone()
        if dispatch is None:
            raise ValueError("Order has no recorded dispatch attempt")
        order["dispatch"] = datetime.fromisoformat(dispatch["created_at"])
    return order


def mark_interrupted(path, prefix):
    order = lookup_order(path, prefix)
    if order["state"] not in {"dispatching", "unknown"}:
        raise ValueError("Only dispatching or unknown orders may be marked interrupted")
    if datetime.now(UTC) - order["dispatch"] < timedelta(minutes=5):
        raise ValueError("Wait at least five minutes since dispatch")
    updated = TransactionGuard(Store(path)).mark_unknown(
        order["store_id"], order["buyer"], order["id"],
        PaymentFailure("create", "process_interrupted", "Operator marked an interrupted dispatch"),
    )
    return {"order": order["id"][:8], "state": updated["state"]}


def payment_window(dispatched, *, timespec="milliseconds"):
    return {
        key: point.astimezone(UTC).isoformat(timespec=timespec).replace("+00:00", "Z")
        for key, point in (
            ("created_at_gte", dispatched - timedelta(minutes=5)),
            ("created_at_lte", dispatched + timedelta(hours=1)),
        )
    }


async def first_payment_page(session, tools, window):
    fallback = []
    for filters in ({"limit": 100, **window}, dict(window), {}):
        try:
            response = await call_read_tool(session, tools, "get_payments", filters)
            return result_object(response), filters, fallback
        except McpError as exc:
            if not filters or exc.error.code not in (-32602, -32603):
                raise
            fallback.append({"arguments": sorted(filters), "code": f"rpc_{exc.error.code}"})


async def reconcile(order, token):
    dispatched = order["dispatch"]
    window = payment_window(dispatched)
    stage = "connect"
    async with connect(token) as session:
        try:
            async with asyncio.timeout(90):
                stage = "initialize"
                await session.initialize()
                stage = "tools/list"
                tools = await list_tools(session)
                description = f"IntentPay test order {order['id']}"
                matches = {}
                fallback = []
                query = "provider_id"
                stage = "get_payments"
                if order["provider_id"]:
                    matches[order["provider_id"]] = None
                else:
                    page, filters, fallback = await first_payment_page(session, tools, window)
                    query = "exact_description_and_time_window" if filters else "unfiltered_list_local_time_window"
                    local_window = not filters
                    lower, upper = (datetime.fromisoformat(window[key]) for key in
                                    ("created_at_gte", "created_at_lte"))
                    seen = set()
                    for index in range(50):
                        items = page.get("items")
                        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                            raise PaymentFailure(stage, "invalid_list", "MCP returned an invalid payment list")
                        for item in items:
                            if item.get("description") == description:
                                if local_window:
                                    try:
                                        created = datetime.fromisoformat(item["created_at"])
                                        if created.utcoffset() is None:
                                            raise ValueError
                                    except (KeyError, TypeError, ValueError):
                                        raise PaymentFailure(stage, "invalid_timestamp",
                                                             "Matching payment has no valid creation time") from None
                                    if not lower <= created <= upper:
                                        continue
                                payment_id = item.get("id")
                                if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
                                    raise PaymentFailure(stage, "invalid_id", "Matching payment has an invalid ID")
                                matches[payment_id] = None
                        cursor = page.get("next_cursor")
                        if cursor is None:
                            break
                        if not isinstance(cursor, str) or not cursor or cursor in seen:
                            raise PaymentFailure(stage, "invalid_cursor", "MCP returned an invalid or repeated cursor")
                        seen.add(cursor)
                        filters["cursor"] = cursor
                        if index == 49:
                            raise PaymentFailure(stage, "page_limit", "Reconciliation page limit reached")
                        page = result_object(await call_read_tool(session, tools, "get_payments", filters))
                stage = "get_payment"
                payments = []
                for payment_id in matches:
                    response = await call_read_tool(session, tools, "get_payment", {"id": payment_id})
                    status = PaymentStatus.from_mcp(response, order["amount_minor"], expected_id=payment_id)
                    payments.append({"payment_id": status.id, "status": status.status,
                                     "has_confirmation_url": bool(status.confirmation_url)})
                return {
                    "order": order["id"], "local_state": order["state"], "amount_minor": order["amount_minor"],
                    "query": query, "fallback": fallback,
                    "window": None if order["provider_id"] else window, "payments": payments,
                }
        except Exception as exc:
            raise PaymentFailure.from_error(stage, exc) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--order", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--shop-id")
    action.add_argument("--inspect-local", action="store_true")
    action.add_argument("--mark-interrupted-after-stop", action="store_true",
                        help="After all application workers have stopped, mark a dispatch unknown locally")
    args = parser.parse_args()
    if args.inspect_local or args.mark_interrupted_after_stop:
        try:
            if args.inspect_local:
                order = lookup_order(args.db, args.order)
                report = {"order": order["id"][:8], "state": order["state"],
                          "dispatch_utc": order["dispatch"].isoformat(), "provider_id_known": bool(order["provider_id"])}
            else:
                report = mark_interrupted(args.db, args.order)
        except ValueError as exc:
            parser.exit(2, str(exc) + "\n")
        except sqlite3.Error:
            parser.exit(2, "Could not access the order database.\n")
        print(json.dumps(report))
        return 0
    token = os.getenv("YOOKASSA_MCP_TOKEN", "")
    if os.getenv("YOOKASSA_MCP_URL") != ENDPOINT or os.getenv("YOOKASSA_SHOP_ID") != args.shop_id \
            or not re.fullmatch(r"[0-9]+", args.shop_id) or not BEARER_TOKEN.fullmatch(token):
        parser.exit(2, "Check the contest endpoint, shop ID and MCP Bearer token in the environment.\n")

    logging.disable(logging.CRITICAL)
    try:
        order = lookup_order(args.db, args.order)
    except ValueError as exc:
        parser.exit(2, str(exc) + "\n")
    except sqlite3.Error:
        parser.exit(2, "Could not read the order database.\n")
    try:
        report = asyncio.run(reconcile(order, token))
    except Exception as exc:
        print(json.dumps({"error": PaymentFailure.from_error("connect", exc).detail()}))
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
