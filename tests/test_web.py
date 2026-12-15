"""Web apps: websites paired with ClaudeIn use the program port from a browser on this PC."""

from __future__ import annotations

import json
from typing import AsyncIterator

import aiohttp
import pytest
import pytest_asyncio

from claudein.pairing import Pairings, web_origin

from .conftest import EMAIL, Phone, spec

SITE = "https://app.example.com"
OTHER = "https://other.example.org"


class Web(Phone):
    """A fake web page: a Phone that also sends the browser's Origin header."""

    def __init__(self, base: str, code: str, origin: str = SITE):
        super().__init__(base, code)
        self.origin = origin

    def _h(self, auth: str | None = "default") -> dict:
        h = super()._h(auth)
        if self.origin:
            h["Origin"] = self.origin
        return h


@pytest_asyncio.fixture
async def site(svc) -> AsyncIterator[Web]:
    _, code = svc.pair_web("My Web App", SITE)
    w = Web(f"http://127.0.0.1:{svc.local_port}", code)
    try:
        yield w
    finally:
        await w.close()


def no_waiting(svc) -> None:
    """Wrong codes are still counted, but answered at once (the real wait would make these tests slow)."""
    orig = svc.guard.failed
    svc.guard.failed = lambda key: (orig(key), 0.0)[1]


# --- pairing --------------------------------------------------------------------------------------------------------------

def test_web_origin_forms():
    assert web_origin("https://Hub.Example.com/page?x=1") == "https://hub.example.com"
    assert web_origin("hub.example.com") == "https://hub.example.com"
    assert web_origin("https://hub.example.com:443") == "https://hub.example.com"
    assert web_origin("https://hub.example.com:8443") == "https://hub.example.com:8443"
    assert web_origin("http://localhost:3000") == "http://localhost:3000"
    assert web_origin("http://127.0.0.1:5173/") == "http://127.0.0.1:5173"
    for bad in ("http://hub.example.com", "ftp://hub.example.com", "https://", "https://user:pw@hub.example.com",
                "https://hub.example.com:99999"):
        with pytest.raises(ValueError):
            web_origin(bad)


def test_old_devices_file_loads(tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps({
        "devices": [{"id": "d1", "app_id": "signal-lab", "app_name": "Signal Lab", "device": "Phone",
                     "code_hash": "x", "created": 1.0}],
        "apps": {"signal-lab": {"name": "Signal Lab", "models": []}}}), encoding="utf-8")
    p = Pairings(tmp_path)
    d = p.devices["d1"]
    assert d.kind == "phone" and d.origin is None and not d.is_web and not d.show_email
    assert d.label == "Signal Lab — Phone"


def test_pair_web(tmp_path):
    p = Pairings(tmp_path)
    dev, code = p.pair_web("My Web App", "https://App.Example.com/claude")
    assert dev.is_web and dev.origin == SITE and dev.app_id == "my-web-app"
    assert dev.label == f"My Web App — website {SITE}"
    assert code not in (tmp_path / "devices.json").read_text(encoding="utf-8")  # only its hash is kept
    assert p.has_web(SITE) and not p.has_web(OTHER)
    p.set_enabled(dev.id, False)
    assert not p.has_web(SITE)  # a switched-off website is no longer let in at all
    with pytest.raises(ValueError):
        p.pair_web("", SITE)


# --- the browser gate -------------------------------------------------------------------------------------------------------

async def test_unknown_website_refused(svc, site):
    stranger = Web(site.base, site.code, origin=OTHER)
    try:
        status, body = await stranger.get("/check")
        assert status == 403 and "isn't paired" in body["error"]
        async with stranger.session.options(site.base + "/runs", headers={"Origin": OTHER}) as r:
            assert r.status == 403 and "Access-Control-Allow-Origin" not in r.headers
    finally:
        await stranger.close()


async def test_preflight(svc, site):
    headers = {"Origin": SITE, "Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "authorization, content-type",
               "Access-Control-Request-Private-Network": "true"}
    async with site.session.options(site.base + "/runs", headers=headers) as r:
        assert r.status == 204
        assert r.headers["Access-Control-Allow-Origin"] == SITE
        assert r.headers["Access-Control-Allow-Methods"] == "GET, POST"
        assert r.headers["Access-Control-Allow-Headers"] == "Authorization, Content-Type"
        assert r.headers["Access-Control-Allow-Private-Network"] == "true"
        assert r.headers["Access-Control-Max-Age"] == "7200"
        assert r.headers["Vary"] == "Origin"


async def test_cors_on_json_and_stream(svc, site):
    async with site.session.get(site.base + "/check", headers=site._h()) as r:
        assert r.status == 200
        assert r.headers["Access-Control-Allow-Origin"] == SITE and r.headers["Vary"] == "Origin"
    async with site.session.post(site.base + "/runs", json=spec(), headers=site._h()) as r:
        assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
        assert r.headers["Access-Control-Allow-Origin"] == SITE and r.headers["Vary"] == "Origin"
        text = (await r.read()).decode()
    assert '"type":"done"' in text and '"ending":"done"' in text
    # error answers carry them too, so the page can read why
    async with site.session.get(site.base + "/check", headers=site._h("WRONGWRONG")) as r:
        assert r.status == 401 and r.headers["Access-Control-Allow-Origin"] == SITE


async def test_programs_get_no_cors_headers(svc, program):
    async with program.session.get(program.base + "/check", headers=program._h()) as r:
        assert r.status == 200 and "Access-Control-Allow-Origin" not in r.headers


