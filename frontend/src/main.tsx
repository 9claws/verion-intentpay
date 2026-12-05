import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import {
  api, ApiError, chatHistory, money, roleLabel, statusLabel, toolLabel, type ChatHistory,
  type ChatResult, type Criteria, type Intent, type Offer, type Order, type Product,
  type ProductInput, type StoreOverview, type Shop, type ToolStep, type Workspace,
} from "./api";
import { pollWhileVisible, sectionResource } from "./refresh";
import { parseAnswer } from "./answer";
import "./style.css";

const routes = ["overview", "agent", "intents", "catalog", "orders", "integrations"] as const;
type Page = typeof routes[number];
const labels: Record<Page, string> = {
  overview: "Обзор", agent: "Умный помощник", intents: "Отложенные покупки", catalog: "Каталог",
  orders: "Заказы и платежи", integrations: "Интеграции",
};
const marks: Record<Page, string> = {
  overview: "▦", agent: "✦", intents: "◎", catalog: "▤", orders: "◇", integrations: "⊞",
};
const demoPrompt: Record<string, string> = {
  studio: "Подбери оборудование для записи подкастов на двух человек. Нужны два микрофона, аудиоинтерфейс и две пары наушников. Бюджет 25 000 ₽. Убедись, что всё работает вместе, и предложи другие варианты, если они есть.",
  brew: "Подбери комплект для приготовления кофе на двоих: воронку, фильтры и ручную кофемолку. Бюджет 7 000 ₽. Проверь совместимость.",
};
const sampleCriteria: Criteria = { budget_minor: 2500000, needs: [
  { role: "microphone", quantity: 2 },
  { role: "interface", quantity: 1, min_capacity: 2 },
  { role: "headphones", quantity: 2 },
] };
const catalogPageSize = 20;
const messagesForEvent: Record<string, string> = {
  intent_saved: "Покупка отложена", intent_assessed: "Цена предложения проверена",
  intent_canceled: "Отслеживание остановлено", catalog_product_updated: "Каталог обновлён",
  offer_confirmed: "Предложение подтверждено", payment_dispatching: "Готовим ссылку для оплаты",
  payment_awaiting_payment: "Заказ ждёт оплаты", payment_unknown: "Уточняем статус оплаты",
  payment_paid: "ЮKassa подтвердила оплату", payment_canceled: "ЮKassa подтвердила отмену",
};

function initialPage(): Page {
  const page = window.location.hash.slice(1);
  return routes.includes(page as Page) ? page as Page : "agent";
}
function Status({ state }: { state: string }) {
  return <span className={"status " + state}>{statusLabel[state] ?? "Уточняем статус"}</span>;
}
function Notice({ children, error = false }: { children: ReactNode; error?: boolean }) {
  return <div className={"notice" + (error ? " error" : "")} role={error ? "alert" : "status"}>{children}</div>;
}
function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}
function ErrorText(error: unknown) {
  return error instanceof ApiError ? error.message : "Не получилось выполнить действие. Попробуйте ещё раз.";
}
function OfferCard({ offer, label, previous = null }: { offer: Offer; label?: string; previous?: number | null }) {
  const change = previous !== null && offer.amount_minor !== null ? previous - offer.amount_minor : 0;
  const excludedLabel = { capacity: "Не подходит по характеристикам", stock: "В наличии меньше, чем нужно", family: "Подходит к другому комплекту" };
  return <section className="offer">
    <div className="offer-head"><div className="eyebrow">{label ?? "Подобранный комплект"}</div><Status state={offer.state}/></div>
    {offer.criteria && <details className="alternatives" open>
      <summary>Условия подбора · бюджет {money(offer.criteria.budget_minor)}</summary>
      <ul>{offer.criteria.needs.map(need => <li key={need.role}>
        {roleLabel[need.role] ?? need.role} — {need.quantity} шт.
        {(need.min_capacity ?? 1) > 1 && ` · вместимость или число подключений от ${need.min_capacity}`}
      </li>)}</ul>
    </details>}
    <div className="offer-price">
      <div className="offer-total">{offer.amount_minor === null ? "Цена пока неизвестна" : money(offer.amount_minor)}</div>
      {change !== 0 && <span className="previous-price">Было {change > 0 ? <del>{money(previous)}</del> : money(previous)}</span>}
      {change > 0 && <span className="saving">Экономия {money(change)}</span>}
    </div>
    {!!offer.lines.length && <ul className="offer-lines">
      {offer.lines.map(line => <li key={line.sku}><span>{line.name}<small>{line.quantity} шт. × {money(line.unit_price_minor)}</small></span><strong>{money(line.quantity * line.unit_price_minor)}</strong></li>)}
    </ul>}
    {!!offer.alternatives?.length && <details className="alternatives"><summary>Другие подходящие комплекты</summary>
      {offer.alternatives.map((alternative, index) => <p key={index}>{alternative.lines.map(line => line.name).join(" · ")} <strong>{money(alternative.amount_minor)}</strong></p>)}
    </details>}
    {!!offer.excluded?.length && <details className="alternatives"><summary>Почему другие товары не подошли</summary>
      {offer.excluded.map(item => <p key={item.sku}>{item.name} · {excludedLabel[item.reason]}</p>)}
    </details>}
  </section>;
}
function ToolLog({ steps, usage, reported }: { steps: ToolStep[]; usage: ChatResult["usage"]; reported: number }) {
  if (!steps.length) return null;
  const stepLabel = (step: ToolStep) => {
    if (step.name === "calculate_offer" && step.result && typeof step.result === "object" && "purpose" in step.result) {
      return step.result.purpose === "alternative" ? "Проверка варианта с другими условиями" : "Расчёт по условиям покупки";
    }
    return toolLabel[step.name] ?? "Проверка данных";
  };
  return <details className="tool-log">
    <summary className="tool-title"><strong>Как помощник подобрал товары</strong></summary>
    <ol className="tool-steps">{steps.map((step, index) => <li key={index}>
      {stepLabel(step)}{!step.ok && " — не удалось завершить"}
    </li>)}</ol>
    <details className="tool-technical">
    <summary>Технические данные подбора</summary>
    {reported > 0 && <small className="token-count">{usage.prompt_tokens} входных · {usage.completion_tokens} выходных токенов</small>}
    {steps.map((step, index) => <details className="tool" key={index}>
      <summary><span className="step-n">{step.step ?? index + 1}</span><span>{step.name}</span><span className={step.ok ? "tool-ok" : "tool-error"}>{step.ok ? "Выполнено" : "Ошибка"}</span></summary>
      <pre>{JSON.stringify(step.result, (key, value) => key === "sku" ? undefined : value, 2)}</pre>
    </details>)}
    </details>
  </details>;
}

