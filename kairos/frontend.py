"""Restartable dashboard gateway. Trading and financial stores belong to the worker."""

import asyncio
import hmac
import json
import os
import sqlite3
from importlib.metadata import version
from pathlib import Path

import aiohttp
from aiohttp import web
from dotenv import load_dotenv
from yarl import URL

from kairos import auth, diagnostics
from kairos.asset_names import AssetNames
from kairos.preferences import Conflict, Preferences
from kairos.restart import Control

STATIC = Path(__file__).parent / "static"
STREAMS_PER_USER = 2  # Keep capacity below the worker's shared listener ceiling.


async def headers(request, response):
    # Keep the same authenticated-dashboard browser restrictions as the worker.
    from kairos.web import response_headers

    await response_headers(request, response)


async def control_state(request):
    return web.json_response(
        {
            "csrf": request.app["control"].read()["csrf"],
            "version": request.app["version"],
            "separate_worker": True,
            "stop_available": True,
        }
    )


def authorize_write(request):
    if (
        request.headers.get("Origin") != request.app["origin"]
        or request.content_type != "application/json"
        or not hmac.compare_digest(
            request.headers.get("X-CSRF-Token", ""), request.app["control"].read()["csrf"]
        )
    ):
        raise web.HTTPForbidden(text="Origin, content type, or CSRF token rejected")


async def preferences(request):
    if request.method not in {"GET", "HEAD"}:
        authorize_write(request)
    store = request.app["preferences"]
    unavailable = {"error": "Server preference storage unavailable; no dashboard changes saved."}
    if store is None:
        return web.json_response(unavailable, status=503)
    if request.method in {"GET", "HEAD"}:
        try:
            result = store.read()
        except (sqlite3.Error, OSError, ValueError):
            return web.json_response(unavailable, status=503)
    else:
        try:
            data = await request.json()
            if not isinstance(data, dict) or set(data) != {"key", "value", "revision"}:
                raise ValueError
            result = store.save(data["key"], data["value"], data["revision"])
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"error": "Invalid dashboard preference"}, status=400)
        except (sqlite3.Error, OSError):
            return web.json_response(unavailable, status=503)
        except Conflict:
            return web.json_response(
                {
                    "error": "This preference changed on another page. Latest server settings loaded; review and try again."
                },
                status=409,
            )
    return web.json_response({**result, "csrf": request.app["control"].read()["csrf"]})


async def asset_names(request):
    catalog = request.app["asset_names"]
    return web.json_response(await catalog.snapshot() if catalog else {"names": {}})


async def proxy(request):
    app = request.app
    stopping = request.method == "POST" and request.path == "/api/stop"
    body = await request.read()
    session = app["login"].session(request)
    if not session:
        return web.json_response({"error": "Sign in required"}, status=401)
    if request.method not in {"GET", "HEAD"}:
        authorize_write(request)
        if stopping:
            try:
                if not isinstance(json.loads(body), dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError):
                raise web.HTTPBadRequest(text="Stop requires a JSON object") from None
            # Stop is durable even when the worker is absent or still reconciling.
            app["control"].revoke()
    if request.path != "/api/events":
        return await proxy_worker(request, body, stopping)
    user = session["user"]
    counts = app["stream_counts"]
    if counts.get(user, 0) >= STREAMS_PER_USER:
        raise web.HTTPTooManyRequests(text="Too many event streams for this account")
    counts[user] = counts.get(user, 0) + 1
    try:
        return await proxy_worker(request, body, stopping)
    finally:
        counts[user] -= 1
        if not counts[user]:
            del counts[user]


