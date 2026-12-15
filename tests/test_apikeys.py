"""API keys (phase 10a): apps without ClaudeIn support use a ClaudeIn key on the program port's /v1/ addresses.

The official Anthropic and OpenAI Python libraries are run against ClaudeIn, as the apps would use them. They are
test-only packages (`pip install anthropic openai` in .venv); these tests are skipped without them.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import aiohttp
import pytest

from claudein import apikeys
from claudein.apikeys import ApiError, TextGate, parse_anthropic, parse_openai, pick_model
from claudein.pairing import KEY_PREFIX, Device, Pairings
from claudein.runner import prompt_blocks
from claudein.runs import Picture, RunSpec, Turn

from .conftest import Phone, rate_limit, result, stream_text, until

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()
PDF = base64.b64encode(b"%PDF-1.7\n%fake\n").decode()


def dev(**over) -> Device:
    d = Device(id="k1", app_id="my-app", app_name="My App", device="API key", code_hash="x", created=0.0,
               kind="key", default_model="claude-sonnet-5-5")
    for k, v in over.items():
        setattr(d, k, v)
    return d


def say(*pieces: str):
    """A fake Claude Code answer that arrives in [pieces]."""
    async def script(prompt, options, tools):
        from .conftest import m
        yield m({"type": "stream_event", "uuid": "u", "session_id": "s", "event": {"type": "message_start",
                                                                                   "message": {}}})
        for p in pieces:
            yield m({"type": "stream_event", "uuid": "u", "session_id": "s",
                     "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": p}}})
        text = "".join(pieces)
        yield m({"type": "assistant", "message": {"model": "x", "content": [{"type": "text", "text": text}],
                                                  "stop_reason": "end_turn"}})
        yield rate_limit()
        yield result(text)
    return script


def say_and_keep_going(*pieces: str):
    """Like say(), but Claude Code is still writing when ClaudeIn has seen enough."""
    async def script(prompt, options, tools):
        import asyncio
        from .conftest import m
        yield m({"type": "stream_event", "uuid": "u", "session_id": "s", "event": {"type": "message_start",
                                                                                   "message": {}}})
        for p in pieces:
            yield m({"type": "stream_event", "uuid": "u", "session_id": "s",
                     "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": p}}})
        await asyncio.sleep(30)
        yield result("".join(pieces))
    return script


@pytest.fixture
def key(svc) -> str:
    _, k = svc.pair_key("My App", "claude-sonnet-5-5")
    return k


@pytest.fixture
def base(svc) -> str:
    return f"http://127.0.0.1:{svc.local_port}"


def ant(base: str, key: str):
    return anthropic.AsyncAnthropic(api_key=key, base_url=base, max_retries=0)


def oai(base: str, key: str):
    return openai.AsyncOpenAI(api_key=key, base_url=base + "/v1", max_retries=0)


USER = [{"role": "user", "content": "Say ready"}]


# --- keys --------------------------------------------------------------------------------------------------------------

def test_pair_key(tmp_path):
    p = Pairings(tmp_path)
    d, k = p.pair_key("My App", "claude-opus-5-5", "background")
    assert k.startswith(KEY_PREFIX) and len(k) == len(KEY_PREFIX) + 40
    assert d.is_key and d.label == "My App — API key" and d.default_model == "claude-opus-5-5"
    assert d.priority == "background"
    assert k not in (tmp_path / "devices.json").read_text(encoding="utf-8")  # only its hash is kept
    d.created = time.time() - 30 * 24 * 3600  # made a month ago and never used: a key doesn't expire
    p.prune()
    assert p.check(k) is not None
    with pytest.raises(ValueError):
        p.pair_key("", "claude-opus-5-5")
    with pytest.raises(ValueError):
        p.pair_key("X", "Not A Model")
    with pytest.raises(ValueError):
        p.pair_key("X", "claude-opus-5-5", "urgent")
    p.set_key_options(d.id, default_model="claude-haiku-5-5", priority="interactive")
    assert Pairings(tmp_path).devices[d.id].default_model == "claude-haiku-5-5"


async def test_hello_lists_api_keys(svc, base):
    async with aiohttp.ClientSession() as s:
        async with s.get(base + "/hello") as r:
            assert "api_keys" in (await r.json())["features"]


# --- the Anthropic library -----------------------------------------------------------------------------------------------

async def test_anthropic_whole_answer(svc, base, key, fake):
    msg = await ant(base, key).messages.create(model="claude-sonnet-5-5", max_tokens=100, messages=USER)
    assert msg.content[0].text == "ready" and msg.stop_reason == "end_turn" and msg.role == "assistant"
    assert msg.id.startswith("msg_") and msg.model == "claude-sonnet-5-5"
    assert msg.usage.input_tokens == 3 and msg.usage.output_tokens == 5
    assert msg.usage.cache_read_input_tokens == 7
    _, options = fake.calls[0]
    assert options.model == "claude-sonnet-5-5"
    assert options.tools == []  # no web search unless the app asks
    rows = svc.usage.runs(0)
    assert rows[0]["app"] == "my-app" and rows[0]["ending"] == "done"


async def test_anthropic_stream(svc, base, key, fake):
    fake.script = say("Hel", "lo ", "there")
    async with ant(base, key).messages.stream(model="claude-opus-5-5", max_tokens=100, messages=USER) as s:
        pieces = [t async for t in s.text_stream]
        final = await s.get_final_message()
    assert "".join(pieces) == "Hello there"
    assert final.content[0].text == "Hello there" and final.stop_reason == "end_turn"
    assert final.usage.output_tokens == 5
    assert fake.calls[0][1].model == "claude-opus-5-5"


async def test_anthropic_models_and_count(svc, base, key):
    c = ant(base, key)
    ids = [m.id async for m in c.models.list()]
    assert ids == [m for m, _ in apikeys.KNOWN_MODELS]
    one = await c.models.retrieve("claude-opus-5-5")
    assert one.display_name == "Claude Opus 5.5"
    n = await c.messages.count_tokens(model="claude-opus-5-5", messages=[{"role": "user", "content": "x" * 400}])
    assert n.input_tokens >= 100
    svc.pairings.set_models("my-app", ["claude-haiku-5-5"])
    assert [m.id async for m in c.models.list()] == ["claude-haiku-5-5"]


async def test_anthropic_web_search_tool(svc, base, key, fake):
    await ant(base, key).messages.create(model="claude-sonnet-5-5", max_tokens=100, messages=USER,
                                         tools=[{"type": "web_search_20250305", "name": "web_search"}])
    assert fake.calls[0][1].tools == ["WebSearch"]


# --- the OpenAI library ------------------------------------------------------------------------------------------------

async def test_openai_whole_answer(svc, base, key, fake):
    r = await oai(base, key).chat.completions.create(
        model="gpt-4o", messages=[{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}])
    assert r.choices[0].message.content == "ready" and r.choices[0].finish_reason == "stop"
    assert r.usage.completion_tokens == 5 and r.usage.prompt_tokens == 3 + 7 + 11
    assert fake.calls[0][1].model == "claude-sonnet-5-5"  # a GPT name becomes the key's default model


async def test_openai_stream_with_usage(svc, base, key, fake):
    fake.script = say("one ", "two")
    stream = await oai(base, key).chat.completions.create(model="claude-haiku-5-5", messages=USER, stream=True,
                                                          stream_options={"include_usage": True})
    text, finish, usage = "", None, None
    async for chunk in stream:
        if chunk.choices:
            text += chunk.choices[0].delta.content or ""
            finish = chunk.choices[0].finish_reason or finish
        if chunk.usage:
            usage = chunk.usage
    assert text == "one two" and finish == "stop" and usage.completion_tokens == 5


async def test_openai_models(svc, base, key):
    ids = [m.id async for m in oai(base, key).models.list()]
    assert "claude-opus-5-5" in ids


# --- stop sequences and max length ----------------------------------------------------------------------------------------

def test_gate_stop_sequence_split_over_pieces():
    g = TextGate(["STOP"], None)
    out = g.feed("Hello S") + g.feed("TO") + g.feed("P and more")
    assert out == "Hello " and g.stop_reason == "stop_sequence" and g.stop_sequence == "STOP"
    assert g.feed("later") == ""


def test_gate_holds_back_only_while_unclear():
    g = TextGate(["\n\nHuman:"], None)
    assert g.feed("A\n") == "A"
    assert g.feed("x") == "\nx"
    assert g.finish() == "" and g.stop_reason is None
    g = TextGate(["END"], None)
    assert g.feed("abcE") == "abc" and g.finish() == "E"


def test_gate_max_tokens():
    g = TextGate([], 2)
    assert g.feed("12345") == "12345" and g.stop_reason is None
    assert g.feed("67890") == "678" and g.stop_reason == "max_tokens"
    g = TextGate([], 2)
    assert g.feed("12345678") == "12345678" and g.finish() == "" and g.stop_reason is None


async def test_stop_sequence_through_the_library(svc, base, key, fake):
    fake.script = say_and_keep_going("Hello S", "TOP and more")
    msg = await ant(base, key).messages.create(model="claude-sonnet-5-5", max_tokens=100, messages=USER,
                                               stop_sequences=["STOP"])
    assert msg.content[0].text == "Hello " and msg.stop_reason == "stop_sequence" and msg.stop_sequence == "STOP"
    await until(lambda: bool(svc.usage.runs(0)))
    assert svc.usage.runs(0)[0]["ending"] == "done"


async def test_max_tokens_through_the_library(svc, base, key, fake):
    fake.script = say_and_keep_going("abcdefgh", "ijklmnop")
    r = await oai(base, key).chat.completions.create(model="claude-sonnet-5-5", messages=USER, max_tokens=3)
    assert r.choices[0].message.content == "abcdefghijkl" and r.choices[0].finish_reason == "length"
    await until(lambda: bool(svc.usage.runs(0)))
    assert svc.usage.runs(0)[0]["ending"] == "cut short"
    assert fake.cancelled == 1  # Claude Code was stopped, not left writing


# --- reading requests ------------------------------------------------------------------------------------------------------

def test_anthropic_request_becomes_a_run():
    spec, stream = parse_anthropic({
        "model": "claude-3-5-sonnet-20241022", "max_tokens": 50, "stream": True, "temperature": 0.2,
        "system": [{"type": "text", "text": "One."}, {"type": "text", "text": "Two.", "cache_control": {}}],
        "messages": [{"role": "user", "content": "Hi"}, {"role": "user", "content": [{"type": "text", "text": "Again"}]},
                     {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm"},
                                                       {"type": "text", "text": "Hello"}]},
                     {"role": "user", "content": [{"type": "image", "source": {"type": "base64",
                                                                               "media_type": "image/png",
                                                                               "data": PNG}},
                                                  {"type": "text", "text": "What is this?"}]}]}, dev())
    assert stream and spec.model == "claude-sonnet-5-5"  # an old name: the key's default
    assert spec.system == "One.\n\nTwo."
    assert [(t.role, t.text) for t in spec.history] == [("user", "Hi\n\nAgain"), ("assistant", "Hello")]
    assert spec.prompt == "What is this?" and len(spec.images) == 1 and spec.max_tokens == 50
    assert spec.builtin_tools == []


def test_openai_request_becomes_a_run():
    spec, stream, usage = parse_openai({
        "model": "o3", "stop": "END", "max_completion_tokens": 9,
        "messages": [{"role": "developer", "content": "Be kind."},
                     {"role": "user", "content": [{"type": "text", "text": "Look"},
                                                  {"type": "image_url",
                                                   "image_url": {"url": "data:image/png;base64," + PNG}}]},
                     {"role": "assistant", "content": "Nice"}, {"role": "user", "content": "More"}]},
        dev(default_model="claude-haiku-5-5"))
    assert not stream and not usage and spec.model == "claude-haiku-5-5" and spec.system == "Be kind."
    assert spec.stop_sequences == ["END"] and spec.max_tokens == 9
    assert spec.history[0].text == "Look" and len(spec.history[0].images) == 1 and spec.prompt == "More"


def test_no_system_gets_a_plain_one():
    spec, _ = parse_anthropic({"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER}, dev())
    assert spec.system == apikeys.DEFAULT_SYSTEM


def test_pick_model():
    d = dev(default_model="claude-haiku-5-5")
    assert pick_model("claude-opus-5-5", d) == "claude-opus-5-5"
    assert pick_model("claude-opus-5-5-20260101", d) == "claude-opus-5-5"
    assert pick_model("opus", d) == "claude-opus-5-5"
    assert pick_model("gpt-4o-mini", d) == "claude-haiku-5-5"
    assert pick_model(None, d) == "claude-haiku-5-5"


@pytest.mark.parametrize("body, words", [
    ({"messages": USER}, "model"),
    ({"model": "claude-opus-5-5", "messages": []}, "messages"),
    ({"model": "claude-opus-5-5", "messages": [{"role": "assistant", "content": "Sure"}]}, "last message"),
    ({"model": "claude-opus-5-5", "messages": USER, "tools": [{"name": "f", "input_schema": {}}]}, "Tool use"),
    ({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}]}]}, "web links"),
    ({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": PNG}}]}]}, "JPEG"),
    ({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "x"}]}]}, "Tool use"),
    ({"model": "claude-opus-5-5", "messages": USER, "max_tokens": 0}, "max_tokens"),
])
def test_anthropic_refusals(body, words):
    with pytest.raises(ApiError) as e:
        parse_anthropic(body, dev())
    assert e.value.status == 400 and words in e.value.message


def test_pdf_and_text_documents():
    spec, _ = parse_anthropic({"model": "claude-opus-5-5", "max_tokens": 5, "messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": PDF}},
        {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "Notes"}},
        {"type": "text", "text": "Sum up"}]}]}, dev())
    assert spec.images[0].mime_type == "application/pdf" and spec.prompt == "Notes\n\nSum up"
    blocks = prompt_blocks(spec)
    assert blocks[0]["type"] == "document" and blocks[0]["source"]["media_type"] == "application/pdf"
    with pytest.raises(ApiError):
        parse_anthropic({"model": "claude-opus-5-5", "max_tokens": 5, "messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": PNG}}]}]},
            dev())


def test_openai_refusals():
    for body in ({"model": "x", "messages": USER, "tools": [{"type": "function"}]},
                 {"model": "x", "messages": USER + [{"role": "tool", "content": "1", "tool_call_id": "a"}]},
                 {"model": "x", "messages": USER, "n": 2},
                 {"model": "x", "messages": [{"role": "user", "content": [
                     {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]}):
        with pytest.raises(ApiError):
            parse_openai(body, dev())


def test_pictures_of_earlier_turns_stay_in_order():
    pic = Picture(PNG, "image/png")
    spec = RunSpec(model="m", system="s", prompt="Now?", history=[Turn("user", "First", [pic]),
                                                                 Turn("assistant", "A cat")], images=[pic])
    kinds = [b["type"] for b in prompt_blocks(spec)]
    assert kinds == ["text", "image", "text", "image", "text"]
    blocks = prompt_blocks(spec)
    assert "First" in blocks[0]["text"] and "A cat" in blocks[2]["text"] and blocks[4]["text"] == "Now?"
    plain = RunSpec(model="m", system="s", prompt="Q", images=[pic])
    assert [b["type"] for b in prompt_blocks(plain)] == ["image", "text"]  # as before


# --- errors in the real API's shape -------------------------------------------------------------------------------------

async def test_wrong_switched_off_and_forgotten_keys(svc, base, key):
    with pytest.raises(anthropic.AuthenticationError):
        await ant(base, KEY_PREFIX + "X" * 40).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    d = next(d for d in svc.pairings.devices.values() if d.is_key)
    svc.set_device_enabled(d.id, False)
    with pytest.raises(openai.AuthenticationError):
        await oai(base, key).chat.completions.create(model="claude-opus-5-5", messages=USER)
    svc.set_device_enabled(d.id, True)
    await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    svc.forget(d.id)
    with pytest.raises(anthropic.AuthenticationError):
        await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)


async def test_keys_and_tokens_stay_at_their_own_doors(svc, base, key, program):
    with pytest.raises(anthropic.AuthenticationError):  # the local token is not an API key
        await ant(base, svc.token.token).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    _, phone_code = svc.pair("Signal Lab", "Phone")
    with pytest.raises(anthropic.AuthenticationError):  # nor is a phone's code
        await ant(base, phone_code).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    p = Phone(f"http://127.0.0.1:{svc.phone_port}", key)
    try:
        status, body = await p.ask({"model": "claude-opus-5-5", "system": "s", "prompt": "p"})
        assert status == 401 and "/v1/" in body["error"]  # a key works nowhere else
    finally:
        await p.close()
    status, _ = await program.ask({"model": "claude-opus-5-5", "system": "s", "prompt": "p", "app": "x"}, auth=key)
    assert status == 401


async def test_cap_reached_is_429_with_retry_after(svc, base, key):
    svc.pairings.set_cap("my-app", 0)
    with pytest.raises(anthropic.RateLimitError) as e:
        await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    assert int(e.value.response.headers["retry-after"]) > 0
    assert e.value.body["error"]["type"] == "rate_limit_error"


async def test_paused_is_overloaded(svc, base, key):
    svc.scheduler.set_paused(True)
    try:
        with pytest.raises(anthropic.APIStatusError) as e:
            await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
        assert e.value.status_code == 529 and e.value.body["error"]["type"] == "overloaded_error"
        with pytest.raises(openai.APIStatusError) as e2:
            await oai(base, key).chat.completions.create(model="claude-opus-5-5", messages=USER)
        assert e2.value.status_code == 503
    finally:
        svc.scheduler.set_paused(False)


async def test_model_not_allowed_is_403(svc, base, key):
    svc.pairings.set_models("my-app", ["claude-haiku-5-5"])
    with pytest.raises(anthropic.PermissionDeniedError):
        await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)


async def test_failure_whole_and_streamed(svc, base, key, fake):
    async def broken(prompt, options, tools):
        yield result("Something broke", subtype="error_during_execution", is_error=True)

    fake.script = broken
    with pytest.raises(anthropic.InternalServerError):
        await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER)
    with pytest.raises(anthropic.APIStatusError):
        async with ant(base, key).messages.stream(model="claude-opus-5-5", max_tokens=5, messages=USER) as s:
            async for _ in s.text_stream:
                pass


async def test_bad_request_through_the_library(svc, base, key):
    with pytest.raises(anthropic.BadRequestError) as e:
        await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5, messages=USER,
                                             tools=[{"name": "get_time", "input_schema": {"type": "object"}}])
    assert "Tool use" in e.value.body["error"]["message"]


async def test_other_api_parts_are_404(svc, base, key):
    async with aiohttp.ClientSession() as s:
        async with s.post(base + "/v1/messages/batches", json={}, headers={"x-api-key": key,
                                                                           "anthropic-version": "2023-06-01"}) as r:
            assert r.status == 404 and (await r.json())["error"]["type"] == "not_found_error"
        async with s.post(base + "/v1/embeddings", json={}, headers={"Authorization": f"Bearer {key}"}) as r:
            assert r.status == 404 and (await r.json())["error"]["code"] == "not_found"


async def test_browser_pages_cant_use_keys_yet(svc, base, key):
    async with aiohttp.ClientSession() as s:
        async with s.post(base + "/v1/messages", json={"model": "claude-opus-5-5", "max_tokens": 5, "messages": USER},
                          headers={"x-api-key": key, "Origin": "https://app.example.com"}) as r:
            assert r.status == 403 and "browser" in (await r.json())["error"]["message"]


async def test_keepalive_while_waiting(svc, base, key, fake):
    import asyncio
    fake.gate = asyncio.Event()
    async with aiohttp.ClientSession() as s:
        async with s.post(base + "/v1/messages", json={"model": "claude-opus-5-5", "max_tokens": 5, "stream": True,
                                                       "messages": USER},
                          headers={"x-api-key": key, "anthropic-version": "2023-06-01"}) as r:
            seen = []
            async for raw in r.content:
                line = raw.decode().strip()
                if line.startswith("event: "):
                    seen.append(line[7:])
                if seen.count("ping") >= 2:
                    fake.gate.set()
                if line.startswith("event: message_stop"):
                    break
    assert seen[0] == "message_start" and "ping" in seen and seen[-1] == "message_stop"


async def test_background_priority(svc, base, fake):
    _, k = svc.pair_key("Batch App", "claude-haiku-5-5", "background")
    seen = []
    orig = svc.scheduler.submit

    def submit(run):
        seen.append((run.spec.priority, run.is_phone))
        orig(run)

    svc.scheduler.submit = submit
    await ant(base, k).messages.create(model="claude-haiku-5-5", max_tokens=5, messages=USER)
    assert seen == [("background", False)]


async def test_nothing_secret_in_logs(svc, base, key, fake, home):
    await ant(base, key).messages.create(model="claude-opus-5-5", max_tokens=5,
                                         messages=[{"role": "user", "content": "my secret question"}])
    logs = "".join(p.read_text(encoding="utf-8", errors="replace") for p in home.rglob("*.log"))
    assert key not in logs and "secret question" not in logs


# --- the JavaScript libraries (only when Node and the libraries are on this PC) -----------------------------------------

JS = r"""
import Anthropic from '@anthropic-ai/sdk';
import OpenAI from 'openai';
const [base, key] = process.argv.slice(2);
const a = new Anthropic({ apiKey: key, baseURL: base, maxRetries: 0 });
const m = await a.messages.create({ model: 'claude-opus-5-5', max_tokens: 50, messages: [{ role: 'user', content: 'hi' }] });
let streamed = '';
const s = a.messages.stream({ model: 'claude-opus-5-5', max_tokens: 50, messages: [{ role: 'user', content: 'hi' }] });
s.on('text', (t) => { streamed += t; });
await s.finalMessage();
const o = new OpenAI({ apiKey: key, baseURL: base + '/v1', maxRetries: 0 });
const c = await o.chat.completions.create({ model: 'gpt-4o', messages: [{ role: 'user', content: 'hi' }] });
let oStreamed = '';
for await (const ch of await o.chat.completions.create({ model: 'gpt-4o', stream: true, messages: [{ role: 'user', content: 'hi' }] })) {
  oStreamed += ch.choices[0]?.delta?.content ?? '';
}
console.log(JSON.stringify([m.content[0].text, streamed, c.choices[0].message.content, oStreamed]));
"""


async def test_javascript_libraries(svc, base, key):
    import asyncio
    folder = os.environ.get("CLAUDEIN_JS_SDKS")  # a folder with node_modules holding @anthropic-ai/sdk and openai
    if not shutil.which("node") or not folder or not (Path(folder) / "node_modules" / "openai").exists():
        pytest.skip("Node or the JavaScript libraries aren't set up (CLAUDEIN_JS_SDKS)")
    script = Path(folder) / "claudein_check.mjs"
    script.write_text(JS, encoding="utf-8")
    proc = await asyncio.create_subprocess_exec("node", str(script), base, key, cwd=folder,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    assert proc.returncode == 0, err.decode()
    assert json.loads(out.decode().strip().splitlines()[-1]) == ["ready"] * 4


# --- models per key -------------------------------------------------------------------------------------------------------

def test_key_models_stored(tmp_path):
    p = Pairings(tmp_path)
    d, _ = p.pair_key("Picky", "claude-sonnet-5-5", models=["claude-opus-5-5", "claude-haiku-5-5"])
    assert d.models == ["claude-opus-5-5", "claude-haiku-5-5"]
    assert d.default_model == "claude-opus-5-5"  # the default must be one of the key's models
    p.set_key_options(d.id, models=["claude-haiku-5-5"])
    assert d.default_model == "claude-haiku-5-5"
    with pytest.raises(ValueError):
        p.set_key_options(d.id, default_model="claude-opus-5-5")
    p.set_key_options(d.id, models=[])  # back to all models
    p.set_key_options(d.id, default_model="claude-opus-5-5")
    assert Pairings(tmp_path).devices[d.id].models == []


def test_old_keys_have_all_models(tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps({
        "devices": [{"id": "k", "app_id": "a", "app_name": "A", "device": "API key", "code_hash": "x",
                     "created": 1.0, "kind": "key", "default_model": "claude-sonnet-5-5"}], "apps": {}}),
        encoding="utf-8")
    assert Pairings(tmp_path).devices["k"].models == []


def test_pick_model_within_the_key():
    d = dev(default_model="claude-haiku-5-5", models=["claude-haiku-5-5", "claude-sonnet-5-5"])
    assert pick_model("claude-sonnet-5-5", d) == "claude-sonnet-5-5"
    assert pick_model("claude-opus-5-5", d) == "claude-haiku-5-5"  # not allowed for this key: the default answers
    assert apikeys.allowed_models(d, []) == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert apikeys.allowed_models(d, ["claude-sonnet-5-5"]) == ["claude-sonnet-5-5"]
    assert apikeys.allowed_models(dev(), ["claude-opus-5-5"]) == ["claude-opus-5-5"]


async def test_model_list_and_choice_per_key(svc, base, fake):
    _, k = svc.pair_key("Picky", "claude-haiku-5-5", models=["claude-haiku-5-5", "claude-sonnet-5-5"])
    c = oai(base, k)
    assert [m.id async for m in c.models.list()] == ["claude-sonnet-5-5", "claude-haiku-5-5"]
    await c.chat.completions.create(model="claude-opus-5-5", messages=USER)
    assert fake.calls[-1][1].model == "claude-haiku-5-5"
    with pytest.raises(openai.NotFoundError):
        await c.models.retrieve("claude-opus-5-5")