function Answer({ message }: { message: string }) {
  return <div className="reply-copy">{parseAnswer(message).map((block, index) => {
    const rows = block.rows.map(row => row.map(({ kind, text }, part) => {
      if (kind === "strong") return <strong key={part}>{text}</strong>;
      if (kind === "em") return <em key={part}>{text}</em>;
      if (kind === "code") return <code key={part}>{text}</code>;
      return text;
    }));
    if (block.kind === "code") return <pre key={index}>{rows[0]}</pre>;
    if (block.kind === "heading") return <h3 key={index}>{rows[0]}</h3>;
    if (block.kind === "ordered" || block.kind === "bullets") {
      const List = block.kind === "ordered" ? "ol" : "ul";
      return <List key={index}>{rows.map((row, i) => <li key={i}>{row}</li>)}</List>;
    }
    return <p key={index}>{rows.map((row, i) => <span key={i}>{i > 0 && <br/>}{row}</span>)}</p>;
  })}</div>;
}

type Turn = { question: string; reply?: ChatResult; error?: string; errorCode?: string };
type Run = (key: string, operation: () => Promise<void>) => Promise<void>;
function AgentPanel({ shop, model, pending, send, save, openIntents }: {
  shop: Shop; model: string | null; pending: string;
  send: (text: string, history: ChatHistory[], allowSave: boolean) => Promise<ChatResult>;
  save: (criteria: Criteria) => Promise<boolean>; openIntents: () => void;
}) {
  const [message, setMessage] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [saved, setSaved] = useState<number[]>([]);
  const [sending, setSending] = useState(false);
  const [allowSave, setAllowSave] = useState(false);
  async function submit(event: FormEvent) {
    event.preventDefault();
    const question = message.trim();
    if (!question || sending || !model) return;
    const history = chatHistory(turns, question);
    setTurns(current => [...current, { question }]);
    setMessage("");
    setSending(true);
    try {
      const reply = await send(question, history, allowSave);
      setAllowSave(false);
      setTurns(current => [...current.slice(0, -1), { question, reply }]);
    } catch (error) {
      setTurns(current => [...current.slice(0, -1), {
        question, error: ErrorText(error), errorCode: error instanceof ApiError ? error.code : undefined,
      }]);
      setMessage(question);
    } finally { setSending(false); }
  }
  return <div className="agent-grid">
    <section className="panel chat-panel">
      <div className="section-head"><div className="icon-tile">✦</div><div><h2>Помощник по покупкам</h2><p>{shop.name}</p></div><div className="model-chip"><i/> {model ? "На связи" : "Помощник недоступен"}</div></div>
      <div className="chat-body" aria-live="polite">
        {!turns.length && <div className="welcome">
          <div className="welcome-mark">✦</div>
          <h2>Что хотите подобрать?</h2>
          <p>Расскажите, что вам нужно и на какую сумму рассчитываете. Проверим, что есть в наличии и какие товары подойдут друг к другу.</p>
          {demoPrompt[shop.id] && <button className="suggestion" onClick={() => setMessage(demoPrompt[shop.id])}>
            <span>{shop.id === "studio" ? "Оборудование для записи подкастов" : "Всё для кофе дома"}</span><b>↗</b>
          </button>}
        </div>}
        {turns.map((turn, index) => <div className="turn" key={index}>
          <div className="bubble user">{turn.question}</div>
          {turn.error && <Notice error>{turn.error}</Notice>}
          {turn.reply && <div className="reply">
            <div className="reply-by"><span>✦</span> IntentPay</div>
            <Answer message={turn.reply.message}/>
            <ToolLog steps={turn.reply.tool_calls} usage={turn.reply.usage} reported={turn.reply.usage_rounds}/>
            {turn.reply.offer && <OfferCard offer={turn.reply.offer}/>}
            {turn.reply.offer?.criteria && (saved.includes(index) || turn.reply.saved_intent ?
              <button className="button secondary" onClick={openIntents}>Посмотреть отложенную покупку →</button> :
              index === turns.length - 1 && <button className="button primary" disabled={!!pending || sending} onClick={async () => {
                if (turn.reply?.offer?.criteria && await save(turn.reply.offer.criteria)) setSaved(items => [...items, index]);
              }}>Отслеживать предложение</button>
            )}
          </div>}
        </div>)}
        {sending && <div className="working" role="status"><span>✦</span> Смотрим, что есть в магазине…</div>}
      </div>
      {!model && <Notice>Помощник сейчас недоступен. Вы можете посмотреть каталог и отложенные покупки.</Notice>}
      {!!turns.length && <div className="table-actions"><button type="button" className="button secondary"
        disabled={sending} onClick={() => { setTurns([]); setMessage(""); setSaved([]); setAllowSave(false); }}>
        Новая беседа
      </button></div>}
      <form className="composer" onSubmit={submit}>
        <label className="sr-only" htmlFor="prompt">Расскажите, что хотите купить</label>
        <textarea id="prompt" value={message} maxLength={2000} onChange={event => setMessage(event.target.value)} placeholder="Опишите, что хотите купить…" rows={2}/>
        <button type="submit" className="send" disabled={sending || !message.trim() || !model} aria-label="Отправить">↑</button>
        <label className="consent"><input type="checkbox" checked={allowSave} disabled={sending}
          onChange={event => setAllowSave(event.target.checked)}/> Сохранить проверенные условия покупки</label>
      </form>
    </section>
    <aside className="guide panel">
      <h2>Как это работает</h2>
      <ol className="journey">
        <li><span>01</span><div><strong>Поможем подобрать товары</strong><p>Проверим, что товары есть в наличии и подходят друг к другу.</p></div></li>
        <li><span>02</span><div><strong>Запомним, что нужно купить</strong><p>Вы решаете, хотите ли следить за предложением.</p></div></li>
        <li><span>03</span><div><strong>Проверим цену снова</strong><p>Если цены или наличие изменятся, проверим, укладывается ли комплект в бюджет.</p></div></li>
        <li><span>04</span><div><strong>Вы решаете, покупать ли</strong><p>Подтвердите сумму и оплатите заказ через ЮKassa.</p></div></li>
      </ol>
    </aside>
  </div>;
}

