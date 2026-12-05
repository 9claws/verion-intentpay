import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from deploy.verify_scenarios import BREW, NETWORK, PRODUCTS, STUDIO
from intentpay.agent import Agent, LlmAdapter, LlmFailure, retry_after_seconds
from intentpay.api import create_app
from intentpay.models import ProductInput
from intentpay.settings import Settings
from intentpay.store import Store

STUDIO_FIRST = "Нужны два микрофона, две пары наушников и аудиоинтерфейс на два входа."
STUDIO_NEXT = "Бюджет 25 тысяч. Нужно слушать себя во время записи."
BREW_SHORTAGE = ("Нужно 20 ручных кофемолок, одна конусная воронка на две чашки и фильтры. "
                 "Бюджет 120 тысяч.")
NETWORK_TASK = ("Нужен один коммутатор минимум на четыре порта и четыре подходящих кабеля. "
                "Бюджет девять тысяч.")


def tool(name, arguments):
    return {"id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def calculate(criteria, purpose="original"):
    return tool("calculate_offer", criteria | {"purpose": purpose})


def select(quote_id=1, budget="25 тысяч"):
    return tool("select_offer", {"quote_id": quote_id, "budget_source": budget})


class ScriptedAdapter:
    api_key = "synthetic-agent-test"

    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.advertised = []

    async def complete(self, _client, messages, tools, _forbidden_values, *, max_tokens=1024):
        self.requests.append(json.loads(json.dumps(messages)))
        self.advertised.append({entry["function"]["name"] for entry in tools})
        reply = next(self.replies)
        if isinstance(reply, LlmFailure):
            raise reply
        return reply, {}, None


class AgentOfferTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "store.sqlite3"
        self.store = Store(self.path)
        self.store.seed_demo()
        self.store.provision_stores({"network": "Network Supply"})
        for sku, product in PRODUCTS.items():
            self.store.put_product("network", sku, ProductInput.model_validate(product))

    async def run_agent(self, replies, message=STUDIO_NEXT, *, shop="studio", history=(), allow_save=False):
        adapter = ScriptedAdapter(replies)
        result = await Agent(self.store, adapter).run(shop, "buyer", message, history=history, allow_save=allow_save)
        return result

    async def test_only_selected_original_controls_card_and_price_copy(self):
        alternative = STUDIO | {"needs": STUDIO["needs"][:-1]}
        result = await self.run_agent([
            {"tool_calls": [calculate(STUDIO), calculate(alternative, "alternative")]},
            {"content": "USB-комплект за 12 000 ₽, без задержки. Пришлю уведомление.",
             "tool_calls": [select()]},
        ], history=[{"role": "user", "content": STUDIO_FIRST}])
        self.assertEqual(result["offer"]["amount_minor"], 2750000)
        self.assertEqual({line["sku"]: line["quantity"] for line in result["offer"]["lines"]},
                         {"interface-2": 1, "mic-1": 2, "headphones-1": 2})
        self.assertIn("27 500 ₽, на 2 500 ₽ выше бюджета", result["message"])
        self.assertIn("обновлённое предложение", result["message"])
        for claim in ("USB", "12 000", "задерж", "уведомлен"):
            self.assertNotIn(claim, result["message"])
        self.assertEqual(result["tool_calls"][1]["result"]["purpose"], "alternative")

    async def test_two_distinct_originals_block_card_and_consented_write(self):
        first = {"role": "user", "content": STUDIO_FIRST}
        result = await self.run_agent([
            {"tool_calls": [calculate(STUDIO)]},
            {"tool_calls": [select(), calculate(STUDIO | {"needs": STUDIO["needs"][:-1]})]},
            {"content": "ready"},
        ], allow_save=True, history=[first])
        self.assertIsNone(result["offer"])
        self.assertIsNone(result["saved_intent"])
        self.assertEqual(self.store.list_intents("studio", "buyer"), [])

    async def test_alternative_and_unselected_calculation_never_expose_actionable_offer(self):
        for calls in ([calculate(STUDIO), select(2)], [calculate(STUDIO, "alternative"), select()],
                      [calculate(STUDIO)]):
            with self.subTest(calls=calls):
                result = await self.run_agent([{"tool_calls": calls}, {"content": "ready"}])
                self.assertIsNone(result["offer"])

    async def test_no_catalog_claims_when_only_clarifying_budget(self):
        result = await self.run_agent(
            [{"content": "USB от 12 000 ₽, без задержки; сообщу в мессенджере."}], message=STUDIO_FIRST,
        )
        self.assertIsNone(result["offer"])
        self.assertNotIn("USB", result["message"])
        self.assertNotIn("₽", result["message"])
        self.assertNotIn("мессенджер", result["message"])
        clarification = await self.run_agent([{"content": "budget"}], message=STUDIO_FIRST)
        self.assertEqual(clarification["message"], "На какой общий бюджет вы рассчитываете?")
        invented = await self.run_agent([
            {"tool_calls": [calculate(STUDIO | {"budget_minor": 200}), select(budget="два")]},
            {"content": "budget"},
        ], message=STUDIO_FIRST)
        self.assertIsNone(invented["offer"])
        self.assertEqual(invented["tool_calls"][-1]["result"], {"error": "buyer_budget_missing"})

    async def test_unavailable_offer_preserves_quantity_and_has_no_hypothetical_price(self):
        request = BREW | {"budget_minor": 12000000, "needs": [*BREW["needs"][:-1],
                          {"role": "grinder", "quantity": 20}]}
        wrong_needs = [need | {"quantity": 10} if need["role"] == "dripper" else need for need in request["needs"]]
        for criteria, valid in ((request | {"needs": wrong_needs}, False), (request, True)):
            result = await self.run_agent([
                {"tool_calls": [calculate(criteria)]},
                {"tool_calls": [select(budget="120 тысяч")]},
                {"content": "Гипотетически итог 105 000 ₽"},
            ], BREW_SHORTAGE, shop="brew", allow_save=True)
            self.assertNotIn("105 000", result["message"])
            if valid:
                self.assertEqual(result["offer"]["state"], "unavailable")
                self.assertIsNone(result["offer"]["amount_minor"])
                quantities = {need["role"]: need["quantity"] for need in result["offer"]["criteria"]["needs"]}
                self.assertEqual(quantities, {"dripper": 1, "filters": 1, "grinder": 20})
            else:
                self.assertIsNone(result["offer"])
                self.assertIsNone(result["saved_intent"])
                self.assertEqual(self.store.list_intents("brew", "buyer"), [])

    async def test_confirmed_shortage_followup_keeps_budget_and_saves_exact_criteria(self):
        availability = tool("check_availability", {"sku": "grinder-1", "quantity": 20})
        first = await self.run_agent([
            {"tool_calls": [availability]}, {"content": "quantity"},
        ], BREW_SHORTAGE, shop="brew")
        self.assertEqual(first["clarification"], "quantity")
        self.assertIn("Ручная кофемолка", first["message"])
        self.assertIn("проверили 20 шт., в каталоге сейчас 12 шт.", first["message"])
        self.assertNotIn("grinder-1", first["message"])
        self.assertIsNone(first["offer"])
        self.assertEqual(self.store.list_intents("brew", "buyer"), [])

        followup = ("Подтверждаю: 20 ручных кофемолок, одна конусная воронка на две чашки "
                    "и одна упаковка фильтров. Сохраните эти условия.")
        expected = BREW | {"budget_minor": 12000000, "needs": [
            *BREW["needs"][:-1], {"role": "grinder", "quantity": 20},
        ]}
        result = await self.run_agent([
            {"tool_calls": [availability, calculate(expected)]},
            {"tool_calls": [select(2, "120 тысяч")]},
        ], followup, shop="brew", allow_save=True, history=[
            {"role": "user", "content": BREW_SHORTAGE}, {"role": "assistant", "content": first["message"]},
        ])
        self.assertEqual(result["saved_intent"]["criteria"], result["offer"]["criteria"])
        self.assertEqual(result["offer"]["criteria"]["budget_minor"], 12000000)
        self.assertEqual({n["role"]: n["quantity"] for n in result["offer"]["criteria"]["needs"]},
                         {"dripper": 1, "filters": 1, "grinder": 20})
        self.assertEqual(result["offer"]["state"], "unavailable")
        self.assertIsNone(result["offer"]["amount_minor"])
        self.assertEqual(len(self.store.list_intents("brew", "buyer")), 1)

    async def test_quantity_question_only_mentions_a_checked_shortage_in_current_store(self):
        for quantity, detail_expected in ((9, True), (4, False)):
            result = await self.run_agent([
                {"tool_calls": [tool("check_availability", {"sku": "cable-6", "quantity": quantity})]},
                {"content": "quantity"},
            ], NETWORK_TASK, shop="network")
            self.assertEqual("в каталоге сейчас 8 шт." in result["message"], detail_expected)
            self.assertIsNone(result["offer"])

    async def test_preserves_historical_count_budget_composition_and_capacity(self):
        history = [{"role": "user", "content": STUDIO_FIRST + " Бюджет 25 тысяч."},
                   {"role": "assistant", "content": "Могу предложить один микрофон за 1 000 ₽."}]
        invalid = (
            (STUDIO | {"budget_minor": 2000000}, "25 тысяч", "buyer_budget_conflict"),
            (STUDIO | {"budget_minor": 100000}, "1 000 ₽", "budget_source_not_from_buyer"),
            (STUDIO | {"needs": STUDIO["needs"][:-1]}, "25 тысяч", "buyer_composition_conflict"),
            (STUDIO | {"needs": [STUDIO["needs"][0] | {"quantity": 1}, *STUDIO["needs"][1:]]},
             "25 тысяч", "buyer_quantity_conflict"),
            (STUDIO | {"needs": [*STUDIO["needs"][:-1], STUDIO["needs"][-1] | {"min_capacity": 1}]},
             "25 тысяч", "buyer_capacity_conflict"),
        )
        for criteria, budget, error in invalid:
            with self.subTest(error=error):
                result = await self.run_agent([
                    {"tool_calls": [calculate(criteria), select(budget=budget)]}, {"content": "ready"},
                ], "Покажите итог, пожалуйста.", history=history)
                self.assertIsNone(result["offer"])
                self.assertEqual(result["tool_calls"][-1]["result"], {"error": error})

    async def test_allows_explicit_latest_budget_and_checks_network_capacity(self):
        history = [{"role": "user", "content": NETWORK_TASK}]
        criteria = NETWORK | {"budget_minor": 800000}
        result = await self.run_agent([
            {"tool_calls": [calculate(criteria), select(budget="восьми тысяч")]},
        ], "Изменение: теперь до восьми тысяч.", shop="network", history=history)
        self.assertEqual(result["offer"]["criteria"]["budget_minor"], 800000)
        self.assertIn("на 2 000 ₽ выше бюджета", result["message"])
        stale = await self.run_agent([
            {"tool_calls": [calculate(NETWORK), select(budget="девять тысяч")]}, {"content": "ready"},
        ], "Изменение: теперь до восьми тысяч.", shop="network", history=history)
        self.assertIsNone(stale["offer"])

    async def test_transport_retry_does_not_repeat_tools_or_writes(self):
        adapter = ScriptedAdapter([
            {"tool_calls": [calculate(STUDIO)]},
            LlmFailure("llm_unavailable", "provider", "http_status", 503),
            {"tool_calls": [select(), select()]},
        ])
        with patch("intentpay.agent.asyncio.sleep", return_value=None):
            result = await Agent(self.store, adapter).run(
                "studio", "buyer", STUDIO_NEXT, allow_save=True,
                history=[{"role": "user", "content": STUDIO_FIRST}],
            )
        self.assertEqual(adapter.requests[1], adapter.requests[2])
        self.assertEqual(result["llm_retries"], 1)
        self.assertEqual(len([s for s in result["tool_calls"] if s["name"] == "calculate_offer"]), 1)
        self.assertEqual(len(self.store.list_intents("studio", "buyer")), 1)

    async def test_oversized_research_batch_reserves_original_and_selection_slots(self):
        searches = [tool("search_catalog", {"query": value}) for value in
                    ("", " микрофон ", "Микрофон", "наушники", "xlr", "usb", "интерфейс", "запись", "подкаст")]
        adapter = ScriptedAdapter([
            {"tool_calls": [*searches, calculate(STUDIO)]},
            {"tool_calls": [tool("check_availability", {"sku": "mic-1", "quantity": 2}), select(7)]},
        ])
        result = await Agent(self.store, adapter).run(
            "studio", "buyer", STUDIO_NEXT, allow_save=False, history=[{"role": "user", "content": STUDIO_FIRST}],
        )
        self.assertEqual(len(result["tool_calls"]), 8)
        self.assertEqual(result["skipped_tools"], 4)
        self.assertEqual(result["offer"]["amount_minor"], 2750000)
        self.assertEqual([step["name"] for step in result["tool_calls"][-2:]], ["calculate_offer", "select_offer"])
        self.assertEqual(adapter.advertised[-1], {"select_offer"})
        self.assertEqual(self.store.list_intents("studio", "buyer"), [])

    async def test_selection_on_last_round_saves_once_even_on_identical_request_replay(self):
        replies = [
            {"tool_calls": [tool("search_catalog", {"query": ""})]},
            {"tool_calls": [tool("check_availability", {"sku": "mic-1", "quantity": 2})]},
            {"tool_calls": [calculate(STUDIO, "alternative")]},
            {"tool_calls": [calculate(STUDIO)]},
            {"tool_calls": [select(4)]},
        ]
        history = [{"role": "user", "content": STUDIO_FIRST}]
        adapter = ScriptedAdapter(replies)
        first = await Agent(self.store, adapter).run("studio", "buyer", STUDIO_NEXT, history=history, allow_save=True)
        self.assertEqual(adapter.advertised[-2:], [{"calculate_offer"}, {"select_offer"}])
        replay = await self.run_agent(replies, history=history, allow_save=True)
        self.assertEqual(first["saved_intent"]["id"], replay["saved_intent"]["id"])
        self.assertEqual(first["tool_calls"][-1]["round"], 5)
        self.assertEqual(len(self.store.list_intents("studio", "buyer")), 1)
        events = self.store.events("studio", "buyer")
        self.assertEqual(sum(event["kind"] == "intent_saved" for event in events), 1)

    async def test_round_limit_still_blocks_an_unfinished_agent(self):
        adapter = ScriptedAdapter([
            {"tool_calls": [tool("search_catalog", {"query": str(i)})]} for i in range(5)
        ])
        with self.assertRaises(LlmFailure) as ctx:
            await Agent(self.store, adapter).run("studio", "buyer", STUDIO_NEXT, allow_save=True)
        self.assertEqual(ctx.exception.diagnostic, {
            "stage": "agent", "reason": "round_budget_exceeded", "executed_tools": 3, "skipped_tools": 2,
            "original_calculated": False,
            "tools_by_round": [{"round": index, "name": "search_catalog", "ok": True} for index in range(1, 4)],
            "llm_attempts": [{"round": index, "max_tokens": 1024, "finish_reason": None} for index in range(1, 6)],
        })
        self.assertEqual(len(adapter.requests), 5)
        self.assertEqual(self.store.list_intents("studio", "buyer"), [])

    async def test_reserved_selection_round_does_not_repeat_an_original_quote(self):
        adapter = ScriptedAdapter([
            {"tool_calls": [tool("search_catalog", {"query": ""})]},
            {"tool_calls": [calculate(BREW)]},
            {"tool_calls": [tool("check_availability", {"sku": "grinder-1", "quantity": 1})]},
            {"tool_calls": [calculate(BREW)]},
            {"tool_calls": [select(2, "7 000 ₽")]},
        ])
        result = await Agent(self.store, adapter).run(
            "brew", "buyer", "Нужны воронка на две чашки, фильтры и кофемолка. Бюджет 7 000 ₽.",
            allow_save=False,
        )
        self.assertEqual(adapter.advertised[-2:], [{"select_offer"}, {"select_offer"}])
        self.assertEqual([step["round"] for step in result["tool_calls"]], [1, 2, 3, 5])
        self.assertEqual(result["skipped_tools"], 1)
        self.assertEqual(result["offer"]["amount_minor"], 630000)

    async def test_empty_model_reply_gets_only_one_retry_without_losing_context_or_writing(self):
        adapter = ScriptedAdapter([{"content": None}, {"content": "quantity"}])
        with patch("intentpay.agent.asyncio.sleep", return_value=None) as sleep:
            answer = await Agent(self.store, adapter).run("brew", "buyer", BREW_SHORTAGE, allow_save=True)
        sleep.assert_awaited_once_with(0.25)
        self.assertEqual(adapter.requests[0], adapter.requests[1])
        self.assertEqual(answer["llm_retries"], 1)
        self.assertEqual(answer["clarification"], "quantity")
        self.assertIsNone(answer["offer"])
        self.assertIsNone(answer["saved_intent"])

        exhausted = ScriptedAdapter([{}, {"content": " ", "tool_calls": []}])
        with patch("intentpay.agent.asyncio.sleep", return_value=None) as sleep:
            with self.assertRaises(LlmFailure) as ctx:
                await Agent(self.store, exhausted).run("brew", "buyer", BREW_SHORTAGE, allow_save=True)
        sleep.assert_awaited_once_with(0.25)
        self.assertEqual(ctx.exception.code, "llm_empty_response")
        self.assertEqual(ctx.exception.diagnostic, {
            "stage": "response", "reason": "empty_message", "round": 1, "retried": True,
            "llm_attempts": [{"round": 1, "max_tokens": 1024, "finish_reason": None}] * 2,
        })
        self.assertEqual(self.store.list_intents("brew", "buyer"), [])

    def completion_client(self, *choices):
        requests = []
        replies = iter(choices)

        def respond(request):
            requests.append(json.loads(request.content))
            choice = next(replies)
            return httpx.Response(200, json={
                "choices": [choice],
                "usage": {"prompt_tokens": 40, "completion_tokens": 772,
                          "completion_tokens_details": {"reasoning_tokens": 769, "private": "omit"}},
            })

        return httpx.AsyncClient(transport=httpx.MockTransport(respond)), requests

    async def test_length_retries_only_the_cut_round_and_discards_its_tool_calls(self):
        client, requests = self.completion_client(
            {"finish_reason": "length",
             "message": {"reasoning_content": "private reasoning", "tool_calls": [
                 calculate(STUDIO | {"budget_minor": 1}),
             ]}},
            {"finish_reason": "tool_calls", "message": {"tool_calls": [calculate(STUDIO)]}},
            {"finish_reason": "tool_calls", "message": {"tool_calls": [select()]}},
        )
        adapter = LlmAdapter("https://provider.example.invalid/v1", "test-model", "test-agent-key")
        with patch("intentpay.agent.httpx.AsyncClient", return_value=client), (
            patch("intentpay.agent.asyncio.sleep", return_value=None)
        ):
            result = await Agent(self.store, adapter).run(
                "studio", "buyer", STUDIO_NEXT, allow_save=True,
                history=[{"role": "user", "content": STUDIO_FIRST}],
            )
        self.assertEqual([request["max_tokens"] for request in requests], [1024, 2048, 1024])
        self.assertEqual(requests[0]["messages"], requests[1]["messages"])
        self.assertEqual([step["name"] for step in result["tool_calls"]], ["calculate_offer", "select_offer"])
        self.assertEqual(result["saved_intent"]["criteria"]["budget_minor"], 2500000)
        self.assertEqual(result["llm_retries"], 1)
        self.assertEqual(result["llm_attempts"][0], {
            "round": 1, "max_tokens": 1024, "finish_reason": "length",
            "prompt_tokens": 40, "completion_tokens": 772, "reasoning_tokens": 769,
        })
        self.assertNotIn("private", json.dumps(result))

    async def test_retry_budget_is_shared_and_repeated_truncation_stays_an_error(self):
        limited = {"finish_reason": "length", "message": {"tool_calls": [calculate(STUDIO)]}}
        empty = {"finish_reason": "stop", "message": {"content": None}}
        adapter = LlmAdapter("https://provider.example.invalid/v1", "test-model", "test-agent-key")
        for first, second_budget in ((limited, 2048), (empty, 1024)):
            with self.subTest(second_budget=second_budget):
                client, requests = self.completion_client(first, limited)
                with patch("intentpay.agent.httpx.AsyncClient", return_value=client), (
                    patch("intentpay.agent.asyncio.sleep", return_value=None)
                ) as sleep:
                    with self.assertRaises(LlmFailure) as ctx:
                        await Agent(self.store, adapter).run("studio", "buyer", STUDIO_NEXT, allow_save=True)
                sleep.assert_awaited_once()
                self.assertEqual([request["max_tokens"] for request in requests], [1024, second_budget])
                self.assertEqual(ctx.exception.status, 502)
                self.assertEqual(ctx.exception.code, "llm_output_truncated")
                self.assertEqual(ctx.exception.diagnostic["llm_attempts"][-1]["finish_reason"], "length")
                self.assertEqual(self.store.list_intents("studio", "buyer"), [])

    async def test_rate_limit_respects_retry_after_once_and_never_uses_a_long_wait(self):
        if_limited = LlmFailure("llm_unavailable", "provider", "http_status", 429, retry_after=6)
        adapter = ScriptedAdapter([if_limited, if_limited])
        with patch("intentpay.agent.asyncio.sleep", return_value=None) as sleep:
            with self.assertRaises(LlmFailure) as ctx:
                await Agent(self.store, adapter).run("studio", "buyer", STUDIO_NEXT, allow_save=False)
        sleep.assert_awaited_once_with(6)
        self.assertEqual(ctx.exception.diagnostic["retry_after_seconds"], 6)
        self.assertTrue(ctx.exception.diagnostic["retried"])
        self.assertEqual(len(adapter.requests), 2)

        too_long = ScriptedAdapter([LlmFailure("llm_unavailable", "provider", "http_status", 429, retry_after=90)])
        with patch("intentpay.agent.asyncio.sleep", return_value=None) as sleep:
            with self.assertRaises(LlmFailure) as ctx:
                await Agent(self.store, too_long).run("studio", "buyer", STUDIO_NEXT, allow_save=True)
        sleep.assert_not_awaited()
        self.assertEqual(ctx.exception.diagnostic["retry_after_seconds"], 90)
        self.assertFalse(ctx.exception.diagnostic["retried"])
        self.assertEqual(len(too_long.requests), 1)
        self.assertEqual(self.store.list_intents("studio", "buyer"), [])

    async def test_adapter_reads_retry_after_without_exposing_other_headers(self):
        adapter = LlmAdapter("https://provider.example.invalid/v1", "test-model", "test-agent-key")
        def respond(_request):
            return httpx.Response(429, headers={"Retry-After": "9", "Vendor-Details": "private"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(LlmFailure) as ctx:
                await adapter.complete(client, [], [], ())
        self.assertEqual(ctx.exception.retry_delay, 9)
        self.assertEqual(ctx.exception.diagnostic, {
            "stage": "provider", "reason": "http_status", "provider_status": 429, "retry_after_seconds": 9,
        })
        self.assertEqual(retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT"), 0)
        self.assertIsNone(retry_after_seconds("vendor-specific"))

    async def test_safe_502_api_diagnostic_and_retry_limit(self):
        calls = 0

        async def fail(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise LlmFailure("llm_unavailable", "provider", "http_status", 503)

        app = create_app(Settings(self.path, {}, llm=LlmAdapter(
            "https://provider.example.invalid/v1", "test-model", "test-agent-key"), demo_enabled=True))
        with patch.object(LlmAdapter, "complete", fail), patch("intentpay.agent.asyncio.sleep", return_value=None):
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://test"
            ) as client:
                await client.get("/v1/workspace")
                response = await client.post("/v1/stores/studio/chat", json={"message": "Помогите подобрать"})
        self.assertEqual(calls, 2)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"error": "llm_unavailable", "diagnostic": {
            "stage": "provider", "reason": "http_status", "provider_status": 503, "round": 1, "retried": True,
        }})

    async def test_adapter_classifies_provider_response_without_returning_payload(self):
        adapter = LlmAdapter("https://provider.example.invalid/v1", "test-model", "test-agent-key")
        def respond(_request):
            return httpx.Response(401, text="upstream text outside the public diagnostic")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(LlmFailure) as ctx:
                await adapter.complete(client, [], [], ())
        self.assertIsNone(ctx.exception.retry_delay)
        self.assertEqual(ctx.exception.diagnostic,
                         {"stage": "provider", "reason": "http_status", "provider_status": 401})
