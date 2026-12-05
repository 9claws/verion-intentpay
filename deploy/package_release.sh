#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
archive=${1:-/tmp/intentpay-release.tar.gz}
uv run --locked python deploy/check_assets.py
tar -czf "$archive" --exclude='__pycache__' \
  pyproject.toml uv.lock yookassa_mcp.py intentpay frontend/dist \
  deploy/intentpay.service deploy/intentpay.env.example deploy/Caddyfile deploy/smoke.py deploy/PAYMENT_CHECK.md
printf 'Архив релиза: %s\n' "$archive"