const newProduct: ProductInput & { sku: string } = {
  sku: "", name: "", role: "", family: "", capacity: 1, unit_price_minor: 0, stock: 0,
};
function Catalog({ products, editable, update, busy, reprice, query, page, loading, search, flip }: {
  products: Product[]; editable: boolean; update: (sku: string, values: ProductInput) => void; busy: boolean;
  reprice?: () => void;
  query: string; page: number; loading: boolean; search: (query: string) => void; flip: (page: number) => void;
}) {
  const [edit, setEdit] = useState<typeof newProduct | null>(null);
  const [filter, setFilter] = useState(query);
  const [price, setPrice] = useState("");
  function openProduct(product: typeof newProduct) {
    setEdit(product);
    setPrice(product.unit_price_minor ? String(product.unit_price_minor / 100).replace(".", ",") : "");
  }
  const matches = products.slice(0, catalogPageSize);
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!edit) return;
    const { sku, ...values } = edit;
    const [rubles, kopecks = ""] = price.split(/[,.]/);
    update(sku, { ...values, unit_price_minor: Number(rubles) * 100 + Number(kopecks.padEnd(2, "0")) });
  }
  return <div className="stack">
    <section className="panel">
      <div className="section-head"><div className="icon-tile">▤</div><div><h2>Товары магазина</h2><p>Цены и наличие</p></div>
      {editable && <button className="button primary align-right" onClick={() => openProduct(newProduct)}>Добавить товар</button>}</div>
      <form className="table-actions" onSubmit={event => { event.preventDefault(); search(filter.trim()); }}>
        <input className="field" maxLength={100} placeholder="Название или код товара" aria-label="Поиск товара" value={filter} onChange={event => setFilter(event.target.value)}/>
        <button className="button secondary" type="submit">Найти</button>
        {reprice && <button type="button" className="button secondary" disabled={busy || products.some(item => item.sku === "interface-2" && item.unit_price_minor === 650000)} onClick={reprice}>Имитировать скидку до 6 500 ₽</button>}
      </form>
      {!loading && (matches.length ? <div className="table-wrap"><table><thead><tr><th>Товар</th><th>Роль</th><th>Группа</th><th>Цена</th><th>В наличии</th>{editable && <th/>}</tr></thead>
      <tbody>{matches.map(product => <tr key={product.sku}><td><strong>{product.name}</strong>{editable && <small>{product.sku}</small>}</td><td>{roleLabel[product.role] ?? product.role}</td><td>{product.family} · {product.capacity}</td><td>{money(product.unit_price_minor)}</td><td>{product.stock} шт.</td>{editable && <td><button className="text-button" onClick={() => openProduct(product)}>Изменить</button></td>}</tr>)}</tbody></table></div> :
      <Empty>Подходящих товаров пока нет.</Empty>)}
      {!loading && (page > 0 || products.length > catalogPageSize) && <nav className="table-actions" aria-label="Страницы каталога">
        <button className="button secondary" disabled={page === 0} onClick={() => flip(page - 1)}>Назад</button>
        <span>Страница {page + 1}</span>
        <button className="button secondary" disabled={products.length <= catalogPageSize} onClick={() => flip(page + 1)}>Дальше</button>
      </nav>}
    </section>
    {edit && <form className="panel product-form" onSubmit={submit}>
      <div className="section-head"><h2>Карточка товара</h2><button type="button" className="text-button align-right" onClick={() => setEdit(null)}>Закрыть</button></div>
      <div className="form-grid">
        {(["sku", "name", "role", "family"] as const).map(key => <label key={key}>{{ sku: "Код товара", name: "Название", role: "Тип товара", family: "Группа совместимости" }[key]}
          <input required className="field" maxLength={key === "name" ? 120 : 64} pattern={key === "name" ? undefined : "[a-z0-9_\\-]+"} value={edit[key]} onChange={event => setEdit({ ...edit, [key]: event.target.value })}/>
        </label>)}
        <label>Цена, ₽<input className="field" inputMode="decimal" required pattern="[0-9]{1,9}([,.][0-9]{1,2})?" value={price} onChange={event => setPrice(event.target.value)} placeholder="6 500"/></label>
        {(["stock", "capacity"] as const).map(key => <label key={key}>{{ stock: "Количество в наличии", capacity: "Число каналов или ёмкость" }[key]}
          <input type="number" step={1} required className="field" min={key === "stock" ? 0 : 1} max={key === "capacity" ? 64 : undefined} value={edit[key]} onChange={event => setEdit({ ...edit, [key]: Number(event.target.value) })}/>
        </label>)}
      </div>
      <button className="button primary" disabled={busy}>Сохранить товар</button>
    </form>}
  </div>;
}

