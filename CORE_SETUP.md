# Verion IntentPay · Phase 1

IntentPay сохраняет структурированные покупательские намерения с согласия покупателя. Изменение товара или доступного остатка автоматически пересчитывает актуальные намерения этого магазина. API возвращает новую версию предложения и событие, по которому будущий React-клиент сможет показать покупателю, что комплект вошёл в бюджет.

## Запуск в Ubuntu

```bash
cd ~/projects/verion-intentpay
uv sync --locked --python 3.12
```

Следующий блок создаёт `.env.demo` с отдельными демо-ключами и правами 0600 при первом запуске. При повторном запуске он использует существующий файл. Режим запускает каталог, намерения и API с отключёнными LLM и платежами.

```bash
uv run --locked python - <<'PY'
import json
import os
import secrets
import shlex

try:
    fd = os.open(".env.demo", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
except FileExistsError:
    raise SystemExit(0)
access = {
    shop: {"admin": secrets.token_hex(24), "buyers": {"demo": secrets.token_hex(24)}}
    for shop in ("studio", "brew")
}
with os.fdopen(fd, "w", encoding="utf-8") as file:
    file.write("export INTENTPAY_ACCESS_JSON=" + shlex.quote(json.dumps(access)) + "\n")
PY
source .env.demo
unset LLM_BASE_URL LLM_MODEL LLM_API_KEY INTENTPAY_PAYMENT_STORE INTENTPAY_TEST_SHOP_ID
export INTENTPAY_ENABLE_PAYMENTS=0 INTENTPAY_PUBLIC_DEMO=0 INTENTPAY_DEMO_PAYMENT_LIMIT=0
export INTENTPAY_DB=data/intentpay.sqlite3
uv run --locked uvicorn intentpay.api:app --host 127.0.0.1 --port 8000
```

Для демо с агентом после `source .env.demo` и отключения платёжного режима задайте все три переменные модели и запустите Uvicorn снова:

```bash
export LLM_BASE_URL=https://ai.reg.cloud/v1
export LLM_MODEL=deepseek-v4.1-flash
read -rsp 'LLM_API_KEY: ' LLM_API_KEY
printf '\n'
export LLM_API_KEY
uv run --locked uvicorn intentpay.api:app --host 127.0.0.1 --port 8000
```

OpenAPI и интерактивная документация доступны на `http://127.0.0.1:8000/docs`. Тесты запускаются командой `uv run --locked python -m unittest discover -s tests -v`.

| Переменные | Требования при запуске |
|---|---|
| `INTENTPAY_ACCESS_JSON` | Обязательный JSON-объект хотя бы с одним магазином. Каждый магазин содержит `admin`, непустую карту `buyers` и может содержать `name`. Идентификаторы магазинов и покупателей состоят из строчных латинских букв, цифр, дефисов или подчёркиваний, длина 1–64. Все токены глобально уникальны, 24–512 ASCII-букв или цифр |
| `INTENTPAY_DB` | Необязательный путь к файлу SQLite, по умолчанию `data/intentpay.sqlite3` |
| `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` | Для запуска без модели оставьте все три пустыми или незаданными. Если задана хотя бы одна, нужны все три. Удалённый URL использует HTTPS, локальный loopback может использовать HTTP. В URL допустим путь API (например, `/v1`). Ключ состоит из печатных ASCII-символов без пробелов |
| `INTENTPAY_ENABLE_PAYMENTS` | Необязательный флаг. По умолчанию и при `0` финансовые записи отключены. `1` требует настройки привязки тестового магазина |
| `INTENTPAY_PAYMENT_STORE`, `INTENTPAY_TEST_SHOP_ID`, `YOOKASSA_SHOP_ID`, `YOOKASSA_MCP_URL`, `YOOKASSA_MCP_TOKEN` | Нужны при явной привязке магазина к MCP или при `INTENTPAY_ENABLE_PAYMENTS=1`. Магазин должен быть в `INTENTPAY_ACCESS_JSON`, оба ID ЮKassa должны совпадать, URL должен быть точным конкурсным адресом, токен должен соответствовать формату Bearer. Учётные данные ЮKassa без привязки сами по себе не активируют платёжный контур |

В `INTENTPAY_ACCESS_JSON` можно добавить новый магазин с отдельными ключами, необязательным `name` и картой `buyers` вида `идентификатор: ключ`. При старте для него создаётся каталог. Демо-каталоги `studio` и `brew` заполняются синтетическими товарами один раз, изменения сохраняются после перезапуска. Администратор магазина обновляет каталог и видит его аудит. Покупатель работает со своими намерениями, заказами и событиями.

## Демонстрация без финансовых вызовов

Во втором терминале подключите тот же файл с ключами. Для первого прогона нужен начальный каталог со стоимостью интерфейса 9 500 ₽. При повторной демонстрации можно восстановить цену через тот же `PUT` или запустить приложение с новым файлом `INTENTPAY_DB`.

