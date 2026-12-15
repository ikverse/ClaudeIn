"""API keys on the owner's other devices (phase 10d): an HTTPS door on the Tailscale address, with Tailscale's trusted
certificate, for keys switched on for it. Also: JSON answers for apps that ask for them.

Tailscale is a stand-in here: its status says this PC is "pc.example.ts.net" at 127.0.0.1, and its certificate is a
self-made one for that name.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import ssl
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from claudein import apikeys, firewall, netguard, service as service_mod, tailscale
from claudein.apikeys import answer_format, json_only
from claudein.tailscale import Tailscale

from .conftest import m, rate_limit, result

openai = pytest.importorskip("openai")

NAME = "pc.example.ts.net"
USER = [{"role": "user", "content": "Say ready"}]


def make_cert(cert_file: Path, key_file: Path, name: str = NAME, serial: int | None = None) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(serial or x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


class FakeTailscale:
    def __init__(self):
        self.state = Tailscale("on", "pc", NAME, ["127.0.0.1"])
        self.fail: str | None = None
        self.fetches = 0

    def status(self) -> Tailscale:
        return self.state

    def fetch(self, full_name: str, cert_file: Path, key_file: Path) -> str | None:
        self.fetches += 1
        if self.fail:
            return self.fail
        make_cert(cert_file, key_file, full_name)
        return None


@pytest.fixture
def ts() -> FakeTailscale:
    return FakeTailscale()


@pytest_asyncio.fixture
async def door(svc, ts):
    """The door switched on, with Tailscale's stand-in; every address counts as a Tailscale one."""
    svc.tailscale_status = ts.status
    svc.fetch_cert = ts.fetch
    svc.server.remote_allowed = lambda address: True
    svc.settings.remote_key_port = 0
    await svc.set_remote_keys(True)
    assert svc.remote_port, svc.remote_problem
    return svc


@pytest.fixture
def far_key(door) -> str:
    _, k = door.pair_key("Phone App", "claude-sonnet-5-5", remote=True)
    return k


def url(svc, path: str) -> str:
    return f"https://127.0.0.1:{svc.remote_port}{path}"


def host(svc) -> dict:
    return {"Host": f"{NAME}:{svc.remote_port}"}


async def post(svc, path: str, body: dict, headers: dict) -> tuple[int, dict]:
    async with aiohttp.ClientSession() as s:
        async with s.post(url(svc, path), json=body, headers={**host(svc), **headers}, ssl=False) as r:
            return r.status, await r.json(content_type=None)


async def chat(svc, key: str) -> tuple[int, dict]:
    """An OpenAI-style question on the door, as EGX Analyzer sends it."""
    return await post(svc, "/v1/chat/completions", {"model": "gpt-4o", "messages": USER},
                      {"Authorization": f"Bearer {key}"})


# --- small parts -----------------------------------------------------------------------------------------------------------

def test_tailscale_only():
    assert netguard.is_tailscale("100.101.102.103") and netguard.is_tailscale("fd7a:115c:a1e0::5")
    for a in ("192.168.1.5", "10.0.0.2", "127.0.0.1", "8.8.8.8", None, "nonsense"):
        assert not netguard.is_tailscale(a)


def test_tailscale_ipv6_addresses():
    text = json.dumps({"BackendState": "Running", "Self": {"DNSName": "pc.example.ts.net.",
                                                           "TailscaleIPs": ["100.64.1.2", "fd7a:115c:a1e0::9"]}})
    t = tailscale.parse(text)
    assert t.addresses == ["100.64.1.2"] and t.addresses6 == ["fd7a:115c:a1e0::9"] and t.full_name == NAME


def test_firewall_rule_for_keys():
    script = firewall.setup_script(Path(r"C:\ClaudeIn\ClaudeIn.exe"), 8792, keys=True)
    assert "'ClaudeIn API keys'" in script and "-LocalPort 8792" in script
    assert "LocalSubnet" not in script and "100.64.0.0/10" in script  # Tailscale only, not the home network
    assert "'ClaudeIn API keys'" in firewall.read_script(keys=True)
    assert "'ClaudeIn phones'" in firewall.setup_script(Path(r"C:\x.exe"), 8790)  # the phones' rule as before


def test_fetch_cert_without_tailscale(tmp_path, monkeypatch):
    monkeypatch.setattr(tailscale, "find_exe", lambda: None)
    assert "isn't installed" in tailscale.fetch_cert(NAME, tmp_path / "c.pem", tmp_path / "k.pem")


def test_cert_ends(tmp_path):
    make_cert(tmp_path / "c.pem", tmp_path / "k.pem")
    ends = tailscale.cert_ends(tmp_path / "c.pem")
    assert ends is not None and ends > dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=80)
    assert tailscale.cert_ends(tmp_path / "missing.pem") is None


# --- the door ------------------------------------------------------------------------------------------------------------