function Intents({ intents, demoStudio, busy, reprice, confirm, cancel }: {
  intents: Intent[]; demoStudio: boolean; busy: boolean; reprice: () => void;
  confirm: (intent: Intent, version: number) => void; cancel: (intent: Intent) => void;
}) {
  const [selected, setSelected] = useState<{ id: string; version: number } | null>(null);
  if (!intents.length) return <section className="panel"><Empty>Пока нет отложенных покупок. Сохраните предложение помощника, чтобы следить за ценой.</Empty></section>;
  return <div className="cards">
    {intents.map(intent => {
      const currentVersion = intent.offer.version ?? 0;
      const confirming = selected?.id === intent.id && selected.version === currentVersion;
      return <section className="panel intent-card" key={intent.id}>
        <div className="section-head"><div className="icon-tile">◎</div><div><h2>{intent.criteria.needs.map(item => roleLabel[item.role] ?? item.role).join(" · ")}</h2><p>Бюджет {money(intent.criteria.budget_minor)}</p></div><Status state={intent.state}/></div>
        <OfferCard offer={intent.offer} label="Предложение сейчас" previous={intent.previous_amount_minor}/>
        <div className="intent-actions">
          {demoStudio && intent.state === "over_budget" && <button className="button secondary" onClick={reprice} disabled={busy}>Имитировать скидку</button>}
          {intent.state === "ready" && (!confirming ? <button className="button primary" disabled={busy} onClick={() => setSelected({ id: intent.id, version: currentVersion })}>Оформить заказ →</button> :
            <><button className="button primary" disabled={busy} onClick={() => confirm(intent, currentVersion)}>Подтвердить {money(intent.offer.amount_minor)}</button>
            <button className="text-button" onClick={() => setSelected(null)}>Назад</button></>)}
          {["ready", "over_budget", "unavailable"].includes(intent.state) && <button className="text-button muted" disabled={busy} onClick={() => {
            if (window.confirm("Перестать следить за этим предложением?")) cancel(intent);
          }}>Перестать отслеживать</button>}
        </div>
      </section>;
    })}
  </div>;
}

