#!/usr/bin/env bash
(
  set -e
  cd "$(dirname "$0")/.."
  uv sync --locked --python 3.12
  npm --prefix frontend ci --ignore-scripts --no-audit --no-fund
  npm --prefix frontend test
  npm --prefix frontend run build
  uv run --locked python -m unittest discover -s tests -v
  export INTENTPAY_PUBLIC_DEMO=1 INTENTPAY_ENABLE_PAYMENTS=0 INTENTPAY_DEMO_PAYMENT_LIMIT=0
  export INTENTPAY_DB=data/mvp-demo.sqlite3
  unset INTENTPAY_PAYMENT_STORE INTENTPAY_TEST_SHOP_ID
  export LLM_BASE_URL=https://ai.reg.cloud/v1 LLM_MODEL=deepseek-v4.1-flash
  if [ -z "${LLM_API_KEY:-}" ]; then
    read -rsp 'LLM_API_KEY: ' LLM_API_KEY
    printf '\n'
  fi
  export LLM_API_KEY
  uv run --locked python deploy/check_assets.py
  uv run --locked uvicorn intentpay.api:app --host 127.0.0.1 --port 8001 &
  server=$!
  trap 'kill "$server" 2>/dev/null || true' EXIT
  for attempt in {1..30}; do
    kill -0 "$server"
    curl --noproxy '*' -fsS http://127.0.0.1:8001/health >/dev/null 2>&1 && break
    sleep 1
  done
  uv run --locked python deploy/smoke.py http://127.0.0.1:8001
  wait "$server"
)
