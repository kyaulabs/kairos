"""Password and WebAuthn sessions for the public dashboard gateway only."""

import asyncio
import hmac
import secrets
import sqlite3
import time
from collections import deque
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
    def __init__(self, directory, origin):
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
        self.password_attempts = deque()
        self.lookup_attempts = deque()
        self.hashing = asyncio.Lock()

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
        self.sessions.pop(request.cookies.get(self.cookie), None)
        # Cap abandoned sessions and keep no reusable cookie in a database or log.
        if len(self.sessions) >= 256:
            del self.sessions[next(iter(self.sessions))]
        token = secrets.token_urlsafe(32)
        self.sessions[token] = {
            "user": user["id"],
            "name": user["name"],
            "key": key,
            "csrf": secrets.token_urlsafe(32),
            "until": time.monotonic() + SESSION_TTL,
        }
        result = web.json_response({"ok": True})
        self.set_cookie(result, self.cookie, token, SESSION_TTL)
        self.set_cookie(result, self.flow_cookie, "", 0)
        return result

    @staticmethod
    def rate_limit(attempts, limit):
        # The proxy is typically the only peer. Don't trust client-supplied IP headers.
        now = time.monotonic()
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= limit:
            raise web.HTTPTooManyRequests(text="Too many attempts; try again later")
        attempts.append(now)

    async def verify_password(self, username, password):
        if self.hashing.locked():
            raise web.HTTPTooManyRequests(text="Too many password attempts; try again later")
        self.rate_limit(self.password_attempts, 12)
        row = self.store.user(username)
        async with self.hashing:
            if not await asyncio.to_thread(self.store.password_matches, row, password):
                raise web.HTTPUnauthorized(text="Sign-in or password verification failed")
        return row

    async def password(self, request):
        body = await payload(request)
        row = await self.verify_password(field(body, "username", 64), field(body, "password", 256))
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
        if len(self.flows) >= 256:
            raise web.HTTPTooManyRequests(text="Too many pending security-key requests")
        token = secrets.token_urlsafe(32)
        self.flows[token] = {
            "kind": kind,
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
        self.rate_limit(self.lookup_attempts, 30)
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
        await self.verify_password(session["name"], field(body, "password", 256))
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
    login = app["login"] = Login(directory, app["origin"])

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
