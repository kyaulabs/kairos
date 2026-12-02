"""Password and WebAuthn sessions for the public dashboard gateway only."""

import asyncio
import hmac
import os
import secrets
import sqlite3
import time
from collections import deque
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from fido2.server import Fido2Server
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestedCredentialData,
    AuthenticationResponse,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    RegistrationResponse,
)

from kairos.auth_store import Identities

FILES = Path(__file__).parent / "static"
SESSION_TTL = 12 * 3600
CHALLENGE_TTL = 120
SESSIONS_PER_USER = 8
MAX_SESSIONS = 256
LOGIN_BRAND = ("palette.css", "kairos-wordmark-on-light.svg", "kairos-wordmark-on-dark.svg")
PUBLIC = {"login", "login-js", "login-css", "password-login", "login-begin", "key-finish"} | {
    "login-brand-" + Path(name).stem for name in LOGIN_BRAND
}


def field(body, key, limit):
    value = body.get(key)
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise web.HTTPBadRequest(text=f"Invalid {key}")
    return value


async def payload(request):
    try:
        data = await request.json()
    except (ValueError, UnicodeError):
        raise web.HTTPBadRequest(text="Expected a JSON object") from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Expected a JSON object")
    return data


class Login:
    def __init__(self, directory, origin, *, trust_local_proxy=False):
        url = urlsplit(origin)
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or url.scheme == "http"
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ValueError("PUBLIC_ORIGIN must be an exact HTTPS origin (HTTP only on loopback)")
        self.secure = url.scheme == "https"
        self.cookie = "__Host-kairos-session" if self.secure else "kairos-local-session"
        self.flow_cookie = self.cookie + "-flow"
        self.fido = Fido2Server(
            PublicKeyCredentialRpEntity(id=url.hostname, name="KAIROS"),
            verify_origin=lambda actual: actual == origin,
        )
        self.fido.timeout = CHALLENGE_TTL * 1000
        self.store = Identities(directory)
        self.sessions = {}
        self.flows = {}
        self.trust_local_proxy = trust_local_proxy
        self.password_attempts = {}
        self.lookup_attempts = {}
        self.reauth_attempts = {}
        self.public_hashes = set()
        self.reauth_hashes = set()

    def set_cookie(self, response, name, token, ttl):
        response.set_cookie(
            name, token, max_age=ttl, secure=self.secure, httponly=True, samesite="Strict", path="/"
        )

    def session(self, request):
        token = request.cookies.get(self.cookie)
        session = self.sessions.get(token)
        if session and session["until"] > time.monotonic():
            return session
        self.sessions.pop(token, None)
        return None

    def signed_in(self, request, user, key=None):
        now = time.monotonic()
        for token in tuple(self.sessions):
            if self.sessions[token]["until"] <= now:
                del self.sessions[token]
        # A browser explicitly replaces the session whose cookie it presents.
        self.sessions.pop(request.cookies.get(self.cookie), None)
        owned = [t for t, s in self.sessions.items() if s["user"] == user["id"]]
        if len(owned) >= SESSIONS_PER_USER:
            del self.sessions[owned[0]]
        elif len(self.sessions) >= MAX_SESSIONS:
            raise web.HTTPTooManyRequests(text="Session capacity reached; try again later")
        token = secrets.token_urlsafe(32)
        self.sessions[token] = {
            "user": user["id"],
            "name": user["name"],
            "key": key,
            "csrf": secrets.token_urlsafe(32),
            "until": now + SESSION_TTL,
        }
        result = web.json_response({"ok": True})
        self.set_cookie(result, self.cookie, token, SESSION_TTL)
        self.set_cookie(result, self.flow_cookie, "", 0)
        return result

    def client(self, request):
        peer = ip_address(request.remote) if request.remote else None
        forwarded = request.headers.getall("X-Forwarded-For", [])
        # Opt in only when the loopback proxy replaces this header with a single address.
        if self.trust_local_proxy and peer and peer.is_loopback and len(forwarded) == 1:
            try:
                return str(ip_address(forwarded[0]))
            except ValueError:
                pass
        return str(peer)

    @staticmethod
    def rate_limit(buckets, *limits):
        now = time.monotonic()
        for key, attempts in tuple(buckets.items()):
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if not attempts:
                del buckets[key]
        if len(buckets) + sum(key not in buckets for key, _ in limits) > 4096 or any(
            len(buckets.get(key, ())) >= limit for key, limit in limits
        ):
            raise web.HTTPTooManyRequests(text="Too many attempts; try again later")
        for key, _ in limits:
            buckets.setdefault(key, deque()).append(now)

    async def verify_password(self, request, username, password, *, reauth=False):
        if reauth:
            active, key, capacity = self.reauth_hashes, username, 1
            self.rate_limit(self.reauth_attempts, (key, 12))
        else:
            active, key, capacity = self.public_hashes, self.client(request), 2
            self.rate_limit(self.password_attempts, (key, 24), ((key, username), 12))
        # No unbounded waiters, and one public client cannot occupy both public slots.
        if len(active) >= capacity or key in active:
            raise web.HTTPTooManyRequests(text="Password verification busy; try again shortly")
        row = self.store.user(username)
        active.add(key)
        job = asyncio.create_task(asyncio.to_thread(self.store.password_matches, row, password))

        def finished(task):
            active.remove(key)
            if not task.cancelled():
                task.exception()

        job.add_done_callback(finished)
        # A disconnected browser cannot free a slot while scrypt is still running.
        if not await asyncio.shield(job):
            raise web.HTTPUnauthorized(text="Sign-in or password verification failed")
        return row

    async def password(self, request):
        body = await payload(request)
        row = await self.verify_password(
            request, field(body, "username", 64), field(body, "password", 256)
        )
        return self.signed_in(request, row)

    async def logout(self, request):
        self.sessions.pop(request.cookies.get(self.cookie), None)
        result = web.json_response({"ok": True})
        self.set_cookie(result, self.cookie, "", 0)
        return result

    async def account(self, request):
        session = self.session(request)
        keys = [
            {"id": websafe_encode(k["id"]), "name": k["name"]}
            for k in self.store.keys(session["user"])
        ]
        return web.json_response(
            {"username": session["name"], "keys": keys, "csrf": session["csrf"]}
        )

    def challenge(self, request, kind, options, state, *, name=None, user=None):
        self.flows.pop(request.cookies.get(self.flow_cookie), None)
        now = time.monotonic()
        while self.flows and next(iter(self.flows.values()))["until"] <= now:
            del self.flows[next(iter(self.flows))]
        owner = self.client(request) if kind == "login" else self.session(request)["user"]
        pending = [flow for flow in self.flows.values() if flow["kind"] == kind]
        if len(pending) >= 256 or sum(flow["owner"] == owner for flow in pending) >= 8:
            raise web.HTTPTooManyRequests(text="Too many pending security-key requests")
        token = secrets.token_urlsafe(32)
        self.flows[token] = {
            "kind": kind,
            "owner": owner,
            "user": user,
            "state": state,
            "until": now + CHALLENGE_TTL,
            "session": request.cookies.get(self.cookie),
            "name": name,
        }
        result = web.json_response(dict(options))
        self.set_cookie(result, self.flow_cookie, token, CHALLENGE_TTL)
        return result

    def consume(self, request, kind):
        flow = self.flows.pop(request.cookies.get(self.flow_cookie), None)
        if (
            not flow
            or flow["kind"] != kind
            or flow["until"] <= time.monotonic()
            or flow["session"] != request.cookies.get(self.cookie)
        ):
            raise web.HTTPBadRequest(text="Security-key request expired or changed; start again")
        return flow

    async def begin_login(self, request):
        username = field(await payload(request), "username", 64)
        client = self.client(request)
        self.rate_limit(self.lookup_attempts, (client, 30), ((client, username), 12))
        user = self.store.user(username)
        keys = self.store.keys(user["id"]) if user else []
        if not keys:
            # Do not distinguish a missing user from a password-only account.
            self.flows.pop(request.cookies.get(self.flow_cookie), None)
            return web.json_response({"method": "password"})
        options, state = self.fido.authenticate_begin(
            [AttestedCredentialData(k["credential"]) for k in keys], user_verification="required"
        )
        return self.challenge(request, "login", options, state, user=user["id"])

    async def finish_login(self, request):
        body = await payload(request)
        flow = self.consume(request, "login")
        try:
            assertion = AuthenticationResponse.from_dict(body)
            row = self.store.db.execute(
                "SELECT * FROM security_keys WHERE id=? AND user=?",
                (assertion.raw_id, flow["user"]),
            ).fetchone()
            if (
                not row
                or assertion.response.client_data.cross_origin
                or assertion.response.authenticator_data.is_backup_eligible()
                or assertion.response.authenticator_data.is_backed_up()
                or assertion.response.user_handle not in (None, row["user"])
            ):
                raise ValueError
            self.fido.authenticate_complete(
                flow["state"], [AttestedCredentialData(row["credential"])], assertion
            )
            counter = assertion.response.authenticator_data.counter
            if (row["counter"] or counter) and counter <= row["counter"]:
                raise ValueError
        except Exception:
            # Native parsing and crypto errors contain untrusted client input.
            raise web.HTTPUnauthorized(text="Security-key sign-in failed") from None
        with self.store.db:
            self.store.db.execute(
                "UPDATE security_keys SET counter=? WHERE id=?", (counter, row["id"])
            )
        user = self.store.db.execute(
            "SELECT id,name FROM users WHERE id=?", (row["user"],)
        ).fetchone()
        return self.signed_in(request, user, row["id"])

    async def reauthenticate(self, request, body):
        session = self.session(request)
        if not session:
            raise web.HTTPUnauthorized(text="Session ended")
        await self.verify_password(
            request, session["name"], field(body, "password", 256), reauth=True
        )
        if self.session(request) is not session:
            raise web.HTTPUnauthorized(text="Session ended")
        return session

    @staticmethod
    def key_name(body):
        name = field(body, "name", 64).strip()
        if not name or not name.isprintable():
            raise web.HTTPBadRequest(text="Choose a printable key name")
        return name

    async def enroll(self, request):
        body = await payload(request)
        name = self.key_name(body)
        session = await self.reauthenticate(request, body)
        keys = self.store.keys(session["user"])
        if len(keys) >= 5:
            raise web.HTTPConflict(text="Five security keys already registered")
        options, state = self.fido.register_begin(
            PublicKeyCredentialUserEntity(
                id=session["user"], name=session["name"], display_name=session["name"]
            ),
            [AttestedCredentialData(k["credential"]) for k in keys],
            resident_key_requirement="required",
            user_verification="required",
            authenticator_attachment="cross-platform",
        )
        return self.challenge(request, "enroll", options, state, name=name)

    async def finish_enroll(self, request):
        body = await payload(request)
        flow = self.consume(request, "enroll")
        session = self.session(request)
        if not session:
            raise web.HTTPUnauthorized(text="Session ended")
        try:
            registration = RegistrationResponse.from_dict(body)
            auth = self.fido.register_complete(flow["state"], registration)
            cred = auth.credential_data
            if (
                registration.response.client_data.cross_origin
                or auth.is_backup_eligible()
                or auth.is_backed_up()
                or cred is None
                or cred.credential_id != registration.raw_id
                or cred.public_key[3] not in {p.alg for p in self.fido.allowed_algorithms}
            ):
                raise ValueError
        except Exception:
            raise web.HTTPBadRequest(
                text="Could not verify a device-bound security key with user verification"
            ) from None
        try:
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO security_keys VALUES (?,?,?,?,?)",
                    (cred.credential_id, session["user"], flow["name"], bytes(cred), auth.counter),
                )
        except sqlite3.IntegrityError:
            raise web.HTTPConflict(
                text="Key already registered or five-key limit reached"
            ) from None
        return web.json_response({"ok": True})

    async def change_key(self, request):
        body = await payload(request)
        session = await self.reauthenticate(request, body)
        try:
            key = websafe_decode(field(body, "id", 2048))
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid key ID") from None
        remove = request.match_info.route.name == "remove-key"
        with self.store.db:
            args = (key, session["user"])
            change = (
                self.store.db.execute("DELETE FROM security_keys WHERE id=? AND user=?", args)
                if remove
                else self.store.db.execute(
                    "UPDATE security_keys SET name=? WHERE id=? AND user=?",
                    (self.key_name(body), *args),
                )
            )
            if not change.rowcount:
                raise web.HTTPNotFound(text="Key not found")
        if remove:
            self.sessions = {t: s for t, s in self.sessions.items() if s["key"] != key}
        return web.json_response({"ok": True})


