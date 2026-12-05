export type Shop = { id: string; name: string; role: "admin" | "buyer"; payments: boolean };
export type Workspace = { mode: "demo" | "private"; stores: Shop[]; llm: string | null; mcp: boolean };
export type Need = { role: string; quantity: number; min_capacity?: number };
export type Criteria = { budget_minor: number; needs: Need[] };
export type ProductInput = {
  name: string; role: string; family: string; capacity: number; unit_price_minor: number; stock: number;
};
export type Product = ProductInput & { sku: string };
export type Line = { sku: string; name: string; unit_price_minor: number; quantity: number };
export type Offer = {
  state: string; amount_minor: number | null; lines: Line[]; version?: number;
  criteria?: Criteria; alternatives?: { amount_minor: number; lines: Line[] }[];
  excluded?: { sku: string; name: string; reason: "capacity" | "stock" | "family" }[];
};
export type Intent = { id: string; state: string; offer: Offer; criteria: Criteria; previous_amount_minor: number | null };
export type Order = {
  id: string; state: string; intent_id: string; offer_version: number; amount_minor: number;
  confirmation_url: string | null; provider_id: string | null; provider_status: string | null;
};
export type Activity = {
  sequence: number; kind: string; entity_id: string; detail: Record<string, unknown>; created_at: string;
};
export type StoreOverview = {
  tracked: number; priced: number; potential_minor: number; recovered: number;
  confirmed: number; paid: number; activity: Activity[];
};
export type ToolStep = { step: number; round: number; name: string; ok: boolean; result: unknown };
export type ChatResult = {
  message: string; tool_calls: ToolStep[]; usage: { prompt_tokens: number; completion_tokens: number };
  usage_rounds: number;
  saved_intent: Intent | null; offer: Offer | null;
};
export type ChatHistory = { role: "assistant" | "user"; content: string };

export function chatHistory(
  turns: { question: string; reply?: { message: string }; errorCode?: string }[], nextQuestion: string,
): ChatHistory[] {
  const history: ChatHistory[] = [];
  turns.forEach((turn, index) => {
    if (turn.errorCode === "secret_in_agent_context") return;
    if (index === turns.length - 1 && !turn.reply && turn.question === nextQuestion) return;
    history.push({ role: "user", content: turn.question });
    if (turn.reply?.message) history.push({ role: "assistant", content: turn.reply.message.slice(0, 2000) });
  });
  return history.slice(-6);
}

export const errors: Record<string, string> = {
  llm_not_configured: "Помощник пока недоступен. Каталог и отложенные покупки можно открыть без него.",
  llm_unavailable: "Помощник сейчас не отвечает. Попробуйте чуть позже.",
  llm_tool_limit: "Помощник не успел закончить подбор. Уточните, что для вас важнее, и отправьте запрос ещё раз.",
  llm_tool_protocol_error: "Не получилось подобрать товары. Попробуйте сформулировать запрос иначе.",
  llm_empty_response: "Помощник не ответил. Попробуйте отправить запрос ещё раз.",
  llm_output_truncated: "Помощник не успел завершить ответ. Попробуйте сократить запрос.",
  llm_context_limit: "Диалог стал слишком длинным для подбора. Откройте новую беседу или сократите запрос.",
  offer_version_changed: "Цена или состав комплекта изменились. Проверьте обновлённое предложение.",
  stock_changed: "Наличие товаров изменилось. Проверьте обновлённое предложение.",
  offer_not_payable: "Для заказа нужен комплект, который есть в наличии и подходит по бюджету.",
  demo_payment_disabled: "В демоверсии оплата пока недоступна.",
  live_payment_disabled: "Оплата пока недоступна.",
  payments_not_configured_for_store: "Оплата в этом магазине пока недоступна.",
  provider_id_unavailable: "ЮKassa ещё не сообщила, что с платежом. Дождитесь подтверждения.",
  payment_status_unavailable: "Не удалось уточнить статус в ЮKassa. Попробуйте проверить его позже.",
  demo_quota_exceeded: "Достигнут лимит демоверсии. Попробуйте позже.",
  demo_chat_session_limit: "Вы использовали все запросы к помощнику в этой демосессии. Каталог и заказы остаются доступны.",
  demo_chat_daily_limit: "Помощник исчерпал дневной лимит демостенда. Каталог и заказы остаются доступны.",
  demo_payment_session_limit: "В этой демосессии уже была одна попытка оплаты. Проверьте существующий заказ.",
  demo_payment_daily_limit: "Дневной лимит тестовых оплат исчерпан. Заказ остаётся подтверждённым.",
  demo_session_required: "Время работы в демоверсии истекло. Обновите страницу.",
  unauthorized: "Не удалось войти. Проверьте ключ доступа.",
  invalid_request: "Проверьте, как заполнены поля.",
  request_too_large: "Запрос слишком длинный. Сократите его и попробуйте ещё раз.",
  intent_in_checkout: "По этому предложению уже оформляется заказ.",
  intent_not_found: "Отложенная покупка не найдена.",
  order_not_found: "Заказ не найден.",
  order_canceled: "Этот заказ отменён.",
  secret_in_agent_context: "Уберите ключи доступа из сообщения и попробуйте ещё раз.",
  network_error: "Не удалось подключиться. Проверьте интернет и попробуйте ещё раз.",
};

export class ApiError extends Error {
  constructor(public code: string) { super(errors[code] ?? "Не получилось выполнить действие. Попробуйте ещё раз."); }
}
export async function api<T>(path: string, token = "", method = "GET", data?: unknown, signal?: AbortSignal): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = "Bearer " + token;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  let response: Response;
  try {
    response = await fetch(path, {
      method, headers, signal, credentials: "same-origin", body: data === undefined ? undefined : JSON.stringify(data),
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new ApiError("network_error");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new ApiError(typeof body.error === "string" ? body.error : "request_failed");
  }
  return response.status === 204 ? undefined as T : response.json();
}

const currency = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", minimumFractionDigits: 0, maximumFractionDigits: 2 });
export const money = (minor: number | null) => minor === null ? "—" : currency.format(minor / 100);
export const statusLabel: Record<string, string> = {
  ready: "Подходит по бюджету", over_budget: "Дороже бюджета", unavailable: "Комплект пока недоступен",
  checkout: "Заказ оформляется", converted: "Покупка оплачена", confirmed: "Подтверждён",
  dispatching: "Готовим оплату", unknown: "Уточняем оплату", awaiting_payment: "Ждёт оплаты",
  paid: "Оплачен", canceled: "Отменён",
};
export const roleLabel: Record<string, string> = {
  microphone: "Микрофон", interface: "Аудиоинтерфейс", headphones: "Наушники",
  filters: "Фильтры", dripper: "Воронка", grinder: "Кофемолка",
};
export const toolLabel: Record<string, string> = {
  search_catalog: "Поиск по каталогу", check_availability: "Проверка наличия",
  calculate_offer: "Расчёт комплекта", select_offer: "Сверка с условиями покупки", save_intent: "Отслеживание предложения",
};
