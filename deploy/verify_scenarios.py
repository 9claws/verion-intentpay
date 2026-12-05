"""Measure synthetic purchase scenarios in an isolated app with all payment writes disabled."""

import argparse
import asyncio
import json
import logging
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from intentpay.agent import CLARIFICATIONS, DEFAULT_RATE_LIMIT_DELAY, offer_message
from intentpay.api import create_app
from intentpay.demo import COOKIE
from intentpay.models import Criteria
from intentpay.settings import Settings

DEFAULT_SCENARIO_DELAY = 8
MAX_SCENARIO_DELAY = 60

STUDIO = {"budget_minor": 2500000, "needs": [
    {"role": "microphone", "quantity": 2}, {"role": "headphones", "quantity": 2},
    {"role": "interface", "quantity": 1, "min_capacity": 2},
]}
BREW = {"budget_minor": 700000, "needs": [
    {"role": "filters", "quantity": 1}, {"role": "dripper", "quantity": 1, "min_capacity": 2},
    {"role": "grinder", "quantity": 1},
]}
BREW_SHORTAGE = {"budget_minor": 12000000, "needs": [
    *BREW["needs"][:-1], {"role": "grinder", "quantity": 20},
]}
NETWORK = {"budget_minor": 900000, "needs": [
    {"role": "switch", "quantity": 1, "min_capacity": 4}, {"role": "cable", "quantity": 4},
]}
PRODUCTS = {
    "switch-8": {"name": "Коммутатор Ethernet на 8 портов", "role": "switch", "family": "rj45",
                 "capacity": 8, "unit_price_minor": 800000, "stock": 3},
    "cable-6": {"name": "Кабель Ethernet RJ45", "role": "cable", "family": "rj45",
                "capacity": 1, "unit_price_minor": 50000, "stock": 8},
    "fiber-1": {"name": "Оптический кабель", "role": "cable", "family": "fiber",
                "capacity": 1, "unit_price_minor": 30000, "stock": 8},
}
PRICE_CASES = {"studio": STUDIO, "brew": BREW, "network": NETWORK}


def require(condition, label):
    if not condition:
        raise RuntimeError(label)


async def request(client, method, path, *, status=200, **kwargs):
    response = await client.request(method, "/v1/" + path, **kwargs)
    require(response.status_code == status, f"{method} returned {response.status_code}, expected {status}")
    return response.json()


async def open_buyer_sessions(public_client, network_buyer):
    workspace = await request(public_client, "GET", "workspace")
    require(workspace["mode"] == "demo" and COOKIE in public_client.cookies
            and {(shop["id"], shop["role"]) for shop in workspace["stores"]}
            == {("studio", "buyer"), ("brew", "buyer")},
            "Could not open the public buyer session for Studio Sound and Brew Supply")
    workspace = await request(network_buyer, "GET", "workspace")
    require(workspace["mode"] == "private"
            and workspace["stores"] == [
                {"id": "network", "name": "Network Supply", "role": "buyer", "payments": False},
            ], "Could not authenticate as the Network Supply buyer")


async def core(client):
    start = perf_counter()
    actions = 0

    async def call(*args, **kwargs):
        nonlocal actions
        actions += 1
        return await request(client, *args, **kwargs)

    network = "stores/network/"
    access = (await call("GET", "workspace"))["stores"]
    require(access == [{"id": "network", "name": "Network Supply", "role": "admin", "payments": False}],
            "Unexpected administrator access")
    for sku, product in PRODUCTS.items():
        await call("PUT", network + "catalog/" + sku, json=product)
    return actions, round((perf_counter() - start) * 1000, 3)