@web.middleware
async def require_session(request, handler):
    login = request.app["login"]
    route = request.match_info.route.name
    session = login.session(request)
    if route not in PUBLIC and not session:
        if request.path in {"/", "/account"} and request.method == "GET":
            raise web.HTTPFound("/login")
        return web.json_response({"error": "Sign in required"}, status=401)
    if request.path.startswith("/auth/") and request.method not in {"GET", "HEAD"}:
        if (
            request.headers.get("Origin") != request.app["origin"]
            or request.content_type != "application/json"
        ):
            raise web.HTTPForbidden(text="Same-origin JSON required")
        if route not in PUBLIC and not hmac.compare_digest(
            request.headers.get("X-CSRF-Token", "").encode(), session["csrf"].encode()
        ):
            raise web.HTTPForbidden(text="Invalid session token")
    return await handler(request)


def install(app, directory):
    login = app["login"] = Login(
        directory,
        app["origin"],
        trust_local_proxy=os.environ.get("TRUST_LOCAL_PROXY", "false").lower() == "true",
    )

    async def close(_):
        login.store.close()

    app.on_cleanup.append(close)

    def file(name):
        async def serve(request):
            return web.FileResponse(FILES / name)

        return serve

    for path, name, route in (
        ("/login", "login.html", "login"),
        ("/auth.js", "auth.js", "login-js"),
        ("/auth.css", "auth.css", "login-css"),
        ("/account", "security.html", "security"),
    ):
        app.router.add_get(path, file(name), name=route)
    for name in LOGIN_BRAND:
        app.router.add_get(
            "/static/brand/" + name, file("brand/" + name), name="login-brand-" + Path(name).stem
        )
    app.router.add_get("/auth/account", login.account)
    for route, path, handler in (
        ("password-login", "password", login.password),
        ("login-begin", "login/begin", login.begin_login),
        ("key-finish", "key/finish", login.finish_login),
        ("logout", "logout", login.logout),
        ("enroll", "enroll/begin", login.enroll),
        ("finish-enroll", "enroll/finish", login.finish_enroll),
        ("remove-key", "keys/remove", login.change_key),
        ("rename-key", "keys/rename", login.change_key),
    ):
        app.router.add_post("/auth/" + path, handler, name=route)