async def test_door_opens_with_the_tailscale_name(door, ts):
    assert door.remote_address == f"https://{NAME}:{door.remote_port}"
    assert ts.fetches == 1 and not any("API keys" in p for p in door.problems())


async def test_certificate_is_the_one_tailscale_gave(door, far_key):
    ctx = ssl.create_default_context(cafile=str(door.folder / service_mod.REMOTE_CERT))
    async with aiohttp.ClientSession() as s:
        async with s.get(url(door, "/v1/models"), headers={**host(door), "x-api-key": far_key,
                                                          "anthropic-version": "2023-06-01"},
                         ssl=ctx, server_hostname=NAME) as r:
            assert r.status == 200  # the certificate checks out for the Tailscale name


async def test_key_with_other_devices_on(door, far_key, fake):
    status, r = await chat(door, far_key)
    assert status == 200 and r["choices"][0]["message"]["content"] == "ready"
    assert door.usage.runs(0)[0]["app"] == "phone-app"


async def test_key_for_this_pc_only_is_refused(door):
    _, k = door.pair_key("Desk App", "claude-sonnet-5-5")  # "Other devices" off
    status, r = await chat(door, k)
    assert status == 403 and "Other devices" in r["error"]["message"]
    d = next(d for d in door.pairings.devices.values() if d.app_name == "Desk App")
    door.set_key_options(d.id, remote=True)
    status, r = await chat(door, k)
    assert status == 200 and r["choices"][0]["message"]["content"] == "ready"


async def test_only_keys_and_only_v1(door, far_key):
    status, _ = await post(door, "/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER},
                           {"x-api-key": door.token.token})
    assert status == 401  # the local token is never accepted here
    _, phone_code = door.pair("Signal Lab", "Phone")
    status, _ = await post(door, "/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER},
                           {"x-api-key": phone_code})
    assert status == 401  # nor a phone's code
    async with aiohttp.ClientSession() as s:
        for path in ("/hello", "/status", "/check"):
            async with s.get(url(door, path), headers={**host(door), "Authorization": f"Bearer {far_key}"},
                             ssl=False) as r:
                assert r.status == 404  # ClaudeIn's own addresses aren't on this door
        async with s.post(url(door, "/runs"), json={}, headers={**host(door), "Authorization": f"Bearer {far_key}"},
                          ssl=False) as r:
            assert r.status == 404