async def proxy_worker(request, body, stopping):
    app = request.app
    forwarded = {
        key: request.headers[key]
        for key in ("Origin", "X-CSRF-Token", "Content-Type", "Accept", "Last-Event-ID")
        if key in request.headers
    }
    try:
        async with app["session"].request(
            request.method,
            # Send the same path we authorized; do not normalize it into another route.
            URL("http://worker" + request.raw_path, encoded=True),
            data=body or None,
            headers=forwarded,
            allow_redirects=False,
        ) as upstream:
            response_headers = {
                key: value
                for key, value in upstream.headers.items()
                if key.lower() in {"content-type", "cache-control", "x-accel-buffering"}
            }
            if request.path == "/api/state" and upstream.status == 200:
                data = await upstream.json()
                data.update(
                    worker_version=data["version"], version=app["version"], separate_worker=True
                )
                return web.json_response(data)
            if stopping and upstream.status >= 400:
                return web.json_response(
                    {
                        "stop_recorded": True,
                        "message": "Stop recorded durably; worker reconciliation is pending.",
                    },
                    status=202,
                )
            if request.path != "/api/events" or upstream.status != 200:
                return web.Response(
                    body=await upstream.read(), status=upstream.status, headers=response_headers
                )
            response = web.StreamResponse(status=upstream.status, headers=response_headers)
            await response.prepare(request)
            app["streams"].add(upstream)
            try:
                async for chunk in upstream.content.iter_any():
                    if not app["login"].session(request):
                        break  # Logout, expiry or key removal also cuts off an open event stream.
                    async with asyncio.timeout(15):
                        await response.write(chunk)
            except (ConnectionResetError, aiohttp.ClientError, TimeoutError):
                pass
            finally:
                app["streams"].discard(upstream)
            return response
    except (aiohttp.ClientError, TimeoutError):
        if stopping:
            return web.json_response(
                {
                    "stop_recorded": True,
                    "message": "Stop recorded durably; worker reconciliation is pending.",
                },
                status=202,
            )
        return web.json_response(
            {
                "error": "Trading worker unavailable or reconciling; no request is replayed. Stop remains available."
            },
            status=503,
        )


async def lifecycle(app):
    connector = aiohttp.UnixConnector(path=str(app["socket"]))
    async with aiohttp.ClientSession(
        connector=connector, timeout=aiohttp.ClientTimeout(total=None, sock_connect=3, sock_read=90)
    ) as session:
        app["session"] = session
        yield


async def shutdown(app):
    # Disconnect SSE promptly. Never signal, stop or revoke the independent worker.
    for stream in tuple(app["streams"]):
        stream.close()


async def index(request):
    return web.FileResponse(STATIC / "index.html")


def create_app(directory=None, origin=None):
    directory = Path(directory or os.environ.get("DATA_DIR", "data"))
    app = web.Application(client_max_size=16 * 1024, middlewares=[auth.require_session])
    app["control"] = Control(directory)
    diagnostics.register_secrets(app["control"].read()["csrf"])
    app["version"] = version("kairos-trader")
    app["origin"] = (origin or os.environ.get("PUBLIC_ORIGIN", "http://127.0.0.1:8000")).rstrip("/")
    try:
        app["preferences"] = Preferences(directory)
        app["asset_names"] = AssetNames(app["preferences"])
    except (sqlite3.Error, OSError):
        # Optional presentation storage must never take away the independent Stop path.
        app["preferences"] = None
        app["asset_names"] = None
    app["socket"] = directory / "engine.sock"
    app["streams"] = set()
    app["stream_counts"] = {}
    app.cleanup_ctx.append(lifecycle)
    app.on_shutdown.append(shutdown)
    app.on_response_prepare.append(headers)
    auth.install(app, directory)
    app.router.add_get("/api/control", control_state)
    app.router.add_get("/api/preferences", preferences)
    app.router.add_post("/api/preferences", preferences)
    app.router.add_get("/api/asset-names", asset_names)
    app.router.add_route("*", "/api/{path:.*}", proxy)
    app.router.add_get("/", index)
    app.router.add_static("/static/", STATIC, show_index=False)
    return app


def main():
    load_dotenv(override=False)
    os.umask(0o077)
    web.run_app(
        create_app(),
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "8000")),
        access_log=None,
        handler_cancellation=True,
        print=lambda _: print(
            "Kairos dashboard gateway on loopback; trading worker is independent"
        ),
    )