```bash
cd ~/projects/verion-intentpay
source .env.demo
BASE=http://127.0.0.1:8000/v1/stores/studio
BUYER_TOKEN=$(.venv/bin/python -c 'import json,os; print(json.loads(os.environ["INTENTPAY_ACCESS_JSON"])["studio"]["buyers"]["demo"])')
ADMIN_TOKEN=$(.venv/bin/python -c 'import json,os; print(json.loads(os.environ["INTENTPAY_ACCESS_JSON"])["studio"]["admin"])')
CHAT=$(curl -fsS "$BASE/chat" -H "Authorization: Bearer $BUYER_TOKEN" -H 'Content-Type: application/json' \
  -d '{"message":"Нужны два микрофона, аудиоинтерфейс и два комплекта наушников для записи подкастов на двух человек. Бюджет 25000 рублей. Если комплект дороже, согласен сохранить намерение.","allow_save":true}')
INTENT_ID=$(printf '%s' "$CHAT" | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["saved_intent"]["id"])')
curl -fsS "$BASE/intents/$INTENT_ID" -H "Authorization: Bearer $BUYER_TOKEN"
```

Если LLM не настроена или недоступна, создать то же структурированное намерение можно через публичный API покупателя с явным согласием.

```bash
INTENT=$(curl -fsS "$BASE/intents" -H "Authorization: Bearer $BUYER_TOKEN" -H 'Content-Type: application/json' \
  -d '{"consent":true,"criteria":{"budget_minor":2500000,"needs":[{"role":"microphone","quantity":2},{"role":"interface","quantity":1,"min_capacity":2},{"role":"headphones","quantity":2}]}}')
INTENT_ID=$(printf '%s' "$INTENT" | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["id"])')
```

Начальный комплект стоит **27 500 ₽**. Обновление цены до 6 500 ₽ делает его доступным за **24 500 ₽**. Один вход у более дешёвого интерфейса недостаточен. Микрофон USB из другой группы совместимости также не входит в комплект.

```bash
curl -fsS -X PUT "$BASE/catalog/interface-2" -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Аудиоинтерфейс с двумя входами XLR и двумя выходами для наушников","role":"interface","family":"xlr","capacity":2,"unit_price_minor":650000,"stock":5}'
OFFER=$(curl -fsS "$BASE/intents/$INTENT_ID" -H "Authorization: Bearer $BUYER_TOKEN")
printf '%s\n' "$OFFER"
curl -fsS "$BASE/events" -H "Authorization: Bearer $BUYER_TOKEN"
OFFER_VERSION=$(printf '%s' "$OFFER" | .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["offer"]["version"])')
ORDER=$(curl -fsS "$BASE/intents/$INTENT_ID/confirm" -H "Authorization: Bearer $BUYER_TOKEN" \
  -H 'Content-Type: application/json' -d "{\"confirmed\":true,\"offer_version\":$OFFER_VERSION}")
printf '%s\n' "$ORDER"
```

Подтверждение создаёт заказ `confirmed` в SQLite. Следующий вызов оплаты выделен в отдельный маршрут. API для frontend также включает поиск и проверку наличия, расчёт предложения, просмотр и отмену намерения, события с курсором `after`, просмотр заказа и обновление статуса.

## Платёжный контур

Для живого теста требуется отдельное явное разрешение. После разрешения оператор связывает один магазин IntentPay с конкурсным тестовым магазином через `INTENTPAY_PAYMENT_STORE`, указывает тот же тестовый ID в `INTENTPAY_TEST_SHOP_ID` и `YOOKASSA_SHOP_ID`, загружает `YOOKASSA_MCP_URL=https://mcp.yookassa.ru/hackathon` и токен. Настройка записей включается через `INTENTPAY_ENABLE_PAYMENTS=1`. Принадлежность токена тестовому магазину проверяет оператор при выдаче реквизитов.

- `POST /v1/stores/{store_id}/orders/{order_id}/pay` повторно рассчитывает предложение, проверяет версию, фиксирует резерв и право на единственную попытку отправки, затем вызывает `create_payment`. В запрос идёт сумма в RUB с двумя знаками после точки и описание с ID заказа. Модель не участвует в этом вызове.
- `POST /v1/stores/{store_id}/orders/{order_id}/refresh` вызывает чтение `get_payment` для сохранённого ID. Сервис сверяет ID, валюту и сумму. Фактический `succeeded` переводит заказ в `paid`, `canceled` освобождает резерв. Для неопределённого результата без ID требуется ручная сверка по описанию заказа и учётной записи тестового магазина.
- При тайм-ауте или несоответствии ответа заказ блокирует повторную отправку. Если процесс остановлен после фиксации `dispatching`, попытка тоже остаётся заблокированной. Серверный ключ идемпотентности в контракте MCP не объявлен, поэтому защита построена на транзакции SQLite.

Повторная безопасная сверка MCP без создания платежей:

```bash
mkdir -p artifacts
uv run --locked --python 3.12 python yookassa_mcp.py --negative > artifacts/discovery.json
```
