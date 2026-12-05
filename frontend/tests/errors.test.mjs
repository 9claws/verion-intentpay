import { strict as assert } from "node:assert";
import test from "node:test";
import { readFileSync } from "node:fs";
import ts from "typescript";

const source = readFileSync(new URL("../src/api.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } });
const { ApiError, chatHistory } = await import("data:text/javascript;base64," + Buffer.from(outputText).toString("base64"));

test("explains chat and payment limits without suggesting another payment attempt", () => {
  assert.match(new ApiError("llm_context_limit").message, /новую беседу/);
  assert.match(new ApiError("demo_chat_daily_limit").message, /дневной лимит/);
  assert.match(new ApiError("demo_chat_session_limit").message, /в этой демосессии/);
  assert.match(new ApiError("demo_payment_session_limit").message, /существующий заказ/);
  assert.match(new ApiError("demo_payment_daily_limit").message, /остаётся подтверждённым/);
});

test("keeps the user's budget after an unanswered turn and avoids duplicating an immediate retry", () => {
  const budget = "Бюджет 120 тысяч";
  const turns = [{ question: budget }];
  assert.deepEqual(chatHistory(turns, "Подтверждаю количество"), [{ role: "user", content: budget }]);
  assert.deepEqual(chatHistory(turns, budget), []);
  assert.deepEqual(chatHistory([{ question: "Rejected input", errorCode: "secret_in_agent_context" }], budget), []);
});
