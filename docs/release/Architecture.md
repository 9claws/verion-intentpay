# Архитектурные схемы

```mermaid
flowchart LR
    UI["Покупатель или администратор"] --> HTTP["React · Caddy · HTTPS"]
    HTTP --> API["FastAPI · права и сессия"]
    API --> A["Агент · выбор действий"]
    A --> L["LLM-адаптер · DeepSeek через REG.Cloud"]
    A --> T["Поиск, наличие, расчёт и выбор исходного предложения"]
    T --> DB["SQLite · изоляция магазина и покупателя"]
    API --> R["Запись каталога пересчитывает сохранённые предложения"]
    R --> DB
    API --> G["Transaction Guard · версия, сумма, согласие, резерв"]
    G --> DB
    G --> MCP["Конкурсный MCP ЮKassa"]
```

```mermaid
sequenceDiagram
    participant A as Агент
    participant L as LLM-адаптер
    participant D as DeepSeek
    A->>L: Запрос раунда с историей и инструментами
    L->>D: Лимит 1 024 токена
    D-->>L: Результат с finish_reason и usage
    L-->>A: Ответ и безопасные метаданные
    alt length и повтор доступен
        Note over A: Обрезанный вывод не выполняется
        A->>L: Повтор того же раунда с лимитом 2 048
        L->>D: Запрос с увеличенным лимитом
        D-->>L: Ответ и счётчики
        L-->>A: Результат повтора
    end
    alt Ответ завершён
        A->>A: Проверка инструментов и условий
    else Обрыв сохраняется
        A-->>A: Диагностика, API возвращает HTTP 502
    end
```

```mermaid
sequenceDiagram
    actor B as Покупатель
    participant A as IntentPay
    participant M as MCP ЮKassa
    participant P as Платёжная страница
    B->>A: Подтверждает сумму и текущую версию
    A->>A: Создаёт заказ и фиксирует одну попытку
    A->>M: create_payment
    alt Получена платёжная ссылка
        M-->>A: ID и ссылка
        A-->>B: Переход к оплате
        B->>P: Оплачивает
        A->>M: get_payment
        M-->>A: ID, валюта, сумма и статус
        A->>A: Сверяет параметры и фиксирует succeeded
    else Исход неизвестен
        A->>A: Сохраняет резерв и блокирует повтор
    end
```
