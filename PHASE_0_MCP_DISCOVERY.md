# Verion IntentPay · Phase 0

5 декабря 2026 года. Подключение и контракт конкурсного MCP подтверждены. Повторный живой прогон запросов чтения после исправления клиента ещё не выполнен.

## Фактический результат

Живой запуск пользователя в обычном терминале Ubuntu прошёл на Python 3.12 с MCP SDK 1.30.0. Все три переменные `YOOKASSA_*` присутствовали. Использовался конкурсный адрес `https://mcp.yookassa.ru/hackathon` со Streamable HTTP и Bearer-авторизацией. Снимок [`artifacts/tools.json`](artifacts/tools.json) записан 5 декабря 2026 года в 09:21:52 UTC. В нём девять инструментов со входными и выходными схемами JSON Schema 2020-12.

| Операция | Результат | Задержка |
|---|---|---:|
| `initialize` | OK, согласована версия `2025-11-25` | 333,701 мс |
| `tools/list` | OK, получены 9 инструментов | 551,215 мс |
| `get_payments_list` | Локальный пропуск `not_advertised` | — |
| `get_refunds_list` | Локальный пропуск `not_advertised` | — |

Первый клиент использовал имена из публичного справочника. Конкурсный сервер объявил списки как `get_payments` и `get_refunds`. Клиент проверил имена по каталогу перед `tools/call`, пометил оба пропуска и вернул `ok: false`. Серверные ошибки и задержки чтения в этом прогоне отсутствуют, поскольку оба вызова пропущены. Значения времени получены из отчёта пользователя, а версия и состав инструментов сверены со снимком.

## Девять инструментов из конкурсного снимка

| Точное имя | Назначение | Обязательные входы | Остальные входы |
|---|---|---|---|
| `create_payment` | Создать платёж и получить его данные | `amount: object` | `description: string` до 128 символов, `gateway_id: string`, `payment_method_id: string`, `receipt: object`, `save_payment_method: string` |
| `get_payment` | Прочитать платёж по ID | `id: string`, 36 символов | — |
| `get_payments` | Получить список платежей | — | `created_at_gte`, `created_at_lte`, `cursor`, `payment_method`, `status` типа `string`, `limit: integer` |
| `create_invoice` | Создать счёт на оплату | `amount: object`, `cart: array<object>`, `expires_at: string` в формате `date-time` | `description: string` до 128 символов, `gateway_id: string`, `receipt: object` |
| `get_invoice` | Прочитать счёт по ID | `id: string`, 39 символов | — |
| `create_refund` | Создать возврат платежа и получить его данные | `amount: object`, `payment_id: string` из 36 символов | `description: string` до 250 символов, `receipt: object` |
| `get_refunds` | Получить список возвратов | — | `created_at_gte`, `created_at_lte`, `cursor`, `payment_id`, `status` типа `string`, `limit: integer` |
| `get_refund` | Прочитать возврат по ID | `id: string`, 36 символов | — |
| `get_receipts` | Получить список чеков | — | `created_at_gte`, `created_at_lte`, `cursor`, `payment_id`, `refund_id`, `status` типа `string`, `limit: integer` |

- Денежный объект `amount` требует `currency: string` и `value: string`. Элемент `cart` требует `description: string`, `price: object` с денежными полями и `quantity: number`. Дополнительно допустим `discount_price: object` с той же денежной структурой. Описание `gateway_id` требует его при нескольких субаккаунтах. Схема сопоставляет поле с заголовком через `x-mcp-header: Gateway-Id`.
- Если передаётся `receipt`, схема требует `customer: object`, `internet: boolean`, `items: array<object>` и `tax_system_code: integer` от 1 до 6. Описание требует один контакт `customer.email` или `customer.phone`. До 100 позиций, для каждой требуются `amount: object`, `description: string`, `measure: string`, `payment_mode: string`, `payment_subject: string`, `quantity: number` и `vat_code: integer` от 1 до 12.
- У трёх списков `limit` от 1 до 100, описание указывает значение по умолчанию 10. Фильтры дат имеют формат `date-time`. Следующая страница запрашивается с `cursor`, в который передаётся `next_cursor` из ответа. Фильтры `payment_id` и `refund_id`, где они объявлены, требуют 36 символов.

