"""HTTP side of the bridge.

- Public app (127.0.0.1, the only port to expose through a tunnel): the call page and the call WebSocket.
  Every request needs the shared secret (cookie, or ?k= once).
- Private app (127.0.0.1, never exposed): the API Lumi uses to take requests and post spoken results.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import mimetypes
import re
from datetime import datetime

import aiohttp
from aiohttp import web

from . import config
from .call import CallSession
from .tasks import TaskStore
from .voice import TokenProvider

log = logging.getLogger("jarvis.web")
COOKIE = "jarvis_k"
MAX_SPOKEN_WORDS = 45
URL = re.compile(r"https?://|www\.", re.I)
MARKDOWN = re.compile(r"[*_#`>|]")
mimetypes.add_type("text/javascript", ".js")  # the Windows registry may map .js to text/plain


class Hub:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.store = TaskStore()
        self.tokens = TokenProvider(cfg["tenant_id"])
        self.http: aiohttp.ClientSession | None = None
        self.calls: set[CallSession] = set()
        self.secret = config.shared_secret(cfg["data"])


class BrowserLink:
    """The phone, seen by the call: PCM frames out, JSON events out."""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self._lock = asyncio.Lock()

    async def _send(self, data: bytes | str) -> None:
        if self.ws.closed:
            return
        try:
            async with self._lock:
                if isinstance(data, bytes):
                    await self.ws.send_bytes(data)
                else:
                    await self.ws.send_str(data)
        except (ConnectionError, RuntimeError):
            pass  # caller vanished; the receive loop notices the closed socket

    async def send_audio(self, pcm: bytes) -> None:
        await self._send(pcm)

    async def send_event(self, ev: dict) -> None:
        await self._send(json.dumps(ev, ensure_ascii=False))

    async def close(self) -> None:
        if not self.ws.closed:
            await self.ws.close()


def _json(data: dict, status: int = 200) -> web.Response:
    return web.Response(status=status, text=json.dumps(data, ensure_ascii=False),
                        content_type="application/json", charset="utf-8")


# ---------------------------------------------------------------------- public app (phone)
@web.middleware
async def guard(request: web.Request, handler):
    secret = request.app["hub"].secret.encode()
    given = (request.cookies.get(COOKIE) or request.query.get("k") or "").encode()
    if not hmac.compare_digest(given, secret):
        return web.Response(status=403, text="Invalid or expired link.")
    resp = await handler(request)
    if not resp.prepared:
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self' wss: ws:; "
            "frame-ancestors 'none'")
    return resp


async def root(request: web.Request) -> web.Response:
    return web.Response(status=302, headers={"Location": "/call"})


async def call_page(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(config.WEB / "call.html")
    if request.query.get("k"):
        resp.set_cookie(COOKIE, request.app["hub"].secret, max_age=365 * 24 * 3600, httponly=True,
                        secure=request.secure or request.headers.get("X-Forwarded-Proto") == "https",
                        samesite="Lax", path="/")
    return resp


async def call_ws(request: web.Request) -> web.StreamResponse:
    hub: Hub = request.app["hub"]
    ws = web.WebSocketResponse(heartbeat=15, max_msg_size=0)
    await ws.prepare(request)
    for old in list(hub.calls):  # one line only: a new connection replaces the previous one
        await old.close("replaced by a new connection")
    try:
        rate = int(request.query.get("rate", 16000))
    except ValueError:
        rate = 16000
    link = BrowserLink(ws)
    call = CallSession(hub.cfg, hub.store, hub.tokens, hub.http, link, input_rate=rate)
    hub.calls.add(call)
    try:
        await call.start()
    except Exception as e:
        log.exception("call start failed")
        await link.send_event({"type": "error", "message": f"Could not reach the voice service ({type(e).__name__})"})
        await call.close("start failed")
        hub.calls.discard(call)
        return ws
    log.info("call started")
    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                await call.feed_audio(msg.data)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    await call.client_command(json.loads(msg.data))
                except json.JSONDecodeError:
                    pass
            elif msg.type == aiohttp.WSMsgType.ERROR:
                break
    finally:
        await call.close("caller disconnected")
        hub.calls.discard(call)
    return ws


def public_app(hub: Hub) -> web.Application:
    app = web.Application(middlewares=[guard])
    app["hub"] = hub
    app.router.add_get("/", root)
    app.router.add_get("/call", call_page)
    app.router.add_get("/ws", call_ws)
    app.router.add_static("/static", config.WEB)
    return app


# ---------------------------------------------------------------------- private app (Lumi)
async def _task_from(request: web.Request) -> tuple[Hub, dict, int]:
    hub: Hub = request.app["hub"]
    try:
        body = await request.json()
        task_id = int(body["task"])
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="JSON body with a numeric 'task' expected")
    if task_id not in hub.store.tasks:
        raise web.HTTPNotFound(text=f"unknown task {task_id}")
    return hub, body, task_id


async def lumi_wait(request: web.Request) -> web.Response:
    """Long-poll used by Lumi's wake script: returns as soon as the driver asks for something."""
    hub: Hub = request.app["hub"]
    try:
        timeout = min(max(float(request.query.get("timeout", 300)), 0), 900)
    except ValueError:
        raise web.HTTPBadRequest(text="timeout in seconds expected")
    tasks = await hub.store.wait_for_requests(timeout)
    return _json({"requests": [{
        "task": t.id, "topic": t.topic, "request": t.request,
        "received_at": datetime.fromtimestamp(t.created).strftime("%H:%M:%S"),
        "call_context": t.context} for t in tasks]})