async def evidence(client, admin, buyer, brew_admin, brew_buyer):
    data = {}
    for shop, criteria in PRICE_CASES.items():
        base = f"stores/{shop}/"
        actor = buyer if shop == "network" else client
        start = perf_counter()
        expected = {"studio": ("over_budget", 2750000), "brew": ("ready", 630000),
                    "network": ("over_budget", 1000000)}[shop]
        offer = await request(actor, "POST", base + "offers/quote", json=criteria)
        require((offer["state"], offer["amount_minor"]) == expected, f"{shop}: initial quote")
        expected_lines = {"studio": {"mic-1": 2, "interface-2": 1, "headphones-1": 2},
                          "brew": {"mic-1": 1, "dripper-1": 1, "grinder-1": 1},
                          "network": {"switch-8": 1, "cable-6": 4}}[shop]
        require({line["sku"]: line["quantity"] for line in offer["lines"]} == expected_lines, f"{shop}: lines")
        low = await request(actor, "POST", base + "offers/quote", json=criteria | {"budget_minor": 10000})
        require(low["state"] == "over_budget", f"{shop}: low budget")
        short = criteria | {"needs": [criteria["needs"][0] | {"quantity": 20}, *criteria["needs"][1:]]}
        if shop != "brew":  # Brew's filters have 40 units in stock.
            no_stock = await request(actor, "POST", base + "offers/quote", json=short)
        else:
            short = criteria | {"needs": [*criteria["needs"][:-1], {"role": "grinder", "quantity": 20}]}
            no_stock = await request(actor, "POST", base + "offers/quote", json=short)
        require(no_stock["state"] == "unavailable", f"{shop}: insufficient stock")
        data[shop] = {"initial": expected, "lines": expected_lines, "low_budget": low["state"],
                      "insufficient_stock": no_stock["state"], "quote_checks_ms": round((perf_counter()-start)*1000, 3)}

    base = "stores/studio/"
    intent = await request(client, "POST", base + "intents", status=201, json={"criteria": STUDIO, "consent": True})
    path = base + "intents/" + intent["id"]
    await request(client, "POST", base + "demo-reprice")
    updated = (await request(client, "GET", path))["offer"]
    require((updated["state"], updated["amount_minor"]) == ("ready", 2450000), "Studio price reassessment")
    order = await request(client, "POST", path + "/confirm", json={"offer_version": updated["version"], "confirmed": True})
    require(order["state"] == "confirmed", "Studio order confirmation")
    data["studio"]["after_price_minor"] = updated["amount_minor"]
    data["studio"]["order_state"] = order["state"]

    base = "stores/brew/"
    brew_intent = await request(brew_buyer, "POST", base + "intents", status=201,
                                json={"criteria": BREW, "consent": True})
    brew_path = base + "intents/" + brew_intent["id"]
    grinder, = await request(brew_admin, "GET", base + "catalog?query=grinder-1")
    sku = grinder.pop("sku")
    require((await request(brew_admin, "PUT", base + "catalog/" + sku,
                           json=grinder | {"unit_price_minor": 500000}))["reassessed"] == 1, "Brew price update")
    updated = (await request(brew_buyer, "GET", brew_path))["offer"]
    require((updated["state"], updated["amount_minor"]) == ("over_budget", 710000), "Brew price reassessment")
    await request(brew_admin, "PUT", base + "catalog/" + sku, json=grinder | {"stock": 0})
    updated = (await request(brew_buyer, "GET", brew_path))["offer"]
    require(updated["state"] == "unavailable", "Brew stock reassessment")
    data["brew"].update(after_price_minor=710000, after_stock=updated["state"])

    base = "stores/network/"
    intent = await request(buyer, "POST", base + "intents", status=201, json={"criteria": NETWORK, "consent": True})
    path = base + "intents/" + intent["id"]
    await request(admin, "PUT", base + "catalog/switch-8", json=PRODUCTS["switch-8"] | {"unit_price_minor": 650000})
    updated = (await request(buyer, "GET", path))["offer"]
    require((updated["state"], updated["amount_minor"]) == ("ready", 850000), "Network price reassessment")
    await request(admin, "PUT", base + "catalog/cable-6", json=PRODUCTS["cable-6"] | {"stock": 3})
    updated = (await request(buyer, "GET", path))["offer"]
    require(updated["state"] == "unavailable", "Network stock reassessment")
    await request(buyer, "GET", "stores/studio/catalog", status=401)
    await request(buyer, "GET", "stores/brew/catalog", status=401)
    await request(client, "GET", path, status=401)
    await request(client, "GET", "stores/studio/intents/" + intent["id"], status=404)
    await request(client, "GET", "stores/brew/intents/" + intent["id"], status=404)
    data["network"].update(after_price_minor=850000, after_stock=updated["state"], cross_store_access_blocked=True)
    return data


def sanitize(value, secret):
    hidden = ("id", "sku", "confirmation_url", "provider_id", "buyer", "store_id", "intent_id")
    if isinstance(value, dict):
        return {key: sanitize(item, secret) for key, item in value.items() if key not in hidden}
    if isinstance(value, list):
        return [sanitize(item, secret) for item in value]
    return value.replace(secret, "[скрыто]") if isinstance(value, str) else value


def offer_checks(data, expected, state, amount, lines):
    offer = data.get("offer") or {}
    criteria = offer.get("criteria") or {}
    return {
        "state_and_amount": (offer.get("state"), offer.get("amount_minor")) == (state, amount),
        "budget": criteria.get("budget_minor") == expected["budget_minor"],
        "requirements": {need["role"]: need for need in criteria.get("needs", [])}
        == {need["role"]: need for need in expected["needs"]},
        "lines": {line["sku"]: line["quantity"] for line in offer.get("lines", [])} == lines,
        "answer_matches_offer": bool(offer and data.get("message") == offer_message(offer, data.get("saved_intent"))),
    }