## Выходные схемы и возможности

| Категория | Что объявлено конкурсным сервером |
|---|---|
| Платежи | Создание, чтение по ID и список. Объект платежа требует `amount`, `created_at`, `id`, `status`. Опциональны `confirmation_url`, `description`, `payment_method` и `payment_method_id` |
| Счета | Создание и чтение по ID. Объект счёта требует `amount`, `id`, `status`. Опциональны `url`, `description`, `expires_at` и `payment_details` с `id` и `status` связанного платежа |
| Возвраты | Создание, чтение по ID и список. Объект возврата требует `amount`, `created_at`, `id`, `payment_id`, `status`. Опционально `description` |
| Чеки | Чтение списка через `get_receipts`. Чек требует `id`, `items`, `status`, `type`. Возможны идентификаторы платежа и возврата, реквизиты фискального документа и дата регистрации. Данные для формирования чека принимают `create_payment`, `create_invoice` и `create_refund` через `receipt`. Отдельного инструмента `create_receipt` в каталоге нет |
| Сохранение способа и повторная оплата | Вход `create_payment.save_payment_method` имеет тип `string`. Описание перечисляет `required`, `optional`, `none`. Для оплаты сохранённым способом предусмотрен `create_payment.payment_method_id: string`. Поле `payment_method_id` также объявлено в выходе платежа |

Выходы списков требуют `items: array` и допускают `next_cursor: string`. В таблице приведены заявления из схем. Создание платежей, счетов, возвратов, фактическое формирование чека, сохранение способа и повторные списания не проверялись вызовами.

Конкурсный снимок отличается от публичного справочника именами списков и входным курсором. В нём также объявлены создание возврата, чтение чеков, поля фискализации и сохранения способа оплаты. При реализации для конкурсного магазина источником контракта служит его `tools/list`. [Основы MCP ЮKassa](https://yookassa.ru/developers/payment-acceptance/integration-scenarios/mcp-server/basics), [публичный справочник инструментов](https://yookassa.ru/developers/payment-acceptance/integration-scenarios/mcp-server/tools)

## Повторный живой прогон в Ubuntu

Из терминала, где уже загружены конкурсные переменные окружения:

```bash
cd ~/projects/verion-intentpay && mkdir -p artifacts && uv run --locked --python 3.12 python yookassa_mcp.py --negative > artifacts/discovery.json
```

Клиент выполняет `initialize`, `tools/list` и по одному запросу `{"limit": 1}` к `get_payments`, `get_refunds`, `get_receipts`. Опция `--negative` добавляет `get_payment` с `{}` для проверки обязательного `id`. Отклонение фиксируется как результат инструмента с `isError` или как JSON-RPC `-32602`, если сервер использует одну из этих форм. Можно добавить `--invoice-id` с известным ID тестового счёта для отдельного чтения.

Отчёт запуска содержит времена, форму ответа и коды ошибок без содержимого транзакций и текста ошибок. Снимок схем обновляется атомарно после полного `tools/list`. Клиент разрешает только известные инструменты чтения, объявленные текущей сессией, и ограничивает HTTP точным конкурсным URL.

Исправленный клиент проверен локально через MCP SDK 1.30.0 с подменённым HTTP-транспортом и сохранёнными схемами. Проверка подтвердила три запроса списка, обработку тестовой ошибки `-32602` и блокировку вызова `create_refund`. Ответы на запросы чтения в этой проверке синтетические.

## Рекомендации для IntentPay

Для корзины начать с `create_invoice` и `get_invoice`, для одной суммы использовать `create_payment` и `get_payment`. Источник суммы и состава заказа — каталог магазина, расчёт выполняет код с `Decimal`. Привязывать токен, сессию и объекты к магазину. Подтверждение человека должно относиться к конкретному магазину, заказу, сумме и действию. Сохранять неопределённое состояние при сбое финансового вызова, сверять статус и запрашивать отдельное подтверждение для повтора.
