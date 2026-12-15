"""The two ways in (plan 4.1 and 4.2).

- Phones: HTTPS on port 8790, on every network address, but only from this PC, home networks and Tailscale. Each request
  but /hello carries the device's own pairing code.
- Programs on this PC: plain HTTP on 127.0.0.1:8791, with the token from local.json.
- Apps with a ClaudeIn API key (phase 10a): the same 127.0.0.1:8791, on the /v1/ addresses only, speaking the
  Anthropic and OpenAI API (apikeys.py). Keys work nowhere else, and nothing else works there.
- API keys on the owner's other devices (phase 10d): HTTPS on port 8792, on the Tailscale address only, with
  Tailscale's trusted certificate. Only Tailscale devices, only keys switched on for it, only the /v1/ addresses.
- Websites (web apps): the same 127.0.0.1:8791, from a page in the browser on this PC. A request with an Origin header
  is let in only if that website has a switched-on web pairing, and then only with that pairing's code (never the
  local token). The browser's permission check (OPTIONS) is answered, and every answer carries the CORS headers.

Routes, events and endings are the Kotlin analyst host's, so today's phones work unchanged apart from the address.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from aiohttp import web

from . import apikeys, netguard, runs
from .config import HELLO_APP, PROTOCOL, VERSION
from .pairing import Device, app_id
from .runs import BadRequest, Run, RunSpec

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger("claudein")

KEEPALIVE_S = 5.0
LOCAL = web.AppKey("local", bool)  # True on the program port, False on the phone port
WEB_ORIGIN = web.RequestKey("web_origin", str)  # the website a let-in browser request came from
WEB_MAX_AGE_S = 7200  # how long a browser may remember the answer to its permission check
#: Always offered by this ClaudeIn, whatever the state of Claude Code (added to /hello's feature list).
SERVICE_FEATURES = ["status", "web", "api_keys"]


def _json(status: int, body: dict) -> web.Response:
    return web.Response(status=status, text=json.dumps(body, ensure_ascii=False), content_type="application/json")


def _bearer(request: web.Request) -> str:
    h = request.headers.get("Authorization", "")
    return h[7:].strip() if h.startswith("Bearer ") else ""


def _cors(origin: str) -> dict:
    return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}


def _preflight(origin: str) -> web.Response:
    h = _cors(origin)
    h.update({"Access-Control-Allow-Methods": "GET, POST",
              "Access-Control-Allow-Headers": "Authorization, Content-Type",
              "Access-Control-Allow-Private-Network": "true",
              "Access-Control-Max-Age": str(WEB_MAX_AGE_S)})
    return web.Response(status=204, headers=h)


async def _add_cors(request: web.Request, response: web.StreamResponse) -> None:
    """on_response_prepare: every answer to a let-in website carries the CORS headers, event streams included."""
    origin = request.get(WEB_ORIGIN)
    if origin and "Access-Control-Allow-Origin" not in response.headers:
        response.headers.update(_cors(origin))


class Caller:
    """Who is asking: a paired device (a phone or a website), or a program on this PC."""

    def __init__(self, device: Device | None):
        self.device = device

    @property
    def is_phone(self) -> bool:
        return self.device is not None

    def owns(self, run: Run) -> bool:
        return run.device_id == (self.device.id if self.device else None) and run.is_phone == self.is_phone


class Server:
    def __init__(self, service: "Service"):
        self.service = service
        self.api = apikeys.ApiDoor(service, keepalive=lambda: KEEPALIVE_S)
        self.remote_allowed = netguard.is_tailscale  # who may use the door for other devices (tests replace it)
        self.remote_hosts: set[str] = set()  # the Host values that door answers to: its Tailscale name and addresses

    # --- the two apps ------------------------------------------------------------------------------------------------

    def phone_app(self) -> web.Application:
        return self._app(local=False)

    def local_app(self) -> web.Application:
        return self._app(local=True)

    def remote_app(self) -> web.Application:
        """Phase 10d: the HTTPS door for API keys on the owner's other devices. Only the /v1/ addresses."""
        @web.middleware
        async def guard(request: web.Request, handler):
            openai = "anthropic-version" not in request.headers
            if not self.remote_allowed(request.remote):
                if request.transport is not None:
                    request.transport.close()
                return apikeys.error_response(apikeys.ApiError(403, "permission_error", "Not allowed."), openai)
            if request.host.lower() not in self.remote_hosts:  # DNS rebinding, as on the program port
                return apikeys.error_response(apikeys.ApiError(403, "permission_error", "Not allowed."), openai)
            if request.headers.get("Origin") is not None:  # browser apps come in phase 10c
                return apikeys.error_response(apikeys.ApiError(
                    403, "permission_error", "Apps in a browser can't use ClaudeIn API keys yet."), openai)
            return await handler(request)

        app = web.Application(middlewares=[guard], client_max_size=32 * 1024 * 1024)
        app[apikeys.REMOTE_DOOR] = True
        self.api.routes(app)
        return app

    def _app(self, local: bool) -> web.Application:
        @web.middleware
        async def guard(request: web.Request, handler):
            remote = request.remote
            ok = netguard.is_loopback(remote) if local else netguard.allowed(remote)
            if not ok:
                if request.transport is not None:
                    request.transport.close()
                return _json(403, {"error": "Not allowed."})
            if local:
                refused = self._browser_gate(request)
                if refused is not None:
                    return refused
            return await handler(request)

        app = web.Application(middlewares=[guard], client_max_size=32 * 1024 * 1024)
        app[LOCAL] = local
        if local:
            app.on_response_prepare.append(_add_cors)
        app.router.add_get("/hello", self.hello)
        app.router.add_get("/check", self.check)
        app.router.add_get("/status", self.status)
        app.router.add_post("/runs", self.start_run)
        app.router.add_get("/runs/{id}", self.get_run)
        app.router.add_get("/runs/{id}/events", self.run_events)
        app.router.add_post("/runs/{id}/stop", self.stop_run)
        app.router.add_post("/runs/{id}/tools/{call}", self.tool_answer)
        if local:
            self.api.routes(app)  # API keys (phase 10a): the program port only
        return app

    # --- access ------------------------------------------------------------------------------------------------------

    def _browser_gate(self, request: web.Request) -> web.Response | None:
        """The program port's checks for browsers. None lets the request through.

        - The Host must be this PC by name (127.0.0.1 or localhost, on this port), so a website can't reach ClaudeIn
          through a name of its own that points here (DNS rebinding).
        - A request with an Origin header comes from a web page: it is let in only if that website is paired.
        """
        sock = request.transport.get_extra_info("sockname") if request.transport is not None else None
        port = sock[1] if sock else self.service.local_port
        if request.host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return _json(403, {"error": "Not allowed."})
        origin = request.headers.get("Origin")
        if origin is None:
            return None
        if apikeys.is_api_path(request.path):  # browser apps with API keys come in phase 10c
            openai = "anthropic-version" not in request.headers
            return apikeys.error_response(apikeys.ApiError(
                403, "permission_error", "Apps in a browser can't use ClaudeIn API keys yet."), openai)
        if not self.service.pairings.has_web(origin):
            return _json(403, {"error": "This website isn't paired with ClaudeIn."})
        request[WEB_ORIGIN] = origin
        if request.method == "OPTIONS":
            return _preflight(origin)
        return None

    async def _caller(self, request: web.Request) -> Caller | web.Response:
        svc = self.service
        local = request.app[LOCAL]
        origin = request.get(WEB_ORIGIN)
        key = (f"web:{origin}" if origin else "local") if local else (request.remote or "?")
        if svc.guard.blocked(key):
            return _json(429, {"error": "Too many wrong codes. Try again in an hour."})
        sent = _bearer(request)
        if not sent:  # no code at all is not a guess, so it never counts towards the hour's block
            return _json(401, {"error": "A pairing code is needed." if origin or not local else
                                        "The local token is needed."})
        if local and not origin:
            if svc.token.matches(sent):
                svc.guard.succeeded(key)
                return Caller(None)
            await asyncio.sleep(svc.guard.failed(key))
            return _json(401, {"error": "Wrong local token."})
        device = svc.pairings.check(sent)
        if device is not None and device.is_key:  # a real key, at the wrong door: not a guess, so not counted
            return _json(401, {"error": "API keys work only on the /v1/ addresses."})
        if device is not None and (device.is_web != bool(origin) or (origin and device.origin != origin)):
            device = None  # a website's code only works from that website, on the program port
        if device is None:
            await asyncio.sleep(svc.guard.failed(key))
            return _json(401, {"error": "Wrong pairing code."})
        svc.guard.succeeded(key)
        if not device.enabled:
            return _json(403, {"error": "This device is switched off in ClaudeIn on the PC."})
        svc.changed()
        return Caller(device)

    # --- routes ------------------------------------------------------------------------------------------------------

    async def hello(self, request: web.Request) -> web.Response:
        body = {"app": HELLO_APP, "protocol": PROTOCOL}
        if self.service.claude_version:
            body["claude"] = self.service.claude_version
        body["service"] = "ClaudeIn"
        body["version"] = VERSION
        body["features"] = self.service.claude.features() + SERVICE_FEATURES
        return _json(200, body)

    async def check(self, request: web.Request) -> web.Response:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        s = self.service.scheduler
        return _json(200, {"ok": True, "busy": self.service.settings.paused or s.full, "queue": len(s.waiting),
                           "features": self.service.claude.features()})

    async def status(self, request: web.Request) -> web.Response:
        """How things stand, for an app's status screen: Claude Code, the plan's use, and this app's use today.
        Programs name their app with ?app=. The account email only goes to pairings whose email switch is on."""
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        svc = self.service
        claude = svc.claude
        s = svc.scheduler
        body: dict = {"ok": True, "service": "ClaudeIn", "version": VERSION,
                      "busy": svc.settings.paused or s.full, "paused": svc.settings.paused, "queue": len(s.waiting),
                      "features": claude.features(),
                      "claude": {"state": claude.state, "version": svc.claude_version, "signed_in": svc.signed_in(),
                                 "plan": claude.account.plan if claude.account else None},
                      "plan_use": svc.plan_use()}
        if c.device is not None:
            aid, name = c.device.app_id, c.device.app_name
            if c.device.show_email:
                body["claude"]["email"] = claude.account.email if claude.account else None
        else:
            aid = app_id(request.query.get("app", ""))
            name = svc.pairings.app_name(aid) if aid else None
        if aid:
            cap = svc.pairings.cap(aid)
            used = round(svc.usage.points_today(aid), 2)
            body["app"] = {"id": aid, "name": name, "points_today": used, "cap_points": cap,
                           "cap_reached": cap is not None and used >= cap}
        return _json(200, body)

    def _own_run(self, c: Caller, request: web.Request) -> Run | None:
        """The run named in the address, if this caller started it (someone else's looks the same as none)."""
        self.service.sweep()
        run = self.service.runs.get(request.match_info["id"])
        return run if run is not None and c.owns(run) else None

    async def stop_run(self, request: web.Request) -> web.Response:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        run = self._own_run(c, request)
        if run is None:
            return _json(404, {"ok": False})
        if run.spec.detach and run.result is not None:
            self.service.runs.pop(run.id, None)  # a kept answer the app has already read: free its place
        else:
            run.close()
        return _json(200, {"ok": True})

    async def get_run(self, request: web.Request) -> web.Response:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        run = self._own_run(c, request)
        if run is None:
            return _json(404, {"error": "No such run (it ended over an hour ago, or ClaudeIn restarted)."})
        return _json(200, {"id": run.id, "state": run.state, "done": run.result, "queued_ms": run.queued_ms,
                           "last_seq": run.last_seq})

    async def run_events(self, request: web.Request) -> web.StreamResponse:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        raw = request.query.get("after", "0")
        if not raw.isdigit():
            return _json(400, {"error": '"after" must be a whole number of 0 or more.'})
        run = self._own_run(c, request)
        if run is None:
            return _json(404, {"error": "No such run (it ended over an hour ago, or ClaudeIn restarted)."})
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        try:
            await resp.prepare(request)
            await self._stream(resp, run, int(raw))
        except (ConnectionError, RuntimeError):
            pass  # a reader going away never stops the run
        return resp

    async def tool_answer(self, request: web.Request) -> web.Response:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        run = self.service.runs.get(request.match_info["id"])
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _json(400, {"error": "The answer is not JSON."})
        ok = run is not None and c.owns(run) and run.answer(request.match_info["call"], body)
        return _json(200 if ok else 404, {"ok": ok})

    async def start_run(self, request: web.Request) -> web.StreamResponse:
        c = await self._caller(request)
        if isinstance(c, web.Response):
            return c
        svc = self.service
        try:
            spec = RunSpec.parse(await request.json())
        except (ValueError, UnicodeDecodeError) as e:
            msg = str(e) if isinstance(e, BadRequest) else "The request is not JSON."
            return _json(400, {"error": msg})

        if c.device is not None:
            dev = c.device
            if spec.app is not None and app_id(spec.app) != dev.app_id:
                return _json(403, {"error": f"This pairing is for {dev.app_name}."})
            aid, app_name, label = dev.app_id, dev.app_name, dev.label
        else:
            if spec.app is None:
                return _json(400, {"error": 'Missing "app".'})
            aid = app_id(spec.app)
            if not aid:
                return _json(400, {"error": '"app" must be a name.'})
            app_name = svc.pairings.ensure_app(aid, spec.app).name
            label = f"{app_name} (this PC)"

        if spec.detach and svc.detached_count(aid) >= runs.MAX_DETACHED_PER_APP:
            return _json(429, {"error": f"{app_name} already has {runs.MAX_DETACHED_PER_APP} long runs kept on the "
                                        "PC. Wait for one to finish, or stop one you have read."})

        run = Run(spec, aid, app_name, c.device.id if c.device else None, label, c.is_phone)
        svc.runs[run.id] = run

        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        try:
            await resp.prepare(request)
            if not svc.pairings.model_allowed(aid, spec.model):
                run.finish(runs.done(f"failed: {app_name} isn't allowed to use {spec.model}.",
                                     error_kind="not_allowed"))
                svc.run_finished(run)
            else:
                svc.scheduler.submit(run)
            await self._stream(resp, run, 0)
        except (ConnectionError, RuntimeError):
            if spec.detach:
                log.info("A caller went away; its run carries on (detached).")
            else:
                log.info("A caller went away; its run is stopped.")
        finally:
            if not spec.detach:
                if run.result is None:  # the caller went away (or was cancelled) before the end: stop the run
                    run.close()
                svc.runs.pop(run.id, None)
            # a detached run stays in svc.runs until an hour after it ends (Service.sweep)
        return resp

    async def _stream(self, resp: web.StreamResponse, run: Run, after: int) -> None:
        """Sends [run]'s events after [after], then new ones as they come, until its done event."""
        sent = after
        while True:
            while sent < len(run.log):
                e = run.log[sent]
                sent += 1
                await self._send(resp, e)
                if e.get("type") == "done":
                    return
            if run.result is not None and sent >= len(run.log):
                return  # asked for events after the done event: nothing more will come
            if not await run.wait_past(sent, KEEPALIVE_S):
                await resp.write(b": still working\n\n")

    @staticmethod
    async def _send(resp: web.StreamResponse, event: dict) -> None:
        line = "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n\n"
        await resp.write(line.encode("utf-8"))