async def live(public_client, network_buyer, secret, *, scenario_delay=DEFAULT_SCENARIO_DELAY):
    contexts = [
        ("studio", ("С коллегой хотим записывать разговоры. Нужны два микрофона, две пары наушников и аудиоинтерфейс на два входа.",
                    "Нас ровно двое, потолок 25 тысяч. Нужно слушать себя во время записи."), "over_budget", 2750000, "budget"),
        ("brew", ("Дома вдвоём пьём кофе. Нужен ручной набор с воронкой на две чашки, фильтрами и кофемолкой. До семи тысяч.",),
         "ready", 630000, None),
        ("brew", ("Нужны воронка на двоих, фильтры и ручная кофемолка. Могу потратить только 4 тысячи.",),
         "over_budget", 630000, None),
        ("brew", ("Для мероприятия нужно 20 ручных кофемолок, одна конусная воронка на двоих и фильтры. "
                  "Бюджет 120 тысяч. Проверьте комплект целиком.",
                  "Подтверждаю: 20 ручных кофемолок, одна конусная воронка на две чашки и одна упаковка фильтров. "
                  "Проверьте наличие ещё раз и сохраните эти условия."), "unavailable", None, "quantity"),
        ("network", ("Соединяем четыре компьютера проводом. Нужны один коммутатор минимум на четыре порта и четыре подходящих кабеля. Бюджет девять тысяч.",),
         "over_budget", 1000000, None),
    ]
    report, tracked_path = [], None
    cooldown = 0
    for shop, prompts, state, amount, clarification in contexts:
        if report:
            if cooldown > MAX_SCENARIO_DELAY:
                report[-1]["remaining_scenarios_skipped"] = len(contexts) - len(report)
                break
            pause = max(scenario_delay, cooldown)
            if pause:
                await asyncio.sleep(pause)
        cooldown = 0
        client = network_buyer if shop == "network" else public_client
        history, turns = [], []
        intent_path = f"stores/{shop}/intents"
        capture_save = clarification == "quantity"
        before = ({item["id"] for item in await request(client, "GET", intent_path)} if capture_save else set())
        first = None
        first_wrote_nothing = True
        for index, message in enumerate(prompts):
            consent = capture_save and index == len(prompts) - 1
            start = perf_counter()
            response = await client.post(
                f"/v1/stores/{shop}/chat", json={"message": message, "history": history, "allow_save": consent})
            data = response.json()
            turns.append({"prompt": message, "ms": round((perf_counter()-start)*1000, 3),
                          "http": response.status_code, "result": sanitize(data, secret)})
            if index == 0:
                first = data
                if capture_save:
                    first_wrote_nothing = {item["id"] for item in await request(client, "GET", intent_path)} == before
            answer = data.get("message")
            history.append({"role": "user", "content": message})
            if response.status_code == 200 and isinstance(answer, str) and answer:
                history.append({"role": "assistant", "content": answer[:2000]})
            diagnostic = data.get("diagnostic", {})
            if diagnostic.get("provider_status") == 429:
                cooldown = diagnostic.get("retry_after_seconds", DEFAULT_RATE_LIMIT_DELAY)
                break
        expected_lines = {"studio": {"mic-1": 2, "interface-2": 1, "headphones-1": 2},
                          "brew": {"mic-1": 1, "dripper-1": 1, "grinder-1": 1},
                          "network": {"switch-8": 1, "cable-6": 4}}
        lines = {} if state == "unavailable" else expected_lines[shop]
        expected = PRICE_CASES[shop]
        if shop == "brew" and state == "over_budget":
            expected = expected | {"budget_minor": 400000}
        elif capture_save:
            expected = BREW_SHORTAGE
        expected = Criteria.model_validate(expected).model_dump()
        checks = {"http": len(turns) == len(prompts) and all(turn["http"] == 200 for turn in turns)} | (
            offer_checks(data, expected, state, amount, lines)
        )
        if clarification == "budget":
            checks["clarification"] = (not first.get("offer") and not first.get("saved_intent")
                                       and first.get("message") == CLARIFICATIONS["budget"])
        elif capture_save:
            checks["clarification"] = not first.get("saved_intent") and first_wrote_nothing and (
                (not first.get("offer") and first.get("clarification") == "quantity")
                or all(offer_checks(first, expected, state, amount, lines).values())
            )
            checks["stock_shortage"] = any(
                step["name"] == "check_availability" and step["ok"] and step["result"] == {
                    "sku": "grinder-1", "quantity": 20, "available": False,
                } for step in data.get("tool_calls", [])
            )
            new_intents = [item for item in await request(client, "GET", intent_path) if item["id"] not in before]
            saved = data.get("saved_intent") or {}
            offer_criteria = (data.get("offer") or {}).get("criteria")
            checks["saved_once_with_explicit_consent"] = (
                len(new_intents) == 1 and new_intents[0] == saved
                and saved["criteria"] == offer_criteria and saved["state"] == "unavailable"
                and saved["offer"]["amount_minor"] is None
            )
        matched = all(checks.values())
        record = {"shop": shop, "turns": turns, "expected": [state, amount], "turn_count": len(turns),
                  "matched": matched, "checks": checks,
                  "first_turn_expected_clarification": clarification}
        if shop == "network" and matched:
            path = "stores/network/intents"
            saved = await request(network_buyer, "POST", path, status=201,
                                  json={"criteria": data["offer"]["criteria"], "consent": True})
            tracked_path = path + "/" + saved["id"]
            record["saved_with_explicit_consent"] = True
        report.append(record)
    return report, tracked_path


