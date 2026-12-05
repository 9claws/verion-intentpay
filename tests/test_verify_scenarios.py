import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from deploy import verify_scenarios
from intentpay.agent import Agent, CLARIFICATIONS, LlmFailure, offer_message
from intentpay.models import Criteria, DomainError


class VerifyScenariosTest(unittest.TestCase):
    def run_cli(self, *, reject_first_turn=False, wrong_quantity=False, omit_save=False, omit_shortage=False,
                retry_after=None, scenario_delay=0, empty_shortage_first_turn=False):
        reached = []

        async def agent_response(agent, store_id, buyer, message, *, allow_save, history):
            reached.append((store_id, buyer))
            if store_id == "network":
                criteria = verify_scenarios.NETWORK
            elif store_id.endswith("-studio"):
                if message.startswith("С коллегой"):
                    if retry_after is not None:
                        raise LlmFailure("llm_unavailable", "provider", "http_status", 429, retry_after=retry_after)
                    if reject_first_turn:
                        raise DomainError("llm_unavailable", 502)
                    return {"message": CLARIFICATIONS["budget"]}
                criteria = verify_scenarios.STUDIO
            else:
                criteria = verify_scenarios.BREW
                if "4 тысячи" in message:
                    criteria = criteria | {"budget_minor": 400000}
                elif message.startswith("Для мероприятия"):
                    self.assertFalse(allow_save)
                    if empty_shortage_first_turn:
                        raise LlmFailure("llm_empty_response", "response", "empty_message")
                    return {"message": CLARIFICATIONS["quantity"], "clarification": "quantity"}
                elif message.startswith("Подтверждаю"):
                    self.assertTrue(allow_save)
                    self.assertIn("Бюджет 120 тысяч", history[0]["content"])
                    criteria = verify_scenarios.BREW_SHORTAGE
                    shortage_requirements = [
                        need | {"quantity": 10} if wrong_quantity and need["role"] == "dripper" else need
                        for need in criteria["needs"]
                    ]
                    criteria = criteria | {"needs": shortage_requirements}
            validated = Criteria.model_validate(criteria)
            offer = agent.store.quote(store_id, validated) | {"criteria": validated.model_dump()}
            saved = agent.store.save_intent(store_id, buyer, validated) if allow_save and not omit_save else None
            tools = []
            if allow_save and not omit_shortage:
                tools.append({"name": "check_availability", "ok": True,
                              "result": agent.store.availability(store_id, "grinder-1", 20)})
            return {"message": offer_message(offer, saved), "offer": offer, "saved_intent": saved, "tool_calls": tools}

        output = io.StringIO()
        with patch.dict("os.environ", {
            "LLM_BASE_URL": "https://llm.example.invalid/v1",
            "LLM_MODEL": "test-model",
            "LLM_API_KEY": "cli-regression-placeholder",
        }), patch.object(Agent, "run", agent_response), redirect_stdout(output), (
            patch.object(verify_scenarios.asyncio, "sleep", return_value=None)
        ) as sleep:
            code = verify_scenarios.main(["--ai", "--scenario-delay", str(scenario_delay)])
        self.scenario_pauses = [call.args[0] for call in sleep.await_args_list]
        return code, json.loads(output.getvalue()), reached

    def test_chat_uses_public_session_and_separate_network_credentials(self):
        code, report, reached = self.run_cli()
        self.assertEqual(code, 0)
        self.assertFalse(report["payment_writes"])
        self.assertEqual([item["shop"] for item in report["agent"]],
                         ["studio", "brew", "brew", "brew", "network"])
        self.assertTrue(all(turn["http"] == 200 for item in report["agent"] for turn in item["turns"]))
        self.assertEqual(len(reached), 7)
        public_store, public_buyer = reached[0]
        self.assertTrue(public_store.startswith("demo-"))
        prefix = public_store.removesuffix("-studio")
        self.assertEqual(reached[:6], [(f"{prefix}-{shop}", public_buyer)
                                      for shop in ("studio", "studio", "brew", "brew", "brew", "brew")])
        self.assertEqual(reached[-1], ("network", "demobuyer"))
        self.assertTrue(report["agent"][-1]["saved_with_explicit_consent"])
        self.assertEqual(report["agent"][-1]["after_catalog_stock_change"], "unavailable")
        shortage = report["agent"][3]
        self.assertTrue(shortage["checks"]["stock_shortage"])
        self.assertTrue(shortage["checks"]["saved_once_with_explicit_consent"])
        self.assertEqual(shortage["turns"][0]["result"]["clarification"], "quantity")
        self.assertEqual(shortage["turns"][1]["result"]["saved_intent"]["state"], "unavailable")

    def test_earlier_http_error_fails_scenario_and_cli_even_after_matching_offer(self):
        code, report, _ = self.run_cli(reject_first_turn=True)
        self.assertEqual(code, 1)
        studio = report["agent"][0]
        self.assertEqual([turn["http"] for turn in studio["turns"]], [502, 200])
        self.assertEqual(studio["turns"][-1]["result"]["offer"]["amount_minor"], 2750000)
        self.assertFalse(studio["matched"])
        self.assertTrue(all(item["matched"] for item in report["agent"][1:]))

    def test_unavailable_outcome_does_not_hide_changed_quantity(self):
        code, report, _ = self.run_cli(wrong_quantity=True)
        self.assertEqual(code, 1)
        shortage = report["agent"][3]
        self.assertTrue(shortage["checks"]["state_and_amount"])
        self.assertFalse(shortage["checks"]["requirements"])
        self.assertFalse(shortage["matched"])

    def test_shortage_scenario_requires_both_tool_evidence_and_saved_intent(self):
        for kwargs, check in (
            ({"omit_save": True}, "saved_once_with_explicit_consent"),
            ({"omit_shortage": True}, "stock_shortage"),
        ):
            with self.subTest(check=check):
                code, report, _ = self.run_cli(**kwargs)
                self.assertEqual(code, 1)
                shortage = report["agent"][3]
                self.assertFalse(shortage["checks"][check])
                self.assertFalse(shortage["matched"])

    def test_shortage_keeps_failed_user_turn_but_http_error_still_fails_scenario(self):
        code, report, _ = self.run_cli(empty_shortage_first_turn=True)
        self.assertEqual(code, 1)
        shortage = report["agent"][3]
        self.assertEqual([turn["http"] for turn in shortage["turns"]], [502, 200])
        self.assertTrue(shortage["checks"]["budget"])
        self.assertTrue(shortage["checks"]["saved_once_with_explicit_consent"])
        self.assertFalse(shortage["checks"]["http"])
        self.assertFalse(shortage["matched"])

    def test_live_scenarios_use_configured_pause_and_respect_provider_cooldown(self):
        code, report, reached = self.run_cli(retry_after=13, scenario_delay=8)
        self.assertEqual(code, 1)
        self.assertEqual(len(report["agent"][0]["turns"]), 1)
        self.assertEqual(len(reached), 6)
        self.assertEqual(self.scenario_pauses, [13, 8, 8, 8])
        self.assertTrue(all(item["matched"] for item in report["agent"][1:]))

        code, report, reached = self.run_cli(retry_after=90, scenario_delay=8)
        self.assertEqual(code, 1)
        self.assertEqual(len(reached), 1)
        self.assertEqual(self.scenario_pauses, [])
        self.assertEqual(report["agent"][0]["remaining_scenarios_skipped"], 4)