async def test_wrong_host_refused(svc, site, program):
    for who in (site, program):
        h = who._h()
        h["Host"] = f"claude.attacker.example:{svc.local_port}"
        async with who.session.get(who.base + "/check", headers=h) as r:
            assert r.status == 403
    h = program._h()
    h["Host"] = f"localhost:{svc.local_port}"
    async with program.session.get(program.base + "/check", headers=h) as r:
        assert r.status == 200


async def test_local_token_refused_from_a_website(svc, site):
    status, _ = await site.get("/check", auth=svc.token.token)
    assert status == 401


async def test_code_only_works_from_its_own_website(svc, site):
    svc.pair_web("Other App", OTHER)  # so the other website passes the gate
    thief = Web(site.base, site.code, origin=OTHER)
    try:
        status, _ = await thief.get("/check")
        assert status == 401
    finally:
        await thief.close()
    # and not without an Origin either (that is the program route, which wants the local token)
    async with site.session.get(site.base + "/check", headers={"Authorization": f"Bearer {site.code}"}) as r:
        assert r.status == 401


async def test_web_code_refused_on_phone_port(svc, site):
    p = Phone(f"http://127.0.0.1:{svc.phone_port}", site.code)
    try:
        status, _ = await p.get("/check")
        assert status == 401
    finally:
        await p.close()


async def test_switched_off_website(svc, site):
    dev = next(d for d in svc.pairings.devices.values() if d.is_web)
    svc.set_device_enabled(dev.id, False)
    status, _ = await site.get("/check")
    assert status == 403


# --- who is asking ------------------------------------------------------------------------------------------------------------

async def test_app_must_match(svc, site):
    out = await site.ask(spec(app="Signal Lab"))
    assert out[0] == 403 and "My Web App" in out[1]["error"]
    events = await site.ask(spec(app="my-web-app"))
    assert events[-1]["type"] == "done" and events[-1]["ending"] == "done"


async def test_tools_answered_by_the_page(svc, site, fake):
    from .conftest import m, result

    async def script(prompt, options, tools):
        out = await tools["get_notes"]({})
        yield m({"type": "assistant", "message": {"model": "x", "content": [{"type": "text", "text": "ok"}],
                                                  "stop_reason": "end_turn"}})
        yield result(str(out))

    fake.script = script
    tool = {"name": "get_notes", "description": "Reads the notes.", "input_schema": {"type": "object"}}
    events = await site.ask(spec(builtin_tools=[], tools=[tool]), on_tool=lambda e: {"text": "the notes"})
    assert any(e["type"] == "tool" for e in events) and events[-1]["type"] == "done"


async def test_run_ownership(svc, site, program, phone):
    events = await site.ask(spec(detach=True))
    rid = events[0]["id"]
    assert (await site.get(f"/runs/{rid}"))[0] == 200
    assert (await program.get(f"/runs/{rid}"))[0] == 404
    assert (await program.post(f"/runs/{rid}/stop", {}))[0] == 404
    p_events = await program.ask(spec(app="village", detach=True))
    assert (await site.get(f"/runs/{p_events[0]['id']}"))[0] == 404
    assert (await site.post(f"/runs/{p_events[0]['id']}/stop", {}))[0] == 404
    assert (await site.post(f"/runs/{rid}/stop", {}))[0] == 200


# --- wrong codes --------------------------------------------------------------------------------------------------------------

async def test_wrong_codes_from_a_website_never_lock_out_programs(svc, site, program):
    no_waiting(svc)
    for _ in range(25):
        await site.get("/check", auth="WRONGWRONG")
    assert (await site.get("/check"))[0] == 429  # that website is blocked for an hour...
    assert (await program.get("/check"))[0] == 200  # ...programs on this PC are not


async def test_no_code_is_not_a_guess(svc, program):
    no_waiting(svc)
    for _ in range(25):
        assert (await program.get("/check", auth=None))[0] == 401
    assert (await program.get("/check"))[0] == 200


# --- /status and /hello -------------------------------------------------------------------------------------------------------

async def test_status_for_a_website(svc, site):
    status, body = await site.get("/status")
    assert status == 200 and body["ok"] and body["service"] == "ClaudeIn"
    assert body["claude"]["version"] == svc.claude_version and body["claude"]["signed_in"] is True
    assert "email" not in body["claude"] and "path" not in body["claude"]
    assert body["app"] == {"id": "my-web-app", "name": "My Web App", "points_today": 0.0, "cap_points": None,
                           "cap_reached": False}
    assert "plan_use" in body and "busy" in body and "queue" in body
    dev = next(d for d in svc.pairings.devices.values() if d.is_web)
    svc.pairings.set_show_email(dev.id, True)
    _, body = await site.get("/status")
    assert body["claude"]["email"] == EMAIL


async def test_status_for_phones_and_programs(svc, phone, program):
    _, body = await phone.get("/status")
    assert body["app"]["id"] == "signal-lab" and "email" not in body["claude"]
    svc.pairings.set_cap("village", 5)
    _, body = await program.get("/status?app=Village")
    assert body["app"]["id"] == "village" and body["app"]["cap_points"] == 5 and "email" not in body["claude"]
    _, body = await program.get("/status")
    assert "app" not in body


async def test_check_unchanged(svc, site, phone, program):
    for who in (site, phone, program):
        _, body = await who.get("/check")
        assert set(body) == {"ok", "busy", "queue", "features"}


async def test_hello_lists_status_and_web(svc, site):
    async with aiohttp.ClientSession() as s:
        async with s.get(f"http://127.0.0.1:{svc.local_port}/hello") as r:
            features = (await r.json())["features"]
    assert features[-3:] == ["status", "web", "api_keys"]
