#!/usr/bin/env bash
(
  set -euo pipefail
  cd "$(dirname "$0")/.."
  mode=${1:-catalog}
  case "$mode" in
    catalog)
      unset LLM_BASE_URL LLM_MODEL LLM_API_KEY
      ;;
    ai)
      export LLM_BASE_URL=${LLM_BASE_URL:-https://ai.reg.cloud/v1}
      export LLM_MODEL=${LLM_MODEL:-deepseek-v4.1-flash}
      if [ -z "${LLM_API_KEY:-}" ]; then
        read -rsp 'LLM_API_KEY: ' LLM_API_KEY
        printf '\n'
      fi
      : "${LLM_API_KEY:?Для режима ai нужен ключ модели}"
      export LLM_API_KEY
      ;;
    *)
      printf 'Использование: %s [catalog|ai]\n' "$0" >&2
      exit 2
      ;;
  esac
  uv sync --locked --python 3.12
  npm --prefix frontend ci --ignore-scripts --no-audit --no-fund
  npm --prefix frontend test
  npm --prefix frontend run build
  uv run --locked python -m unittest discover -s tests -v
  export INTENTPAY_PUBLIC_DEMO=1 INTENTPAY_ENABLE_PAYMENTS=0 INTENTPAY_DEMO_PAYMENT_LIMIT=0
  demo_dir=$(mktemp -d)
  export INTENTPAY_DB="$demo_dir/demo.sqlite3"
  unset INTENTPAY_PAYMENT_STORE INTENTPAY_TEST_SHOP_ID INTENTPAY_ACCESS_JSON
  unset YOOKASSA_SHOP_ID YOOKASSA_MCP_URL YOOKASSA_MCP_TOKEN INTENTPAY_RECEIPT_JSON
  trap 'if [[ -n ${server:-} ]]; then kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; fi; rm -rf -- "$demo_dir"' EXIT
  uv run --locked python deploy/check_assets.py
  uv run --locked uvicorn intentpay.api:app --host 127.0.0.1 --port 8001 &
  server=$!
  for attempt in {1..30}; do
    kill -0 "$server"
    curl --noproxy '*' -fsS http://127.0.0.1:8001/health >/dev/null 2>&1 && break
    sleep 1
  done
  uv run --locked python deploy/smoke.py http://127.0.0.1:8001
  wait "$server"
)