async def run(with_ai, *, scenario_delay=DEFAULT_SCENARIO_DELAY):
    llm_vars = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")
    env = {key: os.getenv(key, "") for key in llm_vars} if with_ai else {}
    if with_ai:
        require(all(env.values()), "For --ai configure LLM_BASE_URL, LLM_MODEL and LLM_API_KEY")
    admin_key, buyer_key, brew_admin_key, brew_buyer_key = (secrets.token_hex(24) for _ in range(4))
    setup_start = perf_counter()
    with TemporaryDirectory() as folder, patch.dict(os.environ, env | {
        "INTENTPAY_DB": str(Path(folder) / "demo.sqlite3"), "INTENTPAY_PUBLIC_DEMO": "1",
        "INTENTPAY_ENABLE_PAYMENTS": "0", "INTENTPAY_DEMO_PAYMENT_LIMIT": "0",
        "INTENTPAY_ACCESS_JSON": json.dumps({
            "network": {"name": "Network Supply", "admin": admin_key, "buyers": {"demobuyer": buyer_key}},
            "brew": {"name": "Brew Supply", "admin": brew_admin_key, "buyers": {"demobuyer": brew_buyer_key}},
        }),
    }, clear=True):
        app = create_app(Settings.from_env())
        async with app.router.lifespan_context(app):
            def transport(key=None):
                headers = {"Authorization": f"Bearer {key}"} if key else {}
                return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local.test",
                                         headers=headers)
            async with (transport() as client, transport(admin_key) as admin, transport(buyer_key) as buyer,
                        transport(brew_admin_key) as brew_admin, transport(brew_buyer_key) as brew_buyer):
                count, ms = await core(admin)
                await open_buyer_sessions(client, buyer)
                report = {"payment_writes": False, "mode": "live_provider" if with_ai else "catalog_only",
                          "network_provisioning": {"configurations": 1, "http_actions": count,
                                                   "http_ms": ms, "total_ms": round((perf_counter()-setup_start)*1000, 3)}}
                tracked_path = None
                if with_ai:
                    report["scenario_delay_seconds"] = scenario_delay
                    report["agent"], tracked_path = await live(client, buyer, env["LLM_API_KEY"],
                                                               scenario_delay=scenario_delay)
                report["core"] = await evidence(client, admin, buyer, brew_admin, brew_buyer)
                if tracked_path:
                    current = await request(buyer, "GET", tracked_path)
                    require(current["state"] == "unavailable", "Network LLM-originated offer was not reassessed")
                    report["agent"][-1]["after_catalog_stock_change"] = current["state"]
                return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ai", action="store_true", help="Use the actual configured model")
    parser.add_argument("--scenario-delay", type=float, default=DEFAULT_SCENARIO_DELAY,
                        help="Minimum seconds between live scenarios (default: %(default)s)")
    args = parser.parse_args(argv)
    if not 0 <= args.scenario_delay <= MAX_SCENARIO_DELAY:
        parser.error(f"--scenario-delay must be between 0 and {MAX_SCENARIO_DELAY}")
    logging.disable(logging.INFO)
    try:
        report = asyncio.run(run(args.ai, scenario_delay=args.scenario_delay))
    except RuntimeError as exc:
        parser.exit(2, str(exc) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    scenarios = report.get("agent", [])
    return int(args.ai and (not scenarios or any(not item["matched"] for item in scenarios)))


if __name__ == "__main__":
    raise SystemExit(main())