function Orders({ rows, shop, busy, pay, refresh }: {
  rows: Order[]; shop: Shop; busy: boolean; pay: (order: Order) => void; refresh: (order: Order) => void;
}) {
  if (!rows.length) return <section className="panel"><Empty>Пока нет заказов. Подтвердите предложение, чтобы оформить покупку.</Empty></section>;
  return <div className="cards">{rows.map(order => <section key={order.id} className="panel order-card">
    <div className="section-head"><div className="icon-tile">◇</div><div><h2>Заказ № {order.id.slice(0, 8).toUpperCase()}</h2></div><Status state={order.state}/></div>
    <div className="order-main">
      <div className="order-price">{money(order.amount_minor)}</div>
      {order.provider_status && <details className="payment-details"><summary>Данные ЮKassa</summary><small>Статус: {order.provider_status}</small></details>}
      {order.state === "unknown" && <Notice>{order.provider_id
        ? "Результат оплаты пока неизвестен. Проверьте статус этого заказа."
        : "Результат оплаты пока неизвестен. Обратитесь в магазин и сообщите номер заказа."}</Notice>}
      {order.state === "dispatching" && <Notice>Готовим ссылку для оплаты. Это может занять несколько секунд.</Notice>}
      {order.state === "confirmed" && shop.role === "buyer" && (shop.payments ?
        <button className="button primary" disabled={busy} onClick={() => {
          if (window.confirm("Создать тестовый платёж на " + money(order.amount_minor) + "?")) pay(order);
        }}>Создать тестовый платёж</button> : <Notice>В демо можно оформить заказ. Оплата пока недоступна.</Notice>)}
      {order.confirmation_url && order.state === "awaiting_payment" && shop.role === "buyer" &&
        <a className="button primary" href={order.confirmation_url} target="_blank" rel="noopener noreferrer">Открыть ЮKassa ↗</a>}
      {order.provider_id && ["awaiting_payment", "unknown"].includes(order.state) && shop.role === "buyer" &&
        <button className="button secondary" disabled={busy} onClick={() => refresh(order)}>Проверить статус</button>}
    </div>
  </section>)}</div>;
}

function Overview({ summary }: { summary: StoreOverview | null }) {
  if (!summary) return <div className="panel"><Empty>Статистика магазина пока недоступна.</Empty></div>;
  const stats = [
    { label: "Отложенные покупки", value: summary.tracked, detail: "Покупки, за которыми сейчас следят" },
    { label: "Потенциальная сумма", value: money(summary.potential_minor),
      detail: summary.priced ? "По текущим ценам комплектов" : "Пока нет покупок с известной ценой" },
    { label: "Предложения стали доступны", value: summary.recovered, detail: "Покупки, для которых нашёлся комплект в бюджете" },
    { label: "Заказы подтверждены", value: summary.confirmed, detail: "Все заказы, которые подтвердили покупатели" },
    { label: "Заказы оплачены", value: summary.paid, detail: "Оплату подтвердила ЮKassa" },
  ];
  return <div className="stack">
    <div className="metrics">{stats.map(stat => <section key={stat.label} className="metric panel">
      <span>{stat.label}</span><strong>{stat.value}</strong><small>{stat.detail}</small>
    </section>)}</div>
    <section className="panel">
      <div className="section-head"><div className="icon-tile">◎</div><div><h2>Последние события</h2></div></div>
      {summary.activity.length ? <ul className="activity-list">{summary.activity.map(event => <li key={event.sequence}>
        <span className="activity-dot"/><div><strong>{messagesForEvent[event.kind] ?? "Событие магазина"}</strong>
        <small>{event.entity_id.slice(0, 8)}{typeof event.detail.amount_minor === "number" ? " · " + money(event.detail.amount_minor) : ""}</small></div>
        <time dateTime={event.created_at}>{new Date(event.created_at).toLocaleString("ru-RU")}</time>
      </li>)}</ul> : <Empty>Пока нет событий. Здесь появятся изменения цен, новые предложения и заказы.</Empty>}
    </section>
  </div>;
}

