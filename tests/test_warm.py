"""Claude Code kept open between questions: a follow-up in the same conversation goes to the one already open."""

from __future__ import annotations

import asyncio
import time

import pytest

from claudein import runner as runner_mod

from .conftest import rate_limit, result, spec, stream_text, until


class Conv:
    def __init__(self, owner: "FakeWarm", options, tools):
        self.owner = owner
        self.options = options
        self.tools = tools
        self.asks: list[str] = []
        self.closed = False

    async def ask(self, prompt):
        self.asks.append(prompt)
        if self.owner.gate is not None:
            await self.owner.gate.wait()
        async for x in self.owner.fake.script(prompt, self.options, self.tools):
            yield x

    async def close(self):
        self.closed = True


class FakeWarm:
    """Stands in for opening a Claude Code that stays open. Each one records the questions it was asked."""

    def __init__(self, fake):
        self.fake = fake
        self.convs: list[Conv] = []
        self.gate: asyncio.Event | None = None

    async def open(self, options, tools):
        c = Conv(self, options, tools)
        self.convs.append(c)
        return c


@pytest.fixture
def warm(svc, fake) -> FakeWarm:
    w = FakeWarm(fake)
    svc.runner.open_fn = w.open
    return w


HI = [{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Hello"}]


def follow_up(prompt: str = "And again", first: str = "Say ready", answer: str = "ready", history=None, **over) -> dict:
    h = list(HI if history is None else history) + [{"role": "user", "text": first}, {"role": "assistant", "text": answer}]
    return spec(prompt=prompt, history=h, **over)


async def test_follow_up_goes_to_the_open_claude_code(svc, phone, warm, fake):
    first = await phone.ask(spec(history=HI))
    assert first[-1]["ending"] == "done" and first[-1]["timing"]["warm"] is False
    second = await phone.ask(follow_up())
    assert second[-1]["ending"] == "done" and second[-1]["answer"] == "ready"
    assert second[-1]["timing"]["warm"] is True
    assert len(warm.convs) == 1 and not fake.calls
    # the first question carries the conversation so far; the follow-up is only the new question
    assert warm.convs[0].asks[0].startswith("Earlier in this conversation:")
    assert warm.convs[0].asks[1] == "And again"


async def test_first_question_with_no_history_can_be_followed_up(svc, phone, warm):
    await phone.ask(spec())
    await phone.ask(follow_up(history=[]))
    assert len(warm.convs) == 1 and warm.convs[0].asks == ["Say ready", "And again"]


async def test_only_the_latest_turns_still_match(svc, phone, warm):
    await phone.ask(spec(history=HI))
    await phone.ask(follow_up())
    # the app now sends just the last two turns
    third = await phone.ask(spec(prompt="Third", history=[{"role": "user", "text": "And again"},
                                                           {"role": "assistant", "text": "ready"}]))
    assert third[-1]["timing"]["warm"] is True and len(warm.convs) == 1


async def test_question_text_may_differ_but_not_the_answer(svc, phone, warm):
    await phone.ask(spec(prompt="[23:10] Say ready"))
    ok = await phone.ask(follow_up(first="Say ready", history=[]))  # the app keeps its question without the time
    assert ok[-1]["timing"]["warm"] is True
    other = await phone.ask(spec(prompt="Third", history=[{"role": "user", "text": "And again"},
                                                           {"role": "assistant", "text": "something else"}]))
    assert other[-1]["timing"]["warm"] is False and len(warm.convs) == 2
    assert warm.convs[1].asks[0].startswith("Earlier in this conversation:")


async def test_spacing_in_the_answer_does_not_matter(svc, phone, warm):
    await phone.ask(spec())
    r = await phone.ask(follow_up(answer="  ready \n", history=[]))
    assert r[-1]["timing"]["warm"] is True


@pytest.mark.parametrize("change", [{"system": "Be long."}, {"model": "claude-haiku-5-5"}, {"builtin_tools": []},
                                    {"max_turns": 3}, {"max_budget_usd": 2},
                                    {"tools": [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]}])
async def test_anything_else_different_starts_afresh(svc, phone, warm, change):
    await phone.ask(spec())
    r = await phone.ask(follow_up(history=[], **change))
    assert r[-1]["ending"] == "done" and r[-1]["timing"]["warm"] is False
    assert len(warm.convs) == 2
    await until(lambda: warm.convs[0].closed)  # the one left behind is closed, not kept beside the new one
    assert len(svc.runner.warm) == 1


async def test_a_new_conversation_starts_afresh(svc, phone, warm):
    await phone.ask(spec(history=HI))
    r = await phone.ask(spec(prompt="Something new"))
    assert r[-1]["timing"]["warm"] is False and len(warm.convs) == 2


async def test_another_device_never_shares(svc, phone, program, warm):
    await phone.ask(spec())
    r = await program.ask(follow_up(history=[], app="village"))
    assert r[-1]["timing"]["warm"] is False and len(warm.convs) == 2
    assert len(svc.runner.warm) == 2  # each keeps its own


@pytest.mark.parametrize("extra", [{"priority": "background"}, {"detach": True},
                                   {"output_schema": {"type": "object", "properties": {}}}])
async def test_jobs_and_shapes_are_not_kept(svc, phone, warm, fake, extra):
    await phone.ask(spec(**extra))
    assert not warm.convs and len(fake.calls) == 1 and not svc.runner.warm


async def test_switched_off_in_settings(svc, phone, warm, fake):
    svc.settings.keep_warm = False
    await phone.ask(spec())
    await phone.ask(follow_up(history=[]))
    assert not warm.convs and len(fake.calls) == 2


async def test_price_is_per_question_and_half_the_ceiling_closes_it(svc, phone, warm, fake):
    totals = iter([0.10, 0.25, 0.60])  # Claude Code counts over all its questions

    async def script(prompt, options, tools):
        for x in stream_text("ready"):
            yield x
        yield result("ready", total_cost_usd=next(totals))

    fake.script = script
    a = await phone.ask(spec())
    b = await phone.ask(follow_up(history=[]))
    c = await phone.ask(follow_up(prompt="Third", first="And again", history=[]))
    assert a[-1]["api_price_usd"] == pytest.approx(0.10)
    assert b[-1]["api_price_usd"] == pytest.approx(0.15)
    assert c[-1]["api_price_usd"] == pytest.approx(0.35) and c[-1]["timing"]["warm"] is True
    # 0.60 of a ceiling of 1 is used: over half, so it is closed and the next question starts afresh
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_closed_after_enough_questions(svc, phone, warm, monkeypatch):
    monkeypatch.setattr(runner_mod, "MAX_WARM_QUESTIONS", 2)
    await phone.ask(spec())
    assert len(svc.runner.warm) == 1
    r = await phone.ask(follow_up(history=[]))
    assert r[-1]["timing"]["warm"] is True
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_closed_when_nobody_comes_back(svc, phone, warm):
    await phone.ask(spec())
    svc.runner.warm[0].used = time.monotonic() - svc.settings.warm_idle_min * 60 - 1
    svc.sweep()
    await until(lambda: warm.convs[0].closed)
    r = await phone.ask(follow_up(history=[]))
    assert r[-1]["timing"]["warm"] is False and len(warm.convs) == 2


async def test_at_most_four_are_kept(svc, warm):
    from .conftest import Phone

    phones = []
    try:
        for i in range(5):
            _, code = svc.pair("Signal Lab", f"Phone {i}")
            phones.append(Phone(f"http://127.0.0.1:{svc.phone_port}", code))
            await phones[-1].ask(spec())
        assert len(svc.runner.warm) == runner_mod.MAX_WARM
        await until(lambda: warm.convs[0].closed)  # the one unused longest went
    finally:
        for p in phones:
            await p.close()


async def test_an_answer_that_was_not_normal_is_not_kept(svc, phone, warm, fake):
    async def script(prompt, options, tools):
        yield result("", subtype="error_max_turns", is_error=True)

    fake.script = script
    r = await phone.ask(spec())
    assert r[-1]["ending"] == "rounds"
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_stopping_a_follow_up_ends_its_claude_code(svc, phone, warm):
    await phone.ask(spec())
    warm.gate = asyncio.Event()

    async def stop(e):
        if e["type"] == "run":
            await until(lambda: len(warm.convs[0].asks) == 2)
            await phone.post(f"/runs/{e['id']}/stop", {})

    r = await phone.ask(follow_up(history=[]), on_event=stop)
    assert r[-1]["ending"] == "stopped"
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_a_follow_up_that_breaks_is_asked_afresh(svc, phone, warm, fake):
    await phone.ask(spec(history=HI))
    plain = fake.script

    async def script(prompt, options, tools):
        if prompt == "And again":  # the open one has gone wrong (say the PC slept)
            raise RuntimeError("connection lost")
        async for x in plain(prompt, options, tools):
            yield x

    fake.script = script
    r = await phone.ask(follow_up())
    assert r[-1]["ending"] == "done" and r[-1]["timing"]["warm"] is False
    assert len(warm.convs) == 2
    assert warm.convs[1].asks[0].startswith("Earlier in this conversation:") and warm.convs[1].asks[0].endswith("And again")


async def test_tool_calls_reach_the_run_that_is_asking(svc, phone, warm, fake):
    tool = {"name": "echo", "description": "d", "input_schema": {"type": "object"}}
    seen = []

    async def script(prompt, options, tools):
        a = await tools["echo"]({"q": prompt[-9:]})
        seen.append(a["content"][0]["text"])
        for x in stream_text("ready"):
            yield x
        yield rate_limit()
        yield result("ready")

    fake.script = script
    first = await phone.ask(spec(tools=[tool]), on_tool=lambda e: {"text": "one"})
    second = await phone.ask(follow_up(history=[], tools=[tool]), on_tool=lambda e: {"text": "two"})
    assert seen == ["one", "two"] and len(warm.convs) == 1
    assert [e["type"] for e in second].count("tool") == 1 and second[-1]["timing"]["warm"] is True
    assert first[-1]["ending"] == "done"


async def test_forgetting_a_device_closes_its_claude_code(svc, phone, warm):
    await phone.ask(spec())
    device = svc.runner.warm[0].device_id
    assert device is not None
    svc.forget(device)
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_signing_out_closes_them(svc, phone, warm):
    await phone.ask(spec())
    await svc.sign_out()
    await until(lambda: warm.convs[0].closed)
    assert not svc.runner.warm


async def test_usage_is_recorded_for_each_question(svc, phone, warm):
    await phone.ask(spec())
    await phone.ask(follow_up(history=[]))
    rows = svc.usage.db.execute("select output, ending from runs").fetchall()
    assert [tuple(r) for r in rows] == [(5, "done"), (5, "done")]
