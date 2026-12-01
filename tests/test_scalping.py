import time
import unittest
from unittest.mock import AsyncMock, patch

from kairos import scalping
from kairos.domain import SafetyError, dec
from kairos.engine import Engine
from kairos.store import Store
from tests.helpers import BTC, book, fake_jev, fake_kraken
from tests.test_futures import PAIR, fake_futures


def candles(short=False, now=None):
    cutoff = int(now or time.time()) // 60 * 60
    closes = [dec("100.4") if i % 2 else dec("99.6") for i in range(29)] + [dec(96), dec("98.5")]
    if short:
        closes = [200 - p for p in closes]
    return [
        [
            cutoff - (31 - i) * 60,
            str(p),
            str(p + dec(".1")),
            str(p - dec(".1")),
            str(p),
            "0",
            "10",
            1,
        ]
        for i, p in enumerate(closes)
    ]


class ScalpingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Keep funding tests within one hour and away from UTC day boundaries.
        self.clock = patch("time.time", return_value=int(time.time()) // 3600 * 3600 + 600).start()
        self.addCleanup(patch.stopall)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.spot, self.future, self.jev = fake_kraken(), fake_futures(), fake_jev()
        self.jev.key = ""
        self.bid, self.ask, self.depth = "98.4", "98.5", "100"
        self.spot.book = AsyncMock(side_effect=lambda p: book(p, self.bid, self.ask, self.depth))
        self.future.book = AsyncMock(side_effect=lambda p: book(p, self.bid, self.ask, self.depth))
        self.spot.marks = AsyncMock(side_effect=lambda pairs: {p.id: dec(self.bid) for p in pairs})
        self.future.market = AsyncMock(
            side_effect=lambda p: {"markPrice": self.bid, "fundingRate": "0", "postOnly": False}
        )
        self.spot.candles = AsyncMock(side_effect=lambda *args: candles())
        self.future.completed_candles = AsyncMock(side_effect=lambda *args: candles())
        self.engine = Engine(self.store, self.spot, self.jev, lambda *_: None, futures=self.future)
        await self.engine.initialize()
        await self.engine.configure(
            {
                **self.engine.settings,
                "strategy": "scalp",
                "order_size": "200",
                "max_exposure": "500",
            }
        )

    def snapshot(self):
        return scalping.snapshot(self.engine)

    async def test_live_paths_refuse_scalping_even_with_both_gates_enabled(self):
        self.spot.allow_live = True
        with self.assertRaisesRegex(SafetyError, "paper-only"):
            await self.engine.set_mode("trading", "ENABLE LIVE TRADING")
        self.engine.mode = "trading"
        self.engine.running = True
        with self.assertRaisesRegex(SafetyError, "paper-only"):
            await self.engine.place(BTC, "buy", dec(1), dec(100), book())
        with self.assertRaisesRegex(SafetyError, "paper-only"):
            await self.engine.futures.place(PAIR, "buy", dec(1), dec(100), book(PAIR))
        self.spot.add.assert_not_awaited()
        self.future.request.assert_not_awaited()

    async def test_position_blocks_strategy_change_and_paper_reset_clears_only_paper(self):
        ledger = self.engine.ledger()
        ledger["balances"][BTC.base] = "0.1"
        self.store.put("ledger:dry-run", ledger)
        self.store.put(
            scalping.key(self.engine),
            {"position": {"id": "legacy", "stop": "98", "deadline": 1791000000}},
        )
        with self.assertRaisesRegex(SafetyError, "scalp position"):
            await self.engine.configure({**self.engine.settings, "strategy": "htf"})
        self.store.put("ledger:trading", {"balances": {"ZUSD": "333"}, "initial": "333"})
        await self.engine.reset_paper()
        self.assertIsNone(self.snapshot()["position"])
        self.assertEqual(self.store.get("ledger:trading")["balances"]["ZUSD"], "333")

    async def test_unrelated_holdings_are_not_adopted_and_exit_flag_cannot_open(self):
        ledger = self.engine.ledger()
        ledger["balances"][BTC.base] = "1"
        self.store.put("ledger:dry-run", ledger)
        with self.assertRaisesRegex(SafetyError, "retired"):
            await self.engine.start()
        self.engine.running = True
        with self.assertRaises(SafetyError):
            await self.engine.place(BTC, "buy", dec(1), dec(100), book(), exit_only=True)
        self.assertEqual(self.store.orders(), [])