function Integrations({ workspace, loggedIn, login, reset, busy }: {
  workspace: Workspace; loggedIn: boolean; login: (token: string) => Promise<boolean>; reset: () => void; busy: boolean;
}) {
  const [value, setValue] = useState("");
  return <div className="stack">
    <div className="cards">
      <section className="panel integration"><div className="icon-tile">✦</div><h2>Языковая модель</h2><p>{workspace.llm ?? "Модель не настроена"}</p><small>OpenAI-compatible API · параметры на сервере</small></section>
      <section className="panel integration"><div className="icon-tile">◇</div><h2>ЮKassa MCP</h2><p>{workspace.mcp ? "Тестовый магазин настроен" : "Тестовый магазин не подключён"}</p><small>Streamable HTTP · оплата после подтверждения покупателем</small></section>
    </div>
    <section className="panel integration">
      <h2>Доступ к магазину</h2>
      <p>Войдите с ключом, который выдал владелец магазина. Администратор может добавлять товары и менять цены в каталоге.</p>
      <form className="login-form" onSubmit={async event => { event.preventDefault(); if (await login(value.trim())) setValue(""); }}>
        <label className="sr-only" htmlFor="access">Ключ доступа</label><input id="access" className="field" type="password" autoComplete="off" maxLength={512} value={value} onChange={event => setValue(event.target.value)} placeholder="Ключ доступа"/>
        <button className="button primary" disabled={busy || !value.trim()}>Войти в магазин</button>
        {loggedIn && <button className="button secondary" type="button" onClick={reset}>Выйти</button>}
      </form>
    </section>
  </div>;
}

const descriptions: Record<Page, string> = {
  overview: "Отложенные покупки, предложения и подтверждённые оплаты магазина.",
  agent: "Поможем подобрать товары под вашу задачу и бюджет.",
  intents: "Следите за ценами и наличием. Когда комплект подойдёт, оформите заказ.",
  catalog: "Товары, цены и наличие в выбранном магазине.",
  orders: "Смотрите заказы и проверяйте, прошла ли оплата.",
  integrations: "Доступ к магазину, настройки помощника и подключение ЮKassa.",
};
type Data = { products: Product[]; intents: Intent[]; orders: Order[]; overview: StoreOverview | null };
const emptyData: Data = { products: [], intents: [], orders: [], overview: null };

