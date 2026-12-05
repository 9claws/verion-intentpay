"""Read-only comparison of get_payments arguments against the live contest MCP."""

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from time import perf_counter

from jsonschema import Draft202012Validator, FormatChecker
from mcp.shared.exceptions import McpError
from referencing import Registry

from yookassa_mcp import BEARER_TOKEN, ENDPOINT, call_read_tool, connect, list_tools

from .payments import ERROR_CODES, PaymentFailure, result_object
from .reconcile import lookup_order, payment_window

ARGUMENTS = ("limit", "created_at_gte", "created_at_lte", "cursor", "payment_method", "status")
HINTS = {
    "date_format": r"date[- ]?time|iso[ -]?8601|timestamp|invalid date|неверн\w* дат",
    "validation": r"validat|invalid param|invalid arg|неверн\w* параметр",
    "authorization": r"unauthori[sz]|forbidden|credentials|bearer|недостаточно прав",
    "upstream": r"upstream|backend|gateway|api юkassa",
    "timeout": r"time[ -]?out|deadline|таймаут",
    "internal_error": r"internal (server )?error|внутренн\w* ошибк",
}
DETAIL_KEYS = {
    "code", "type", "error", "errors", "message", "reason", "description", "detail",
    "details", "parameter", "field", "path", "status", "status_code", "http_status",
    "httpStatus", "data", "cause",
}


def safe_error(stage, exc):
    if isinstance(exc, BaseExceptionGroup):
        entries = [safe_error(stage, child) for child in exc.exceptions]
        return next((entry for entry in entries if entry["code"].startswith("rpc_")), entries[0])
    result = PaymentFailure.from_error(stage, exc).detail()
    if not isinstance(exc, McpError):
        return result

    # Provider strings and object keys are never emitted. Only static labels,
    # standard argument names, and bounded HTTP statuses can leave this process.
    fields, hints, codes, statuses = set(), set(), set(), set()

    def inspect(value, key="", depth=0):
        if depth > 5:
            return
        if isinstance(value, dict):
            for field in DETAIL_KEYS.intersection(value):
                inspect(value[field], field, depth + 1)
        elif isinstance(value, list):
            for entry in value[:12]:
                inspect(entry, key, depth + 1)
        elif isinstance(value, str):
            sample = value[:2048].lower()
            fields.update(arg for arg in ARGUMENTS if re.search(rf"\b{arg}\b", sample))
            hints.update(label for label, pattern in HINTS.items() if re.search(pattern, sample))
            if key == "code" and sample in ERROR_CODES:
                codes.add(sample)
            if sample.isdigit() and len(sample) == 3:
                inspect(int(sample), key, depth + 1)
        elif key in {"status", "status_code", "http_status", "httpStatus"}:
            if type(value) is int and 100 <= value <= 599:
                statuses.add(value)

    inspect(exc.error.message)
    inspect(exc.error.data)
    result["rpc_evidence"] = {
        "data_present": exc.error.data is not None, "argument_names": sorted(fields),
        "categories": sorted(hints), "provider_codes": sorted(codes), "http_statuses": sorted(statuses),
    }
    return result


async def diagnose(token, dispatched, *, emit):
    async def step(name, work, describe=lambda value: {}, *, argument_keys=None):
        started = perf_counter()
        output = {"step": name}
        if argument_keys is not None:
            output["arguments"] = sorted(argument_keys)
        try:
            async with asyncio.timeout(18):
                value = await work()
            output.update(ok=True, **describe(value))
        except Exception as exc:
            value = None
            output.update(ok=False, error=safe_error(name, exc))
        finally:
            output["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
            emit(output)
        return value

    async with connect(token) as session:
        initialized = await step("initialize", session.initialize, lambda value: {
            "protocol_version": value.protocolVersion if re.fullmatch(r"[0-9-]{10}", value.protocolVersion) else None,
        })
        if initialized is None:
            return False
        tools = await step("tools/list", lambda: list_tools(session), lambda value: {
            "tool_count": len(value), "get_payments_advertised": "get_payments" in value,
        })
        if tools is None or "get_payments" not in tools:
            return False
        validator = Draft202012Validator(
            tools["get_payments"].inputSchema, registry=Registry(), format_checker=FormatChecker(),
        )
        window = payment_window(dispatched)
        original = payment_window(dispatched, timespec="auto")
        emit({"step": "test_window", "utc": window})

        async def payments(arguments):
            if not validator.is_valid(arguments):
                raise PaymentFailure("schema", "schema_mismatch", "Arguments fail the live input schema")
            result = result_object(await call_read_tool(session, tools, "get_payments", arguments))
            if not isinstance(result.get("items"), list):
                raise PaymentFailure("tool_result", "invalid_list", "MCP returned an invalid payment list")
            return result

        async def probe(label, arguments):
            return await step(label, lambda: payments(arguments), lambda value: {
                "item_count": len(value["items"]), "next_cursor_present": bool(value.get("next_cursor")),
            }, argument_keys=arguments)

        empty = await probe("get_payments.empty", {})
        small = await probe("get_payments.limit_1", {"limit": 1})
        await probe("get_payments.limit_100", {"limit": 100})
        for key, value in window.items():
            await probe("get_payments." + key, {"limit": 1, key: value})
        filtered = await probe("get_payments.both_filters", {"limit": 1, **window})
        await probe("get_payments.both_filters_default_limit", window)
        exact = await probe("get_payments.original_request", {"limit": 100, **original})
        if original != window:
            await probe("get_payments.millisecond_request", {"limit": 100, **window})
        page = filtered or small or empty
        cursor = page.get("next_cursor") if page is not None else None
        if isinstance(cursor, str) and cursor:
            filters = {"limit": 1, **window} if filtered else {"limit": 1} if small else {}
            await probe("get_payments.next_page", {**filters, "cursor": cursor})
        else:
            emit({"step": "get_payments.next_page", "skipped": "no_cursor_returned"})
        return exact is not None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--order", required=True)
    parser.add_argument("--shop-id", required=True)
    args = parser.parse_args()
    token = os.getenv("YOOKASSA_MCP_TOKEN", "")
    if os.getenv("YOOKASSA_MCP_URL") != ENDPOINT or os.getenv("YOOKASSA_SHOP_ID") != args.shop_id \
            or not re.fullmatch(r"[0-9]+", args.shop_id) or not BEARER_TOKEN.fullmatch(token):
        parser.exit(2, "Check the contest endpoint, shop ID and MCP Bearer token in the environment.\n")
    logging.disable(logging.CRITICAL)
    try:
        order = lookup_order(args.db, args.order)
    except (ValueError, sqlite3.Error):
        parser.exit(2, "Cannot identify a dispatched order in the read-only database.\n")

    def emit(line):
        print(json.dumps(line), flush=True)

    try:
        return 0 if asyncio.run(diagnose(token, order["dispatch"], emit=emit)) else 1
    except Exception as exc:
        emit({"step": "transport", "ok": False, "error": safe_error("transport", exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
