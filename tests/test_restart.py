"""Restart recovery uses offline native-protocol fixtures, never hosted orders."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from kairos import frontend, restart
from kairos import web as worker_web
from kairos.domain import SafetyError
from kairos.okx_engine import OKXEngine
from tests import test_okx_strategies as fixtures
from tests.helpers import sign_in_gateway


class ControlTests(unittest.TestCase):
    def test_private_stable_control_and_durable_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            first = restart.Control(directory)
            before = first.read()
            second = restart.Control(directory)
            self.assertEqual(before, second.read())
            self.assertEqual(first.revoke(), 1)
            self.assertFalse(second.matches(before))
            self.assertEqual(second.read()["csrf"], before["csrf"])
            self.assertEqual(first.path.stat().st_mode & 0o777, 0o600)
            # Replacing a missing control creates a new epoch, never revives a checkpoint.
            current = first.read()
            first.path.unlink()
            replacement = restart.Control(directory)
            self.assertFalse(replacement.matches(current))

    def test_control_rejects_public_permissions_symlinks_and_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            control = restart.Control(directory)
            control.path.chmod(0o644)
            with self.assertRaises(SafetyError):
                control.read()
            control.path.chmod(0o600)
            control.path.write_text('{"format":1,"generation":true}')
            with self.assertRaises(SafetyError):
                control.read()
            control.path.unlink()
            control.path.symlink_to(Path(directory) / "missing")
            with self.assertRaises(OSError):
                control.read()


class NativeRestartTests(unittest.IsolatedAsyncioTestCase):
    configure = fixtures.DemoStrategyTests.configure
    book = fixtures.DemoStrategyTests.book
    preview = fixtures.DemoStrategyTests.preview
    authorize = fixtures.DemoStrategyTests.authorize
    posts = fixtures.DemoStrategyTests.posts

    async def asyncSetUp(self):
        await fixtures.DemoStrategyTests.asyncSetUp(self)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.control = restart.Control(self.directory.name)
        self.engine.restart_control = self.control
        self.store.put("settings", self.engine.settings)
        await self.authorize(duration_seconds=3600)

    def new_engine(self):
        engine = OKXEngine(
            self.store, self.client, AsyncMock(), lambda *_: None, restart_control=self.control
        )
        self.addAsyncCleanup(engine.htf_review.close)
        return engine

    async def test_deployed_retirement_does_not_resume_an_old_eligible_checkpoint(self):
        settings = {**self.engine.settings, "strategy": "htf", "htf_policy": "multibar-v2"}
        self.store.put("settings", settings)
        ledger = self.engine.ledger()
        original = {**self.store.get("okx-operation"), "strategy": "htf"}
        self.store.put("okx-operation", original)
        self.store.put(restart.CHECKPOINT, {"scope": original, "format": 1, **self.control.read()})
        resumed = self.new_engine()
        await resumed.initialize()
        self.assertFalse(resumed.running or resumed.armed)
        self.assertIsNone(resumed.authorization)
        self.assertIsNone(self.store.get(restart.CHECKPOINT))
        interrupted = self.store.get("okx-operation")
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertIn("No operation is replayed", interrupted["message"])
        self.assertEqual(interrupted["id"], original["id"])
        self.assertEqual(interrupted["deadline"], original["deadline"])
        self.assertEqual(resumed.ledger(), ledger)
        self.assertEqual(resumed.settings, settings)
        self.assertEqual(self.posts(), [])

    async def test_gateway_stop_seen_before_watcher_does_not_create_a_failure_report(self):
        self.control.revoke()
        await self.engine.tick()
        self.assertFalse(self.engine.running)
        self.assertEqual(self.store.get("okx-operation")["status"], "running")
        await self.engine.stop()
        self.assertEqual(self.store.get("okx-operation")["status"], "STOPPED")
        self.assertEqual(self.posts(), [])

    async def test_watcher_observation_does_not_generate_an_endless_stop_loop(self):
        marker = self.control.read()
        await self.engine.stop()
        generation = self.control.read()["generation"]
        app = {"restart_control": self.control, "stop_marker": marker, "engine": self.engine}
        task = asyncio.create_task(worker_web.watch_stop(app))
        try:
            await asyncio.sleep(0.35)
            self.assertEqual(self.control.read()["generation"], generation)
            self.assertEqual(self.store.get("okx-operation")["status"], "STOPPED")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_stop_is_durable_before_waiting_for_the_engine_lock(self):
        await self.engine.lock.acquire()
        stopped = asyncio.create_task(self.engine.stop())
        await asyncio.sleep(0)
        self.assertIsNone(self.store.get(restart.CHECKPOINT))
        self.assertFalse(self.engine.running)
        self.engine.lock.release()
        await stopped
        resumed = self.new_engine()
        await resumed.initialize()
        self.assertFalse(resumed.running)
        self.assertEqual(self.store.get("okx-operation")["status"], "STOPPED")

    async def test_stop_during_authorization_cannot_be_adopted_as_a_new_generation(self):
        await self.engine.stop()
        proposal = await self.preview(duration_seconds=3600)
        original = self.engine.valuation

        async def stopped(*args, **kwargs):
            self.control.revoke()
            return await original(*args, **kwargs)

        from kairos import okx_cycle

        with patch.object(self.engine, "valuation", stopped):
            with self.assertRaises(SafetyError):
                await okx_cycle.authorize(self.engine, proposal["id"], proposal["confirmation"])
        self.assertFalse(self.engine.running)
        self.assertIsNone(self.store.get(restart.CHECKPOINT))
        self.assertEqual(self.posts(), [])


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.control = restart.Control(self.directory.name)
        self.worker = web.Application()
        self.received = []
        self.stops = 0

        async def state(request):
            return web.json_response(
                {"version": "worker-fixture", "running": True, "csrf": self.control.read()["csrf"]}
            )

        async def action(request):
            self.received.append((request.path, await request.json()))
            return web.json_response({"running": False})

        async def closed(app):
            self.stops += 1

        self.next_event = asyncio.Event()

        async def stream(request):
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b"data: before\n\n")
            await self.next_event.wait()
            await response.write(b"data: after\n\n")
            return response

        self.worker.router.add_get("/api/events", stream)
        self.worker.router.add_get("/api/state", state)
        self.worker.router.add_post("/api/{action}", action)
        self.worker.on_shutdown.append(closed)
        self.runner = web.AppRunner(self.worker)
        await self.runner.setup()
        await web.UnixSite(self.runner, str(Path(self.directory.name) / "engine.sock")).start()
        self.addAsyncCleanup(self.runner.cleanup)
        self.client = await self.gateway()
        self.headers = {
            "Origin": "https://kairos.test",
            "X-CSRF-Token": self.control.read()["csrf"],
        }

    async def gateway(self):
        client = TestClient(
            TestServer(frontend.create_app(self.directory.name, "https://kairos.test"))
        )
        await client.start_server()
        self.addAsyncCleanup(client.close)
        await sign_in_gateway(client)
        return client

    async def test_gateway_restart_does_not_stop_worker_or_revoke_permission(self):
        before = self.control.read()
        state = await (await self.client.get("/api/state")).json()
        self.assertTrue(state["running"] and state["separate_worker"])
        self.assertEqual(state["worker_version"], "worker-fixture")
        await self.client.close()
        self.assertEqual(self.stops, 0)
        again = await self.gateway()
        self.assertTrue((await (await again.get("/api/state")).json())["running"])
        self.assertEqual(self.control.read(), before)
        self.assertEqual(self.received, [])

    async def test_origin_csrf_json_and_body_limits_preserve_stop_security(self):
        before = self.control.read()
        for headers in (
            {},
            {"Origin": "https://evil.test", "X-CSRF-Token": self.headers["X-CSRF-Token"]},
            {"Origin": "https://kairos.test", "X-CSRF-Token": "bad"},
        ):
            response = await self.client.post("/api/stop", json={}, headers=headers)
            self.assertEqual(response.status, 403)
        response = await self.client.post(
            "/api/stop",
            data="not JSON",
            headers={**self.headers, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status, 400)
        response = await self.client.post(
            "/api/stop", json={"big": "x" * 20000}, headers=self.headers
        )
        self.assertEqual(response.status, 413)
        self.assertEqual(self.control.read(), before)
        self.assertEqual(self.received, [])

    async def test_stop_is_durable_when_worker_is_offline_and_requests_are_not_retried(self):
        await self.runner.cleanup()
        before = self.control.read()["generation"]
        response = await self.client.post("/api/stop", json={}, headers=self.headers)
        self.assertEqual(response.status, 202)
        self.assertTrue((await response.json())["stop_recorded"])
        self.assertEqual(self.control.read()["generation"], before + 1)
        response = await self.client.post("/api/start", json={}, headers=self.headers)
        self.assertEqual(response.status, 503)
        self.assertEqual(self.received, [])
        response = await self.client.get("/api/control")
        self.assertTrue((await response.json())["stop_available"])
        self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])

    async def test_worker_watcher_keeps_startup_stop_and_stop_during_settlement(self):
        marker = self.control.read()
        self.control.revoke()  # Accepted before the watcher starts.
        settled = asyncio.Event()
        calls = []

        async def stop():
            calls.append(self.control.read()["generation"])
            if len(calls) == 1:
                self.control.revoke()  # Another Stop arrives while the first is settling.
            else:
                settled.set()

        app = {
            "restart_control": self.control,
            "stop_marker": marker,
            "engine": SimpleNamespace(stop=stop),
        }
        task = asyncio.create_task(worker_web.watch_stop(app))
        try:
            await asyncio.wait_for(settled.wait(), 2)
            self.assertEqual(calls, [1, 2])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_watcher_does_not_repeat_failed_bounded_settlement(self):
        marker = self.control.read()
        self.control.revoke()
        engine = SimpleNamespace(
            stop=AsyncMock(side_effect=SafetyError("fixture unresolved settlement")),
            running=True,
            emit_state=lambda: None,
        )
        app = {"restart_control": self.control, "stop_marker": marker, "engine": engine}
        with patch.object(worker_web.diagnostics, "capture"):
            task = asyncio.create_task(worker_web.watch_stop(app))
            try:
                await asyncio.sleep(0.35)
                engine.stop.assert_awaited_once()
                self.assertFalse(engine.running)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_logout_ends_an_existing_stream_without_stopping_worker(self):
        response = await self.client.get("/api/events")
        try:
            async with asyncio.timeout(3):
                self.assertEqual(await response.content.readuntil(b"\n\n"), b"data: before\n\n")
                csrf = (await (await self.client.get("/auth/account")).json())["csrf"]
                logout = await self.client.post(
                    "/auth/logout", json={}, headers={**self.headers, "X-CSRF-Token": csrf}
                )
                self.assertEqual(logout.status, 200)
                self.next_event.set()
                self.assertEqual(await response.read(), b"")
        finally:
            self.next_event.set()
            response.close()
        self.assertEqual(self.stops, 0)
        self.assertEqual(self.received, [])

    async def test_gateway_forwards_an_authorized_action_once(self):
        response = await self.client.post("/api/stop", json={}, headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.received, [("/api/stop", {})])
        self.assertEqual(self.control.read()["generation"], 1)