function ShopScreen({ shop, page, go, model, demo, token }: {
  shop: Shop; page: Page; go: (page: Page) => void; model: string | null; demo: boolean; token: string;
}) {
  const base = "/v1/stores/" + encodeURIComponent(shop.id);
  const resource = page === "intents" && shop.role === "admin" ? undefined : sectionResource[page];
  const [data, setData] = useState<Data>(emptyData);
  const [pending, setPending] = useState("");
  const busy = useRef(false);
  const orderReads = useRef(new Set<string>());
  const [notice, setNotice] = useState<{ message: string; error: boolean } | null>(null);
  const [loaded, setLoaded] = useState<string>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [revision, invalidate] = useState(0);
  const [catalogQuery, setCatalogQuery] = useState("");
  const [catalogPage, setCatalogPage] = useState(0);
  const [sample, setSample] = useState<Offer | null>(null);
  const reload = () => invalidate(current => current + 1);

  useEffect(() => {
    if (!resource) return;
    const controller = new AbortController();
    setLoaded(undefined);
    setLoadFailed(false);
    async function read() {
      if (resource === "overview") {
        const overview = await api<StoreOverview>(base + "/overview", token, "GET", undefined, controller.signal);
        if (!controller.signal.aborted) setData(current => ({ ...current, overview }));
      } else if (resource === "intents") {
        const intents = await api<Intent[]>(base + "/intents", token, "GET", undefined, controller.signal);
        if (!controller.signal.aborted) setData(current => ({ ...current, intents }));
      } else if (resource === "catalog") {
        const params = new URLSearchParams({ query: catalogQuery, offset: String(catalogPage * catalogPageSize),
          limit: String(catalogPageSize + 1) });
        const products = await api<Product[]>(base + "/catalog?" + params, token, "GET", undefined, controller.signal);
        if (!controller.signal.aborted) setData(current => ({ ...current, products }));
      } else if (resource === "orders") {
        const orders = await api<Order[]>(base + "/orders", token, "GET", undefined, controller.signal);
        if (!controller.signal.aborted) setData(current => ({ ...current, orders }));
      }
    }
    const load = async (initial: boolean) => {
      try {
        await read();
        if (!controller.signal.aborted) {
          setLoaded(resource);
          setLoadFailed(false);
        }
      }
      catch (error) {
        if (initial && !controller.signal.aborted) {
          setNotice({ message: ErrorText(error), error: true });
          setLoadFailed(true);
        }
      }
    };
    let stop = () => {};
    void load(true).then(() => {
      if (!controller.signal.aborted && (resource === "overview" || resource === "intents")) {
        stop = pollWhileVisible(() => load(false), 30000);
      }
    });
    return () => { controller.abort(); stop(); };
  }, [resource, base, token, revision, catalogQuery, catalogPage]);

  const execute: Run = async (key, operation) => {
    if (busy.current) return;
    busy.current = true;
    setPending(key); setNotice(null);
    try { await operation(); }
    catch (error) {
      setNotice({ message: ErrorText(error), error: true });
      if (error instanceof ApiError && error.code === "offer_version_changed") reload();
    } finally { busy.current = false; setPending(""); }
  };
  const demoStudio = demo && shop.id === "studio";
  const reprice = () => { void execute("reprice", async () => {
    const result = await api<{ changed: boolean }>(base + "/demo-reprice", token, "POST");
    if (result.changed) reload();
    setNotice({ message: result.changed ? "Скидка применена. Мы пересчитали отложенные покупки." : "Скидка уже действует.", error: false });
  }); };
  async function save(criteria: Criteria) {
    if (busy.current) return false;
    let success = false;
    await execute("save", async () => {
      await api<Intent>(base + "/intents", token, "POST", { criteria, consent: true });
      setNotice({ message: "Предложение сохранено. Проверим цену, когда изменится каталог.", error: false });
      if (resource === "overview" || resource === "intents") reload();
      success = true;
    });
    return success;
  }
  const updateOrder = useCallback((updated: Order) => {
    setData(current => ({
      ...current, orders: current.orders.map(order => order.id === updated.id ? updated : order),
    }));
  }, []);
  const refreshOrder = useCallback(async (id: string, signal?: AbortSignal) => {
    if (orderReads.current.has(id)) return;
    orderReads.current.add(id);
    try {
      const updated = await api<Order>(base + "/orders/" + id + "/refresh", token, "POST", undefined, signal);
      if (!signal?.aborted) updateOrder(updated);
    } finally { orderReads.current.delete(id); }
  }, [base, token, updateOrder]);
  function changeOrder(order: Order, operation: "pay" | "refresh") {
    void execute(operation, async () => {
      if (operation === "refresh") await refreshOrder(order.id);
      else updateOrder(await api<Order>(base + "/orders/" + order.id + "/pay", token, "POST"));
    });
  }
  const watchId = page === "orders" && shop.role === "buyer" && loaded === "orders"
    ? data.orders.find(order => order.state === "awaiting_payment" && order.provider_id)?.id : undefined;
  useEffect(() => {
    if (!watchId) return;
    const controller = new AbortController();
    const stop = pollWhileVisible(async () => {
      try { await refreshOrder(watchId, controller.signal); }
      catch { /* The last confirmed status remains visible. */ }
    }, 15000);
    return () => { controller.abort(); stop(); };
  }, [watchId, refreshOrder]);
  // Keep the conversation mounted when the buyer visits another section.
  return <>
    {notice && <Notice error={notice.error}>{notice.message}</Notice>}
    {resource && loaded !== resource && (loadFailed ?
      <button className="button secondary" onClick={reload}>Загрузить ещё раз</button> :
      <div className="loading" role="status">Загружаем данные…</div>)}
    {demoStudio && !model && page === "agent" && <section className="panel stack">
      <div><h2>Пример покупки без ИИ</h2>
        <p>Проверим по каталогу комплект для подкаста на двух человек с бюджетом 25 000 ₽.</p></div>
      <button className="button secondary" disabled={!!pending} onClick={() => void execute("sample", async () => {
        setSample(await api<Offer>(base + "/offers/quote", token, "POST", sampleCriteria));
      })}>Рассчитать комплект</button>
      {sample && <><OfferCard offer={sample}/>
        <button className="button primary" disabled={!!pending} onClick={async () => {
          if (await save(sampleCriteria)) { setSample(null); go("intents"); }
        }}>Отслеживать предложение</button></>}
    </section>}
    {shop.role === "buyer" && (!demoStudio || model) && <div hidden={page !== "agent"}>
      <AgentPanel shop={shop} model={model} pending={pending} save={save} openIntents={() => go("intents")}
        send={async (message, history, allow_save) => {
          return api<ChatResult>(base + "/chat", token, "POST", { message, history, allow_save });
        }}/>
    </div>}
    {page === "overview" && loaded === "overview" && <Overview summary={data.overview}/>}
    {page === "agent" && shop.role === "admin" && <Notice>Чтобы воспользоваться помощником, войдите как покупатель.</Notice>}
    {page === "intents" && (shop.role === "buyer" ? loaded === "intents" && <Intents intents={data.intents} demoStudio={demoStudio}
      busy={!!pending} reprice={reprice} cancel={intent => { void execute("cancel", async () => {
        await api(base + "/intents/" + intent.id, token, "DELETE");
        reload();
      }); }} confirm={(intent, version) => { void execute("confirm", async () => {
        await api<Order>(base + "/intents/" + intent.id + "/confirm", token, "POST", { offer_version: version, confirmed: true });
        go("orders");
      }); }}/> : <Notice>Отложенные покупки видит только сам покупатель. Общие показатели есть в обзоре.</Notice>)}
    {page === "catalog" && <Catalog products={data.products} editable={shop.role === "admin"} busy={!!pending}
      loading={loaded !== "catalog"} query={catalogQuery} page={catalogPage} flip={setCatalogPage}
      search={query => { setCatalogPage(0); setCatalogQuery(query); }}
      reprice={demoStudio ? reprice : undefined} update={(sku, values) => { void execute("product", async () => {
        await api(base + "/catalog/" + encodeURIComponent(sku), token, "PUT", values);
        reload();
        setNotice({ message: "Товар сохранён. Мы обновили отложенные покупки.", error: false });
      }); }}/>}
    {page === "orders" && loaded === "orders" && <Orders shop={shop} rows={data.orders} busy={!!pending}
      pay={order => changeOrder(order, "pay")} refresh={order => changeOrder(order, "refresh")}/>}
  </>;
}

