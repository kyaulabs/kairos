"""Runtime admission tests using the existing offline OKX protocol fixture."""

import unittest

from aiohttp.test_utils import TestClient, TestServer

from kairos.okx_cycle import confirmation
from kairos.web import create_app
from tests import test_okx_strategies as fixtures


class OKXRetirementTests(unittest.IsolatedAsyncioTestCase):
    configure = fixtures.DemoStrategyTests.configure
    book = fixtures.DemoStrategyTests.book
    preview = fixtures.DemoStrategyTests.preview
    posts = fixtures.DemoStrategyTests.posts

    async def asyncSetUp(self):
        await fixtures.DemoStrategyTests.asyncSetUp(self)
        self.app = create_app(self.engine, "https://kairos.test")
        self.web = TestClient(TestServer(self.app))
        await self.web.start_server()
        self.addAsyncCleanup(self.web.close)
        self.headers = {"Origin": "https://kairos.test", "X-CSRF-Token": self.app["csrf"]}

    async def post(self, action, data):
        return await self.web.post(f"/api/{action}", json=data, headers=self.headers)

    async def saved_retired_preview(self, kind):
        old = await self.preview()
        self.engine.settings["strategy"] = "dca"
        old.update(
            kind=kind,
            strategy="dca",
            confirmation=confirmation(self.engine, kind),
            settings_id=self.engine.settings_id(),
        )
        self.store.put("okx-preview:" + old["id"], old)
        return old

    async def test_retired_preview_and_old_consent_fail_before_venue_io(self):
        old = await self.saved_retired_preview("strategy")
        key = "okx-preview:" + old["id"]
        calls = list(self.venue.calls)
        for kind, error in (("strategy", "retired"), ("twap", "save TWAP")):
            response = await self.post("okx-preview", {"kind": kind})
            self.assertEqual(response.status, 409)
            self.assertIn(error, (await response.json())["error"])
        response = await self.post(
            "okx-authorize", {"preview_id": old["id"], "confirmation": old["confirmation"]}
        )
        self.assertEqual(response.status, 409)
        self.assertIn("retired", (await response.json())["error"])
        self.assertEqual(self.store.get(key), old)
        self.assertIsNone(self.store.get("okx-operation"))
        self.assertFalse(self.engine.running or self.engine.armed)
        self.assertEqual(self.venue.calls, calls)

    async def test_old_twap_preview_cannot_run_a_retired_schedule(self):
        # Model a TWAP-kind preview from when that endpoint didn't require TWAP settings.
        old = await self.saved_retired_preview("twap")
        key = "okx-preview:" + old["id"]
        calls = list(self.venue.calls)
        response = await self.post(
            "okx-authorize", {"preview_id": old["id"], "confirmation": old["confirmation"]}
        )
        self.assertEqual(response.status, 409)
        self.assertIn("saved TWAP", (await response.json())["error"])
        self.assertEqual(self.store.get(key), old)
        self.assertIsNone(self.store.get("okx-operation"))
        self.assertEqual(self.venue.calls, calls)

    async def test_fibonacci_keeps_exact_finite_preview_and_consent(self):
        contract = await (await self.web.get("/api/settings-schema")).json()
        self.assertEqual(set(contract["fields"]["strategy"]["choices"]), {"fib-meta", "twap"})
        self.assertTrue(contract["strategies"]["htf"]["retired"])
        self.engine.settings.update(strategy="fib-meta", fib_stop_pct="2", fib_target_pct="4")
        response = await self.post(
            "okx-preview",
            {"kind": "strategy", "pair": self.pair.id, "budget": "25", "duration_seconds": 60},
        )
        self.assertEqual(response.status, 200, await response.text())
        proposal = (await response.json())["preview"]
        self.assertEqual(proposal["strategy"], "fib-meta")
        self.assertFalse(self.engine.running or self.engine.armed)
        response = await self.post(
            "okx-authorize",
            {"preview_id": proposal["id"], "confirmation": proposal["confirmation"]},
        )
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue(self.engine.running and self.engine.armed)
        self.assertEqual(self.engine.authorization["duration_seconds"], 60)
        self.assertEqual(self.posts(), [])
