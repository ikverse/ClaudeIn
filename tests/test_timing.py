"""Timing facts on `done` (feature "timing") and the "Thinking…" notice."""

from __future__ import annotations

import claudein_client as cc

from .conftest import m, rate_limit, result, spec, stream_text


def thinking_start():
    return m({"type": "stream_event", "uuid": "u", "session_id": "s",
              "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}})


async def test_done_carries_timing(svc, phone):
    events = await phone.ask(spec())
    t = events[-1]["timing"]
    assert set(t) == {"queued_ms", "sent_ms", "first_byte_ms", "first_text_ms", "total_ms", "warm"}
    assert t["warm"] is False
    assert t["queued_ms"] == events[-1]["queued_ms"]
    assert 0 <= t["queued_ms"] <= t["sent_ms"] <= t["first_byte_ms"] <= t["first_text_ms"] <= t["total_ms"]


async def test_refusal_has_only_the_times_it_reached(svc, phone):
    svc.scheduler.set_paused(True)
    events = await phone.ask(spec())
    assert events[-1]["error_kind"] == "paused"
    assert set(events[-1]["timing"]) == {"queued_ms", "total_ms"}


async def test_no_text_means_no_first_text_time(svc, phone, fake):
    async def script(prompt, options, tools):
        yield result("", subtype="error_max_turns", is_error=True)

    fake.script = script
    events = await phone.ask(spec())
    assert "first_text_ms" not in events[-1]["timing"] and "first_byte_ms" not in events[-1]["timing"]


async def test_thinking_is_announced_not_passed_on(svc, phone, fake):
    async def script(prompt, options, tools):
        yield m({"type": "stream_event", "uuid": "u", "session_id": "s", "event": {"type": "message_start", "message": {}}})
        yield thinking_start()
        yield m({"type": "stream_event", "uuid": "u", "session_id": "s",
                 "event": {"type": "content_block_delta", "index": 0,
                           "delta": {"type": "thinking_delta", "thinking": "secret thoughts"}}})
        for x in stream_text("ready")[1:]:
            yield x
        yield rate_limit()
        yield result("ready")

    fake.script = script
    events = await phone.ask(spec())
    assert [e["type"] for e in events] == ["run", "working", "text", "done"]
    assert events[1]["what"] == "Thinking…"
    assert "secret thoughts" not in str(events)


async def test_client_result_has_timing(svc):
    r = await cc.ask(app="village", model="claude-opus-5-5", system="s", prompt="Say ready", builtin_tools=[])
    assert r.ok and r.timing["warm"] is False and r.timing["total_ms"] >= r.timing["first_text_ms"]


def test_client_reads_an_older_claudein():
    assert cc.Result.from_done({"ending": "done", "answer": "x"}, []).timing == {}