function App() {
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [sessionRevision, setSessionRevision] = useState(0);
  const [shopId, setShopId] = useState("");
  const [token, setToken] = useState("");
  const [page, setPage] = useState<Page>(initialPage);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function open(key = "") {
    if (!key) setWorkspace(null);
    setBusy(true); setError("");
    try {
      const result = await api<Workspace>("/v1/workspace", key);
      setSessionRevision(current => current + 1);
      setWorkspace(result); setToken(key); setShopId(result.stores[0]?.id ?? "");
      return true;
    } catch (problem) { setError(ErrorText(problem)); return false; }
    finally { setBusy(false); }
  }
  function go(next: Page) { setPage(next); window.location.hash = next; }
  useEffect(() => {
    void open();
    const listener = () => setPage(initialPage());
    window.addEventListener("hashchange", listener);
    return () => window.removeEventListener("hashchange", listener);
  }, []);
  const shop = workspace?.stores.find(item => item.id === shopId);
  return <div className="app">
    <aside className="sidebar">
      <a className="brand" href="#agent" onClick={() => go("agent")}><span className="brand-mark">V</span><strong>Verion <b>IntentPay</b></strong></a>
      <div className="workspace-picker">
        <label htmlFor="store">Магазин</label>
        <select id="store" value={shopId} onChange={event => setShopId(event.target.value)}>
          {!workspace?.stores.length && <option value="">Не выбран</option>}
          {workspace?.stores.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </div>
      <nav aria-label="Основная навигация">{routes.map(route =>
        <a href={"#" + route} aria-current={page === route ? "page" : undefined} key={route} onClick={() => go(route)}>
          <span aria-hidden="true">{marks[route]}</span>{labels[route]}
        </a>)}</nav>
      <div className="sidebar-foot"><i/>{workspace?.mode === "demo" ? "Демоверсия" : "Магазин"}</div>
    </aside>
    <main>
      <header className="top"><div><span>Магазин</span><b> / </b>{shop?.name ?? "IntentPay"}</div><span className="session-chip">{shop ? shop.role === "admin" ? "Администратор" : "Покупатель" : "Вход"}</span></header>
      <div className="content">
        <div className="page-head"><h1>{labels[page]}</h1><p>{descriptions[page]}</p></div>
        {error && <Notice error>{error} {!workspace && <button className="text-button" onClick={() => void open()}>Повторить</button>}</Notice>}
        {!workspace && !error && <Empty>Открываем магазин…</Empty>}
        {workspace && !shop && page !== "integrations" && <Notice>Войдите в магазин в разделе «Интеграции». <button className="text-button" onClick={() => go("integrations")}>Открыть интеграции →</button></Notice>}
        {shop && workspace && <ShopScreen key={sessionRevision + ":" + shop.id} shop={shop} page={page} go={go} model={workspace.llm} demo={workspace.mode === "demo"} token={token}/>}
        {page === "integrations" && workspace && <Integrations workspace={workspace} loggedIn={!!token} busy={busy} login={open} reset={() => void open()}/>}
      </div>
    </main>
  </div>;
}

createRoot(document.getElementById("root")!).render(<App/>);
