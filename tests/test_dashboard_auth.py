"""Gateway authentication using isolated stores and a synthetic FIDO2 credential."""

import asyncio
import hashlib
import secrets
import sqlite3
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2.cose import ES256
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)

from kairos import frontend

ORIGIN = "http://localhost:8000"
RP_HASH = hashlib.sha256(b"localhost").digest()
PASSWORD = "synthetic fixture password"


class Credential:
    def __init__(self):
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.id = secrets.token_bytes(24)
        self.handle = None

    def registration(self, options):
        self.handle = options["user"]["id"]
        client = CollectedClientData.create("webauthn.create", options["challenge"], ORIGIN)
        cred = AttestedCredentialData.create(
            bytes(16), self.id, ES256.from_cryptography_key(self.private.public_key())
        )
        flags = AuthenticatorData.FLAG
        data = AuthenticatorData.create(RP_HASH, flags.AT | flags.UP | flags.UV, 0, cred)
        return self.response(
            client,
            {"attestationObject": websafe_encode(AttestationObject.create("none", data, {}))},
        )

    def assertion(self, options, *, count=1, origin=ORIGIN, uv=True):
        client = CollectedClientData.create("webauthn.get", options["challenge"], origin)
        flags = AuthenticatorData.FLAG
        data = AuthenticatorData.create(RP_HASH, flags.UP | (flags.UV if uv else 0), count)
        return self.response(
            client,
            {
                "authenticatorData": websafe_encode(data),
                "userHandle": self.handle,
                "signature": websafe_encode(
                    self.private.sign(data + client.hash, ec.ECDSA(hashes.SHA256()))
                ),
            },
        )

    def response(self, client, data):
        return {
            "type": "public-key",
            "id": websafe_encode(self.id),
            "rawId": websafe_encode(self.id),
            "response": {"clientDataJSON": websafe_encode(client), **data},
        }


class DashboardAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        app = frontend.create_app(self.dir.name, ORIGIN)
        self.auth = app["login"]
        self.desk = TestClient(TestServer(app))
        await self.desk.start_server()
        self.addAsyncCleanup(self.desk.close)
        self.csrf = ""
        self.cred = Credential()

    async def post(self, path, body):
        return await self.desk.post(
            "/auth/" + path, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": self.csrf}
        )

    async def password_login(self, name="alice"):
        if not self.auth.store.user(name):
            self.auth.store.create(name, PASSWORD)
        response = await self.post("password", {"username": name, "password": PASSWORD})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.cookies[self.auth.cookie]["httponly"])
        self.csrf = (await (await self.desk.get("/auth/account")).json())["csrf"]

    async def register(self, cred, name):
        start = await self.post("enroll/begin", {"password": PASSWORD, "name": name})
        options = (await start.json())["publicKey"]
        result = await self.post("enroll/finish", cred.registration(options))
        self.assertEqual(result.status, 200, await result.text())

    async def sign_with_key(self, **kwargs):
        options = (await (await self.post("login/begin", {"username": "alice"})).json())[
            "publicKey"
        ]
        return await self.post("key/finish", self.cred.assertion(options, **kwargs))

    async def test_no_web_bootstrap_or_implicit_loopback_or_proxy_login(self):
        self.assertEqual(
            (await self.desk.get("/", allow_redirects=False)).headers["Location"], "/login"
        )
        for path in (
            "/api/control",
            "/api/state",
            "/api/events",
            "/api/asset-names",
            "/api/preferences",
            "/static/index.html",
            "/static/brand/kai-icon-on-dark.svg",
            "/auth/account",
        ):
            self.assertEqual((await self.desk.get(path)).status, 401, path)
        for asset in ("palette.css", "kairos-wordmark-on-dark.svg", "kairos-wordmark-on-light.svg"):
            self.assertEqual((await self.desk.get("/static/brand/" + asset)).status, 200, asset)
        control = self.desk.server.app["control"]
        marker = control.read()
        result = await self.desk.post(
            "/api/stop",
            json={},
            headers={"Origin": ORIGIN, "X-CSRF-Token": marker["csrf"], "Remote-User": "alice"},
        )
        self.assertEqual(result.status, 401)
        self.assertEqual(control.read(), marker)
        self.assertEqual(
            (await self.post("password", {"username": "alice", "password": PASSWORD})).status, 401
        )
        self.assertEqual((await self.post("create-user", {})).status, 401)
        self.assertEqual((Path(self.dir.name) / "auth.sqlite3").stat().st_mode & 0o777, 0o600)

    async def test_password_session_logout_expiry_and_origin_csrf(self):
        await self.password_login()
        self.assertEqual((await self.desk.get("/api/control")).status, 200)
        self.assertEqual(
            (await self.desk.post("/auth/logout", json={}, headers={"Origin": ORIGIN})).status, 403
        )
        self.assertEqual(
            (
                await self.desk.post(
                    "/auth/login/begin",
                    json={"username": "alice"},
                    headers={"Origin": "https://other.test"},
                )
            ).status,
            403,
        )
        self.assertEqual(
            (await self.post("enroll/begin", {"password": "wrong", "name": "Desk key"})).status, 401
        )
        self.assertEqual((await self.post("logout", {})).status, 200)
        self.assertEqual((await self.desk.get("/api/control")).status, 401)
        await self.password_login()
        next(iter(self.auth.sessions.values()))["until"] = time.monotonic() - 1
        self.assertEqual((await self.desk.get("/api/control")).status, 401)

    async def test_named_key_verified_login_rename_remove_and_password_fallback(self):
        await self.password_login()
        await self.register(self.cred, "Office key")
        await self.post("logout", {})
        for invalid in ({"origin": "https://elsewhere.test"}, {"uv": False}):
            self.assertEqual((await self.sign_with_key(**invalid)).status, 401)
        self.assertEqual((await self.sign_with_key()).status, 200)
        self.assertEqual((await self.sign_with_key(count=1)).status, 401)  # stale counter
        account = await (await self.desk.get("/auth/account")).json()
        self.csrf = account["csrf"]
        self.assertEqual(account["username"], "alice")
        (key,) = account["keys"]
        self.assertEqual(key["name"], "Office key")
        self.assertEqual(websafe_decode(key["id"]), self.cred.id)
        args = {"id": key["id"], "name": "Spare", "password": PASSWORD}
        self.assertEqual((await self.post("keys/rename", args)).status, 200)
        self.assertEqual(
            (await (await self.desk.get("/auth/account")).json())["keys"][0]["name"], "Spare"
        )
        self.assertEqual((await self.post("keys/remove", args)).status, 200)
        self.assertEqual((await self.desk.get("/api/control")).status, 401)
        self.assertEqual(
            await (await self.post("login/begin", {"username": "alice"})).json(),
            {"method": "password"},
        )
        await self.password_login()
        self.assertEqual((await (await self.desk.get("/auth/account")).json())["keys"], [])

    async def test_five_key_limit_even_for_outstanding_registrations_and_other_users(self):
        await self.password_login()
        for i in range(4):
            await self.register(Credential(), f"Key {i}")
        # Independent registrations can both start before the fifth slot is filled.
        a = await self.post("enroll/begin", {"password": PASSWORD, "name": "Racing key"})
        pending = self.cred.registration((await a.json())["publicKey"])
        flow = a.cookies[self.auth.flow_cookie].value
        self.desk.session.cookie_jar.clear(lambda c: c.key == self.auth.flow_cookie)
        await self.register(Credential(), "Fifth")
        self.desk.session.cookie_jar.update_cookies(
            {self.auth.flow_cookie: flow}, response_url=a.url
        )
        self.assertEqual((await self.post("enroll/finish", pending)).status, 409)
        self.assertEqual((await self.post("enroll/finish", pending)).status, 400)
        self.assertEqual(
            (await self.post("enroll/begin", {"password": PASSWORD, "name": "Sixth"})).status, 409
        )
        owned = (await (await self.desk.get("/auth/account")).json())["keys"]
        self.assertEqual(len(owned), 5)
        await self.password_login("bob")
        for action in ("rename", "remove"):
            self.assertEqual(
                (
                    await self.post(
                        "keys/" + action,
                        {"password": PASSWORD, "id": owned[0]["id"], "name": "foreign"},
                    )
                ).status,
                404,
            )

    async def test_username_first_routes_and_binds_the_challenge_to_the_selected_account(self):
        await self.password_login()
        await self.post("logout", {})
        for name in ("alice", "unknown"):
            result = await self.post("login/begin", {"username": name})
            self.assertEqual(result.status, 200)
            self.assertEqual(await result.json(), {"method": "password"})
            self.assertFalse(result.cookies)
        await self.password_login()
        await self.register(self.cred, "Alice key")
        spare = Credential()
        await self.register(spare, "Spare")
        await self.password_login("bob")
        bob = Credential()
        await self.register(bob, "Bob key")
        await self.post("logout", {})

        async def options():
            result = await self.post("login/begin", {"username": "alice"})
            return (await result.json())["publicKey"]

        prompt = await options()
        self.assertEqual(
            {k["id"] for k in prompt["allowCredentials"]},
            {websafe_encode(self.cred.id), websafe_encode(spare.id)},
        )
        self.assertEqual(prompt["userVerification"], "required")
        self.assertEqual((await self.post("key/finish", bob.assertion(prompt))).status, 401)
        self.assertFalse(self.auth.sessions)
        assertion = spare.assertion(await options())
        # A username-scoped assertion may omit userHandle (the credential still has an owner).
        assertion["response"].pop("userHandle")
        self.assertEqual((await self.post("key/finish", assertion)).status, 200)
        self.assertEqual((await (await self.desk.get("/auth/account")).json())["username"], "alice")

    async def test_key_challenge_expires_and_password_login_is_rate_limited(self):
        await self.password_login()
        await self.register(self.cred, "Office key")
        await self.post("logout", {})
        begin = await self.post("login/begin", {"username": "alice"})
        self.auth.flows[begin.cookies[self.auth.flow_cookie].value]["until"] = time.monotonic() - 1
        self.assertEqual((await self.post("key/finish", {})).status, 400)
        peer = "127.0.0.1"
        now = time.monotonic()
        self.auth.lookup_attempts[peer] = deque([now] * 30)
        self.auth.password_attempts[(peer, "alice")] = deque([now] * 12)
        headers = {"Origin": ORIGIN, "X-Forwarded-For": "192.0.2.20"}
        lookup = await self.desk.post(
            "/auth/login/begin", json={"username": "alice"}, headers=headers
        )
        self.assertEqual(lookup.status, 429)  # Untrusted forwarding cannot change client identity.
        credentials = {"username": "alice", "password": PASSWORD}
        response = await self.desk.post("/auth/password", json=credentials, headers=headers)
        self.assertEqual(response.status, 429)
        self.assertFalse(self.auth.sessions)

        self.auth.trust_local_proxy = True
        lookup = await self.desk.post(
            "/auth/login/begin", json={"username": "alice"}, headers=headers
        )
        self.assertEqual(lookup.status, 200)
        response = await self.desk.post("/auth/password", json=credentials, headers=headers)
        self.assertEqual(response.status, 200)
        csrf = (await (await self.desk.get("/auth/account")).json())["csrf"]
        self.auth.public_hashes.update({peer, "192.0.2.20"})
        self.assertEqual(
            (
                await self.desk.post(
                    "/auth/enroll/begin",
                    json={"password": PASSWORD, "name": "Spare"},
                    headers={**headers, "X-CSRF-Token": csrf},
                )
            ).status,
            200,
        )  # Public hash capacity is not borrowed from signed-in reauthentication.

    async def test_replacement_prunes_expired_sessions_without_evicting_other_accounts(self):
        self.auth.store.create("alice", PASSWORD)
        self.auth.store.create("bob", PASSWORD)
        no_cookie = SimpleNamespace(cookies={})

        def sign_in(name):
            return (
                self.auth.signed_in(no_cookie, self.auth.store.user(name))
                .cookies[self.auth.cookie]
                .value
            )

        bob = sign_in("bob")
        expired = sign_in("bob")
        self.auth.sessions[expired]["until"] = time.monotonic() - 1
        with patch("kairos.auth.SESSIONS_PER_USER", 2), patch("kairos.auth.MAX_SESSIONS", 3):
            old_alice, more_alice = sign_in("alice"), sign_in("alice")
            new_alice = sign_in("alice")
        self.assertEqual(set(self.auth.sessions), {bob, more_alice, new_alice})
        self.assertNotIn(old_alice, self.auth.sessions)

    async def test_event_stream_slots_follow_account_and_release_on_disconnect(self):
        self.auth.store.create("alice", PASSWORD)
        self.auth.store.create("bob", PASSWORD)
        app = self.desk.server.app
        no_cookie = SimpleNamespace(cookies={})
        sessions = {}
        for name in ("alice", "alice", "bob"):
            token = (
                self.auth.signed_in(no_cookie, self.auth.store.user(name))
                .cookies[self.auth.cookie]
                .value
            )
            sessions.setdefault(name, []).append(token)

        def request(token):
            mock = make_mocked_request(
                "GET", "/api/events", {"Cookie": f"{self.auth.cookie}={token}"}, app=app
            )
            mock._read_bytes = b""
            return mock

        admitted = asyncio.Queue()

        async def worker(req, *_):
            admitted.put_nowait(req)
            await asyncio.Future()  # Simulate an open, cancellable worker stream.

        tasks = []
        with patch.object(frontend, "proxy_worker", worker):

            async def connect(token):
                req = request(token)
                tasks.append(asyncio.create_task(frontend.proxy(req)))
                self.assertIs(await asyncio.wait_for(admitted.get(), 2), req)

            try:
                await connect(sessions["alice"][0])
                await connect(sessions["alice"][1])
                with self.assertRaises(web.HTTPTooManyRequests):
                    await frontend.proxy(request(sessions["alice"][0]))
                await connect(sessions["bob"][0])
                tasks[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await tasks[0]
                await connect(sessions["alice"][0])
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_identity_creation_never_overwrites_password_or_registers_keys(self):
        self.auth.store.create("alice", PASSWORD)
        with self.assertRaises(sqlite3.IntegrityError):
            self.auth.store.create("alice", "different fixture password")
        await self.password_login()
        self.assertEqual(self.auth.store.keys(self.auth.store.user("alice")["id"]), [])
