"""Read-only discovery for the YooKassa hackathon MCP endpoint."""

import argparse
import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from urllib.parse import quote

ENDPOINT = "https://mcp.yookassa.ru/hackathon"
ENV_KEYS = ("YOOKASSA_SHOP_ID", "YOOKASSA_MCP_URL", "YOOKASSA_MCP_TOKEN")
LIST_READ_TOOLS = ("get_payments", "get_refunds", "get_receipts")
READ_TOOLS = frozenset((*LIST_READ_TOOLS, "get_payment", "get_refund", "get_invoice"))
SCHEMA_FIELDS = {"name", "title", "description", "inputSchema", "outputSchema", "annotations"}
RESPONSE_FIELDS = set("""
    amount cancellation_details code confirmation_url created_at currency data description
    details error expires_at fiscal_attribute fiscal_document_number fiscal_storage_number
    id items mark_code_info mark_mode mark_quantity measure message next_cursor parameter
    payment_details payment_id payment_method payment_method_id payment_mode payment_subject
    quantity refund_id registered_at status tax_system_code type url value vat_code
""".split())
BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


@asynccontextmanager
async def connect(token: str) -> AsyncIterator:
    """Open one SDK session bound to the contest endpoint and its token."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    if not BEARER_TOKEN.fullmatch(token):
        raise ValueError("Invalid Bearer token format")

    async def enforce_endpoint(request: httpx.Request) -> None:
        if request.url != httpx.URL(ENDPOINT):
            raise ValueError("Redirect outside contest endpoint")

    async def reject_redirect(response: httpx.Response) -> None:
        if response.is_redirect:
            response.raise_for_status()

    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(15.0, connect=5.0),
        follow_redirects=False,
        trust_env=False,
        event_hooks={"request": [enforce_endpoint], "response": [reject_redirect]},
    ) as http_client:
        async with streamable_http_client(ENDPOINT, http_client=http_client) as (read, write, _):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=15)) as session:
                yield session


async def list_tools(session):
    from mcp.types import PaginatedRequestParams

    tools = {}
    cursors = set()
    cursor = None
    while True:
        params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        page = await session.list_tools(params=params)
        for tool in page.tools:
            if tool.name in tools:
                raise ValueError("Duplicate tool name")
            tools[tool.name] = tool
        cursor = page.nextCursor
        if cursor is None:
            return tools
        if cursor in cursors:
            raise ValueError("Repeated tools/list cursor")
        cursors.add(cursor)


async def call_read_tool(session, tools, name, arguments):
    """Call only an explicitly allowed read tool advertised by this session."""
    if name not in READ_TOOLS or name not in tools:
        raise ValueError("Read tool is unavailable")

    from mcp import types

    # Keep wire results available for discovery and avoid resolving remote schema refs.
    return await session.send_request(
        types.ClientRequest(types.CallToolRequest(
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )),
        types.CallToolResult,
    )


def redact(value, token: str, shop_id: str):
    if isinstance(value, dict):
        return {redact(key, token, shop_id): redact(item, token, shop_id)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, token, shop_id) for item in value]
    if isinstance(value, str):
        value = BEARER.sub("Bearer [redacted]", value)
        for credential in (token, quote(token, safe="")):
            if credential:
                value = value.replace(credential, "[redacted]")
        if shop_id:
            value = re.sub(rf"(?<!\w){re.escape(shop_id)}(?!\w)", "[redacted]", value)
    if shop_id and type(value) is int and str(value) == shop_id:
        return "[redacted]"
    return value


def write_contract(path, contract):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temp_path = Path(file.name)
            json.dump(contract, file, ensure_ascii=False, indent=2)
            file.write("\n")
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def shape(value, depth=0):
    if depth >= 6:
        return type(value).__name__
    if isinstance(value, dict):
        return {
            "fields": {key: shape(item, depth + 1) for key, item in value.items()
                       if key in RESPONSE_FIELDS},
            "other_fields": len(value.keys() - RESPONSE_FIELDS),
        }
    if isinstance(value, list):
        return {"length": len(value), "first_item": shape(value[0], depth + 1) if value else None}
    return type(value).__name__


def summarize_result(result):
    content = []
    for block in result.content:
        entry = {"type": block.type}
        if block.type == "text":
            try:
                entry["json_shape"] = shape(json.loads(block.text))
            except (ValueError, RecursionError):
                entry["plain_text"] = True
        content.append(entry)
    return {
        "ok": not result.isError,
        "content": content,
        "structured_content": shape(result.structuredContent),
    }


def summarize_error(exc):
    from httpx import HTTPStatusError
    from mcp.shared.exceptions import McpError

    if isinstance(exc, BaseExceptionGroup):
        return {"errors": [summarize_error(error) for error in exc.exceptions]}
    if isinstance(exc, HTTPStatusError):
        return {"http_status": exc.response.status_code}
    if isinstance(exc, McpError):
        return {"mcp_code": exc.error.code, "data": shape(exc.error.data)}
    return {"exception": type(exc).__name__}


async def run_probe(token, shop_id, output, report, *, invoice_id=None, negative=False):
    async def measure(label, operation, summarize):
        report["stage"] = label
        start = perf_counter()
        entry = {"operation": label}
        report["observations"].append(entry)
        try:
            async with asyncio.timeout(30):
                result = await operation
            entry.update(summarize(result))
        except Exception as exc:
            entry.update(ok=False, error=summarize_error(exc))
            return None
        finally:
            entry["elapsed_ms"] = round((perf_counter() - start) * 1000, 3)
        return result

    async with connect(token) as session:
        initialized = await measure("initialize", session.initialize(), lambda init: {
            "ok": True, "protocol_version": init.protocolVersion,
        })
        if initialized is None:
            return False
        tools = await measure("tools/list", list_tools(session), lambda found: {
            "ok": True, "tool_count": len(found),
        })
        if tools is None:
            return False

        report["stage"] = "save_contract"
        write_contract(output, redact({
            "captured_at": datetime.now(UTC).isoformat(),
            "source": ENDPOINT,
            "protocol_version": initialized.protocolVersion,
            "tools": [tool.model_dump(mode="json", include=SCHEMA_FIELDS, exclude_none=True)
                      for tool in tools.values()],
        }, token, shop_id))

        probes = [(name, {"limit": 1}, False) for name in LIST_READ_TOOLS]
        if invoice_id:
            probes.append(("get_invoice", {"id": invoice_id}, False))
        if negative:
            probes.append(("get_payment", {}, True))
        passed = True
        for name, arguments, expect_error in probes:
            label = f"{name}/missing_id" if expect_error else name
            if name not in tools:
                report["observations"].append({"operation": label, "skipped": "not_advertised"})
                passed = False
                continue
            await measure(label, call_read_tool(session, tools, name, arguments), summarize_result)
            observation = report["observations"][-1]
            if expect_error:
                detail = observation.get("error", {})
                rejected = observation["ok"] is False and (
                    "content" in observation or detail.get("mcp_code") == -32602
                )
                observation["expected_rejection_observed"] = rejected
                passed = passed and rejected
            else:
                passed = passed and observation["ok"]
        report["stage"] = "close"
    report["stage"] = "completed"
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-env", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("artifacts/tools.json"))
    parser.add_argument("--invoice-id", help="Existing test invoice for an optional read probe")
    parser.add_argument("--negative", action="store_true", help="Probe get_payment with missing id")
    args = parser.parse_args()

    env = {key: os.getenv(key, "").strip() for key in ENV_KEYS}
    shop_id, url, token = (env[key] for key in ENV_KEYS)
    env_present = {key: bool(value) for key, value in env.items()}
    report = {"env_present": env_present, "stage": "configuration", "observations": []}
    passed = all(env_present.values())
    if not passed:
        report["error"] = "required_environment_missing"
    elif url != ENDPOINT:
        report["error"] = "endpoint_not_allowed"
        passed = False
    elif not args.check_env:
        # SDK/library diagnostics can contain untrusted payloads or remote error text.
        logging.disable(logging.CRITICAL)
        try:
            passed = asyncio.run(run_probe(
                token, shop_id, args.output, report, invoice_id=args.invoice_id, negative=args.negative,
            ))
        except ImportError:
            report["error"] = "dependency_import_failed"
            passed = False
        except Exception as exc:
            report["error"] = summarize_error(exc)
            passed = False
    report["ok"] = passed
    print(json.dumps(redact(report, token, shop_id), ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
