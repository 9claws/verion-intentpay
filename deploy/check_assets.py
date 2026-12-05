"""Reject generated browser assets containing any configured server credentials."""

import json
import os
from pathlib import Path

assets = Path(__file__).resolve().parents[1] / "frontend" / "dist" / "assets"
required = [assets / name for name in ("app.js", "app.css")]
if not all(path.is_file() and path.stat().st_size for path in required):
    raise SystemExit("Build the browser assets before running this check.")

credentials = [os.getenv(key, "") for key in ("LLM_API_KEY", "YOOKASSA_MCP_TOKEN")]
try:
    access = json.loads(os.getenv("INTENTPAY_ACCESS_JSON") or "{}")
    for shop in access.values():
        credentials.extend([shop["admin"], *shop["buyers"].values()])
    values = [value.encode() for value in credentials if value]
except (KeyError, AttributeError, ValueError, TypeError):
    raise SystemExit("Invalid INTENTPAY_ACCESS_JSON") from None
for path in assets.rglob("*"):
    if path.is_file():
        content = path.read_bytes()
        if any(value in content for value in values):
            raise SystemExit("A configured server credential appears in browser assets.")
print("Browser assets contain none of the loaded server credentials.")