async def test_wrong_host_and_browsers_refused(door, far_key):
    body = {"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER}
    async with aiohttp.ClientSession() as s:
        async with s.post(url(door, "/v1/messages"), json=body, ssl=False,
                          headers={"Host": f"evil.example.com:{door.remote_port}", "x-api-key": far_key}) as r:
            assert r.status == 403
    status, b = await post(door, "/v1/messages", body, {"x-api-key": far_key, "Origin": "https://app.example.com"})
    assert status == 403 and "browser" in b["error"]["message"]


async def test_only_tailscale_devices(door, far_key):
    door.server.remote_allowed = netguard.is_tailscale  # the real check: 127.0.0.1 is not a Tailscale address
    with pytest.raises((aiohttp.ClientError, ConnectionError)):
        await post(door, "/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER},
                   {"x-api-key": far_key})


async def test_wrong_keys_counted_per_device(door, far_key):
    door.guard.failed = (lambda orig: (lambda key: (orig(key), 0.0)[1]))(door.guard.failed)
    async with aiohttp.ClientSession() as s:
        for _ in range(3):
            async with s.get(url(door, "/v1/models"), ssl=False,
                             headers={**host(door), "x-api-key": "sk-ant-claudein-WRONG"}) as r:
                assert r.status == 401
    assert door.guard.failures.get("apikey:127.0.0.1") == 3
    assert "apikey" not in door.guard.failures  # programs on this PC are not affected


async def test_switch_off_closes_the_door(door, far_key):
    port = door.remote_port
    await door.set_remote_keys(False)
    assert door.remote_port is None and door.remote_address == "" and not door.settings.remote_keys
    with pytest.raises((aiohttp.ClientError, ConnectionError)):
        async with aiohttp.ClientSession() as s:
            await s.get(f"https://127.0.0.1:{port}/v1/models", ssl=False)


async def test_problems_shown(svc, ts):
    svc.tailscale_status, svc.fetch_cert = ts.status, ts.fetch
    svc.settings.remote_key_port = 0
    ts.state = Tailscale("off")
    await svc.set_remote_keys(True)
    assert svc.remote_port is None and any("Tailscale is off" in p for p in svc.problems())
    ts.state = Tailscale("on", "pc", NAME, ["127.0.0.1"])
    ts.fail = "HTTPS certificates are switched off in Tailscale."
    await svc.set_remote_keys(True)
    assert svc.remote_port is None and any("HTTPS certificates" in p for p in svc.problems())
    await svc.set_remote_keys(False)
    assert not any("API keys" in p for p in svc.problems())


async def test_door_opens_at_start_when_switched_on(home, fake, cli, ts):
    from claudein.service import Service

    from .conftest import make_claude
    claude, _ = make_claude(home, cli)
    s = Service(home, query_fn=fake.query, claude=claude)
    s.tailscale_status, s.fetch_cert = ts.status, ts.fetch
    s.settings.remote_keys, s.settings.remote_key_port = True, 0
    await s.start(use_tls=False, phone_port=0, local_port=0)
    try:
        assert s.remote_port and s.remote_address.startswith(f"https://{NAME}:")
    finally:
        await s.stop()
    assert s.remote_port is None


async def test_renewed_certificate_used_at_once(door, ts, monkeypatch, far_key):
    async def serial() -> int:
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        _, w = await asyncio.open_connection("127.0.0.1", door.remote_port, ssl=ctx, server_hostname=NAME)
        try:
            der = w.get_extra_info("ssl_object").getpeercert(binary_form=True)
        finally:
            w.close()
        return x509.load_der_x509_certificate(der).serial_number

    first = await serial()
    await door.stop_remote()
    monkeypatch.setattr(service_mod, "REMOTE_RENEW_S", 0.05)
    await door.start_remote()
    await asyncio.sleep(0.4)
    assert ts.fetches >= 3  # the start, then the renewals
    assert await serial() != first


# --- JSON answers -------------------------------------------------------------------------------------------------------

def test_answer_format():
    assert answer_format({"response_format": {"type": "json_object"}}, openai=True) == (True, None)
    shape = {"type": "object", "properties": {"up": {"type": "boolean"}}}
    assert answer_format({"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": shape}}},
                         openai=True) == (True, shape)
    assert answer_format({"output_format": {"type": "json_schema", "schema": shape}}, openai=False) == (True, shape)
    assert answer_format({"output_config": {"format": {"type": "json_schema", "schema": shape}}},
                         openai=False) == (True, shape)
    assert answer_format({"response_format": {"type": "text"}}, openai=True) == (False, None)
    assert answer_format({"response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "array"}}}},
                         openai=True) == (True, None)  # a shape ClaudeIn can't hand on: plain JSON


def test_json_only():
    assert json_only('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert json_only('Here it is: {"a": [1, 2]} hope that helps') == '{"a": [1, 2]}'
    assert json_only('[1, 2]') == '[1, 2]'
    assert json_only("no json here") == "no json here"


async def test_openai_json_object(svc, fake):
    from .test_apikeys import say

    fake.script = say('Sure!\n```json\n{"signal": ', '"buy"}\n```')
    _, k = svc.pair_key("EGX", "claude-sonnet-5-5")
    client = openai.AsyncOpenAI(api_key=k, base_url=f"http://127.0.0.1:{svc.local_port}/v1", max_retries=0)
    r = await client.chat.completions.create(model="x", messages=USER, response_format={"type": "json_object"},
                                             temperature=0.2)
    assert json.loads(r.choices[0].message.content) == {"signal": "buy"}
    stream = await client.chat.completions.create(model="x", messages=USER, response_format={"type": "json_object"},
                                                  stream=True)
    text = "".join([c.choices[0].delta.content or "" async for c in stream if c.choices])
    assert json.loads(text) == {"signal": "buy"}


async def test_json_instruction_reaches_claude(svc, fake):
    seen = []

    async def script(prompt, options, tools):
        seen.append(Path(options.system_prompt["path"]).read_text(encoding="utf-8"))
        async for x in fake.plain(prompt, options, tools):
            yield x

    fake.script = script
    _, k = svc.pair_key("EGX", "claude-sonnet-5-5")
    client = openai.AsyncOpenAI(api_key=k, base_url=f"http://127.0.0.1:{svc.local_port}/v1", max_retries=0)
    await client.chat.completions.create(model="x", messages=[{"role": "system", "content": "Analyse."}] + USER,
                                         response_format={"type": "json_object"})
    assert seen[0] == "Analyse.\n\n" + apikeys.JSON_ONLY


async def test_json_schema_uses_the_set_shape(svc, fake):
    shape = {"type": "object", "properties": {"up": {"type": "boolean"}}, "required": ["up"]}

    async def shaped(prompt, options, tools):
        assert options.output_format == {"type": "json_schema", "schema": shape}
        yield m({"type": "assistant", "message": {"model": "x", "content": [{"type": "text", "text": "thinking"}],
                                                  "stop_reason": "end_turn"}})
        yield rate_limit()
        yield result("", structured_output={"up": True})

    fake.script = shaped
    _, k = svc.pair_key("EGX", "claude-sonnet-5-5")
    client = openai.AsyncOpenAI(api_key=k, base_url=f"http://127.0.0.1:{svc.local_port}/v1", max_retries=0)
    r = await client.chat.completions.create(
        model="x", messages=USER, response_format={"type": "json_schema", "json_schema": {"name": "s", "schema": shape}})
    assert json.loads(r.choices[0].message.content) == {"up": True}