async def lumi_result(request: web.Request) -> web.Response:
    """The spoken contract is enforced here, not only in the prompt: short, and nothing unreadable aloud."""
    hub, body, task_id = await _task_from(request)
    speech = " ".join(MARKDOWN.sub(" ", str(body.get("speech") or "")).split())
    if not speech:
        raise web.HTTPBadRequest(text="'speech' (the sentence read to the driver) is required")
    if URL.search(speech) or len(speech.split()) > MAX_SPOKEN_WORDS:
        raise web.HTTPBadRequest(text=f"'speech' must be at most {MAX_SPOKEN_WORDS} words, without links; "
                                      "put everything else in 'details'")
    task = hub.store.result(task_id, speech, body.get("details"), failed=body.get("status") == "failed")
    log.info("result for task %s (%s)", task_id, task.status)
    return _json({"ok": True, "task": task_id, "status": task.status, "call_in_progress": bool(hub.calls)})


async def lumi_progress(request: web.Request) -> web.Response:
    hub, body, task_id = await _task_from(request)
    eta = body.get("eta_s")
    task = hub.store.progress(task_id, body.get("note"), int(eta) if eta not in (None, "") else None)
    return _json({"ok": True, "task": task_id, "status": task.status})


def private_app(hub: Hub) -> web.Application:
    app = web.Application()
    app["hub"] = hub
    app.router.add_get("/lumi/wait", lumi_wait)
    app.router.add_post("/lumi/result", lumi_result)
    app.router.add_post("/lumi/progress", lumi_progress)
    return app


# ---------------------------------------------------------------------- entry point
async def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    cfg = config.load()
    hub = Hub(cfg)
    hub.http = aiohttp.ClientSession()
    refresher = asyncio.create_task(hub.tokens.keep_fresh())
    runners = []
    for app, port in ((public_app(hub), cfg["public_port"]), (private_app(hub), cfg["private_port"])):
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        runners.append(runner)
    log.info("Lumi API (loopback only): http://127.0.0.1:%s/lumi", cfg["private_port"])
    log.info("Phone link (expose port %s through a tunnel, then open this path on its URL): /call?k=%s",
             cfg["public_port"], hub.secret)
    try:
        await asyncio.Event().wait()
    finally:
        refresher.cancel()
        for call in list(hub.calls):
            await call.close("bridge stopping")
        for runner in runners:
            await runner.cleanup()
        await hub.http.close()


def run() -> None:
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
