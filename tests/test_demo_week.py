"""Mock hosted protocol + provider. Never use credentials, network or wall-clock waits."""

import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from kairos import demo_week, meta_strategy, okx_cycle
from kairos.domain import SafetyError, dec
from kairos.research_signals import Setup
from tests import test_meta_okx, test_okx_strategies


class WeekTests(unittest.IsolatedAsyncioTestCase):
    configure = test_okx_strategies.DemoStrategyTests.configure
    book = test_okx_strategies.DemoStrategyTests.book
    preview = test_okx_strategies.DemoStrategyTests.preview
    bullish_context = test_meta_okx.MetaDemoTests.bullish_context

    async def asyncSetUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "KAIROS_DEMO_AI_MODEL": demo_week.MODEL,
                    "KAIROS_DEMO_AI_BUDGET_USD": "0.5",
                    "KAIROS_DEMO_OPENAI_KEY": "fixture",
                },
            )
        )
        self.now = int(time.time()) // 900 * 900 + 3
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        await test_okx_strategies.DemoStrategyTests.asyncSetUp(self)
        self.provider = self.enterContext(patch.object(self.venue, "post", create=True))
        self.answer = MagicMock(status=200)
        self.provider.return_value.__aenter__.return_value = self.answer
        self.answer.json = AsyncMock(
            return_value={
                "model": demo_week.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": "enter"}}],
                "usage": {"prompt_tokens": 220, "completion_tokens": 1},
            }
        )

    async def proposal(self):
        return await self.preview(
            ai_week=True, allocation="100", budget="1000", duration_seconds=demo_week.SECONDS
        )

    async def arm(self):
        p = await self.proposal()
        await okx_cycle.authorize(self.engine, p["id"], p["confirmation"])
        s = meta_strategy.snapshot(self.engine)
        s["baseline_after"] = self.now - 903
        self.bullish_context(s)
        self.store.put(meta_strategy.key(self.engine), s)
        self.setup = Setup(
            "fib-meta",
            self.now - 3,
            dec(50000),
            dec(49000),
            dec(54000),
            {"selected_strategy": "fib-ema", "candidate_id": "test-bar"},
        )
        self.enterContext(
            patch.object(meta_strategy, "history", AsyncMock(return_value=self.setup))
        )
        return p

    async def test_separate_gate_one_use_phrase_and_no_preview_spend(self):
        with (
            patch.dict(os.environ, {"KAIROS_DEMO_AI_BUDGET_USD": "0"}),
            self.assertRaisesRegex(SafetyError, "disabled"),
        ):
            await self.proposal()
        with self.assertRaisesRegex(SafetyError, "100 untouched"):
            await self.preview(ai_week=True)
        with self.assertRaisesRegex(SafetyError, "seven days"):
            await self.preview(duration_seconds=demo_week.SECONDS)
        p = await self.proposal()
        with self.assertRaisesRegex(SafetyError, "explicit confirmation"):
            await okx_cycle.authorize(self.engine, p["id"], "AUTHORIZE OKX DEMO STRATEGY")
        with (
            patch.dict(os.environ, {"KAIROS_DEMO_AI_BUDGET_USD": "2"}),
            self.assertRaisesRegex(SafetyError, "terms changed"),
        ):
            await okx_cycle.authorize(self.engine, p["id"], p["confirmation"])
        self.assertFalse(self.engine.armed)
        self.provider.assert_not_called()

    async def test_entry_checks_provider_receipt_and_reduces_without_another_call(self):
        p = await self.arm()
        await self.engine.tick()
        self.assertTrue(self.engine.running, self.engine.last_error)
        (order,) = self.engine.orders()
        self.assertEqual(order["side"], "buy")
        self.assertLessEqual(dec(order["risk_plan"]["requested_stop_risk"]), 1)
        audit = demo_week.ledger(self.engine, p)
        self.assertLess(dec(audit["reserved_usd"]), demo_week.RESERVE)
        self.assertFalse(self.provider.call_args.kwargs["allow_redirects"])
        self.assertNotIn(
            "account", self.provider.call_args.kwargs["json"]["messages"][1]["content"]
        )
        self.clock.return_value += 61
        with self.assertRaisesRegex(SafetyError, "expired model"):
            demo_week.check_buy(self.engine, p, order)
        self.clock.return_value = meta_strategy.snapshot(self.engine)["position"]["deadline"] + 1
        self.book()
        await self.engine.tick()
        self.assertEqual([o["side"] for o in self.engine.orders()], ["buy", "sell"])
        self.provider.assert_called_once()
        await self.engine.stop()
        result = self.store.get("okx-operation")["week_result"]
        self.assertFalse(result["cash_goal_met"])
        self.assertEqual(self.store.get("okx-operation")["inference"], audit)
        self.assertEqual(result["reserved_inference_usd"], audit["reserved_usd"])

    async def test_unknown_inference_consumes_slot_and_budget_without_fallback(self):
        p = await self.arm()
        self.answer.json.side_effect = TimeoutError
        await self.engine.tick()
        self.setup.facts["candidate_id"] = "another-confirmation"
        await self.engine.tick()
        self.assertEqual(self.engine.orders(), [])
        self.assertTrue(self.engine.running, self.engine.last_error)
        self.provider.assert_called_once()
        self.assertEqual(dec(demo_week.ledger(self.engine, p)["reserved_usd"]), demo_week.RESERVE)

    async def test_cash_is_a_decision_and_same_bar_is_not_billed_twice(self):
        p = await self.arm()
        self.answer.json.return_value["choices"][0]["message"]["content"] = "cash"
        await self.engine.tick()
        await self.engine.tick()
        self.provider.assert_called_once()
        self.assertEqual(self.engine.orders(), [])
        self.assertEqual(demo_week.ledger(self.engine, p)["calls"]["test-bar"]["choice"], "cash")

    async def test_malformed_model_action_cannot_supply_an_order(self):
        await self.arm()
        self.answer.json.return_value["choices"][0]["message"]["content"] = {
            "side": "buy",
            "size": 1000,
        }
        await self.engine.tick()
        self.assertEqual(self.engine.orders(), [])
        self.assertTrue(self.engine.running)

    async def test_stop_during_inference_wins_over_entry(self):
        await self.arm()
        result = self.answer.json.return_value

        async def revoke():
            self.engine.stop_generation += 1
            self.engine.armed = self.engine.running = False
            return result

        self.answer.json.side_effect = revoke
        await self.engine.tick()
        self.assertEqual(self.engine.orders(), [])
        self.assertIsNone(meta_strategy.snapshot(self.engine)["position"])
