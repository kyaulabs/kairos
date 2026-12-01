"""Offline native-protocol fixtures, not evidence of hosted strategy fills."""

import asyncio
import copy
import time
import unittest
from unittest.mock import AsyncMock, patch

from kairos import okx_cycle
from kairos.domain import SafetyError, dec
from kairos.okx import PendingOKXBook
from kairos.okx_engine import OKXEngine
from kairos.store import Store
from tests.test_okx import instrument
from tests.test_okx_engine import Venue


class DemoStrategyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        market = {
            **instrument(),
            "instId": "BTC-USDC",
            "quoteCcy": "USDC",
            "tradeQuoteCcyList": ["USDC"],
        }
        self.venue = Venue(market)
        self.client = self.venue.client
        await self.client.catalog()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.engine = OKXEngine(self.store, self.client, AsyncMock(), lambda *_: None)
        self.pair = self.client.resolve("okx-demo:BTC-USDC:USDC")
        self.engine.settings.update(
            pair=self.pair.id,
            quote="USDC",
            strategy="fib-meta",
            fib_stop_pct="2",
            fib_target_pct="4",
        )
        self.original_configure = self.client.market_data.configure
        self.client.market_data.configure = self.configure
        await self.configure([self.pair])
        self.addAsyncCleanup(self.client.market_data.close)
        self.addAsyncCleanup(self.engine.htf_review.close)

    async def configure(self, pairs, **kwargs):
        session, self.client.session = self.client.session, None
        try:
            await self.original_configure(pairs, **kwargs)
        finally:
            self.client.session = session
        feed = self.client.market_data
        if not feed.task:
            feed.task = asyncio.create_task(asyncio.sleep(1000))
        for pair in pairs:
            self.book(pair)

    def book(self, pair=None):
        pair = pair or self.pair
        feed = self.client.market_data
        arg = feed.argument(pair)
        feed.message({"event": "subscribe", "arg": arg})
        feed.message(
            {
                "arg": arg,
                "data": [
                    {
                        "ts": str(int(time.time() * 1000)),
                        "bids": [["49999.9", "1", "0", "1"]],
                        "asks": [["50000", "1", "0", "1"]],
                    }
                ],
            }
        )
        return feed.books[pair.id]

    async def preview(self, **values):
        return await okx_cycle.preview(
            self.engine,
            {
                "kind": "strategy",
                "pair": self.pair.id,
                "allocation": "500",
                "budget": "25",
                "duration_seconds": 60,
                "max_orders": 4,
                **values,
            },
        )

    async def authorize(self, **values):
        proposal = await self.preview(**values)
        await okx_cycle.authorize(self.engine, proposal["id"], proposal["confirmation"])
        return proposal

    def posts(self):
        return [call for call in self.venue.calls if call[0] == "POST"]

    async def test_native_bounded_book_timeout_has_a_specific_read_only_type(self):
        with patch("kairos.okx_data.time.monotonic", side_effect=[0, 11]):
            with self.assertRaises(PendingOKXBook):
                await self.client.market_data.book(self.pair)

    async def test_native_candles_no_forming_bar_promotion_or_parity_fallback(self):
        rows = await self.client.bars(self.pair, 60)
        cutoff = int(time.time()) // 3600 * 3600
        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[-1][0], cutoff - 3600)
        self.assertEqual(self.engine.htf_review.policy, "okx-us-confirmed-native-bars-v1")
        self.client.instruments[self.pair.id]["quoteCcy"] = "USD"
        with self.assertRaisesRegex(SafetyError, "parity"):
            await self.client.bars(self.pair, 60)
        self.assertEqual(self.posts(), [])

    async def test_native_candle_duplicates_and_false_completion_block(self):
        original = await self.client.request(
            "GET",
            "/api/v5/market/candles",
            params={"instId": "BTC-USDC", "bar": "1H", "limit": "31"},
        )
        for transform in (
            lambda rows: rows + [rows[-1]],
            lambda rows: [[*rows[0][:-1], "1"], *rows[1:]],
        ):
            with patch.object(
                self.client, "request", AsyncMock(return_value=transform(copy.deepcopy(original)))
            ):
                with self.assertRaises(SafetyError):
                    await self.client.bars(self.pair, 60)
        self.assertEqual(self.posts(), [])

    async def test_bounds_count_fee_increase_and_market_mismatch_never_submit(self):
        await self.authorize(max_orders=1)
        for side, price in (("buy", "60000"), ("sell", "40000")):
            with self.assertRaisesRegex(SafetyError, "absolute"):
                await self.engine.place(self.pair, side, dec(".0001"), dec(price), self.book())
        self.engine.fees.rates[self.pair.id]["taker_bps"] = "11"
        with self.assertRaisesRegex(SafetyError, "fee allowance"):
            await self.engine.place(self.pair, "buy", dec(".0001"), dec("50000"), self.book())
        self.engine.fees.rates[self.pair.id]["taker_bps"] = "10"
        consumed = {"id": "used-attempt", "authorization_id": self.engine.authorization["id"]}
        with patch.object(self.engine, "orders", return_value=[consumed]):
            with self.assertRaisesRegex(SafetyError, "attempt count"):
                await self.engine.place(self.pair, "buy", dec(".0001"), dec("50000"), self.book())
        self.assertEqual(self.posts(), [])

    async def test_invalid_basket_never_persists_settings_or_retargets_books(self):
        before = copy.deepcopy(self.engine.settings)
        saved = self.store.get("settings")
        selected = dict(self.client.market_data.pairs)
        with self.assertRaises(SafetyError):
            await self.engine.configure(
                {**before, "strategy": "rebalance", "rebalance_targets": "BTC/USD=50,CASH=50"}
            )
        self.assertEqual(self.engine.settings, before)
        self.assertEqual(self.store.get("settings"), saved)
        self.assertEqual(self.client.market_data.pairs, selected)
        self.assertEqual(self.posts(), [])

    async def test_demo_budget_and_live_capability_fail_closed(self):
        with self.assertRaisesRegex(SafetyError, "allocation/exposure"):
            await self.preview(budget="501")
        self.client._environment = "live"
        with self.assertRaisesRegex(SafetyError, "Demo only"):
            await self.preview()
        with self.assertRaises(SafetyError):
            self.engine.validate_capabilities(self.engine.settings)
        self.assertEqual(self.posts(), [])
