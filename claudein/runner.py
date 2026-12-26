"""Runs one question through Claude Code, via the Claude Agent SDK, locked down as the Kotlin host does (plan 4.4).

Events and endings are worked out exactly as `ClaudeRunner.execute` in the Kotlin host, so phones see what they see
today. Additions for programs: `error_kind` on the done event, image tool answers, `max_turns`, `builtin_tools`.

The Claude Code it runs is the one the guard (claudecode.py) found and checked. A question the guard refuses, or a run
that stops without an answer, ends cleanly as a failed run; nothing here can take the service down.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from . import runs, winproc
from .claudecode import ClaudeCode, Unavailable, patch_sdk_parser
from .runs import Run, RunSpec

log = logging.getLogger("claudein")

BRIDGE_NAME = "signallab"  # the MCP server name the Kotlin host used, so tool names stay mcp__signallab__<name>

#: The largest single message ClaudeIn reads from Claude Code (the SDK's own limit is 1 MB). Claude Code sends a tool's
#: pictures back twice in one message, so about 390 KB of JPEG in one tool answer was already too much. Same as the
#: server's upload limit.
MAX_MESSAGE_BYTES = 32 * 1024 * 1024

#: query_fn(prompt, options, tools) -> async iterator of SDK messages. Tests pass a fake; tools maps each tool's
#: name to its handler, so a fake can "call" tools the way Claude Code would. [prompt] is text, or (with pictures)
#: an async iterator of one user message.
QueryFn = Callable[[Any, Any, dict[str, Callable[[dict], Awaitable[dict]]]], AsyncIterator[Any]]


def sdk_query(prompt: Any, options: Any, tools: dict) -> AsyncIterator[Any]:
    from claude_agent_sdk import query

    return query(prompt=prompt, options=options)


# --- Claude Code kept open between questions ("warm") --------------------------------------------------------------------
#
# Starting Claude Code and reaching Claude afresh costs about a second on every question. So after an answer the
# Claude Code that gave it stays open for a while, and a follow-up question in the same conversation goes to it: only
# the new question is sent, since it already holds the conversation. Anything that is not clearly a follow-up starts
# afresh, exactly as before.

MAX_WARM = 4  # Claude Codes kept open at most, over all apps
MAX_WARM_QUESTIONS = 30  # then the next question starts afresh (the kept conversation only grows)
#: A kept-open Claude Code counts cost over all its questions, so `max_budget_usd` would shrink with each one. It is
#: closed once half is used: every question has at least half its ceiling left.
WARM_BUDGET_SHARE = 0.5

#: open_fn(options, tools) -> a conversation: `ask(prompt)` gives the SDK messages of one answer, `close()` ends it.
#: Both are only ever called from the one task that opened it (the SDK needs that).
OpenFn = Callable[[Any, dict[str, Callable[[dict], Awaitable[dict]]]], Awaitable[Any]]


class _SdkConversation:
    def __init__(self, client: Any):
        self.client = client

    async def ask(self, prompt: str) -> AsyncIterator[Any]:
        await self.client.query(prompt)
        async for m in self.client.receive_response():
            yield m

    async def close(self) -> None:
        await self.client.disconnect()


async def sdk_open(options: Any, tools: dict) -> _SdkConversation:
    from claude_agent_sdk import ClaudeSDKClient

    client = ClaudeSDKClient(options)
    await client.connect()
    return _SdkConversation(client)


def _norm(text: str) -> str:
    return " ".join(text.split())


class _Warm:
    """One Claude Code kept open, and the conversation it holds."""

    def __init__(self, key: tuple, app_id: str, device_id: str | None, budget: float, workdir: Path):
        self.key = key
        self.app_id = app_id
        self.device_id = device_id
        self.budget = budget
        self.workdir = workdir
        self.job = winproc.Job()
        #: (role, text, exact): the conversation as Claude Code holds it. A question's own text need not match what the
        #: app later sends as history (it may add to its questions); everything else must.
        self.turns: list[tuple[str, str, bool]] = []
        self.asked = 0
        self.cost = 0.0  # Claude Code's running total, at API prices
        self.busy = False
        self.dead = False
        self.used = time.monotonic()
        self.run: Run | None = None  # the question being answered
        self.on_tool: Callable[[], None] | None = None
        self.errors: list[str] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.task: asyncio.Task | None = None

    def continues(self, history: list) -> bool:
        """Is [history] the end of this conversation (apps often send only the latest turns)?"""
        if not history or len(history) > len(self.turns):
            return False
        for theirs, (role, text, exact) in zip(reversed(history), reversed(self.turns)):
            if theirs.role != role or (exact and _norm(theirs.text) != text):
                return False
        return True

    async def ask(self, prompt: str) -> AsyncIterator[Any]:
        out: asyncio.Queue = asyncio.Queue()
        self.inbox.put_nowait((prompt, out))
        while True:
            kind, value = await out.get()
            if kind == "message":
                yield value
            elif kind == "end":
                return
            else:
                raise value


def prompt_text(spec: RunSpec) -> str:
    """The question as Claude Code reads it: the conversation so far, then the question (as ClaudeCode.kt input())."""
    out = []
    if spec.history:
        out.append("Earlier in this conversation:\n\n")
        for t in spec.history:
            out.append(("The owner: " if t.role == "user" else "You: ") + t.text.strip() + "\n\n")
        out.append("The owner now asks:\n")
    out.append(spec.prompt)
    return "".join(out)


def _image_block(p: Any) -> dict:
    """A picture, or a PDF (API keys, phase 10a), as a block of Claude Code's input."""
    kind = "document" if p.mime_type == "application/pdf" else "image"
    return {"type": kind, "source": {"type": "base64", "media_type": p.mime_type, "data": p.data}}


def has_pictures(spec: RunSpec) -> bool:
    return bool(spec.images) or any(t.images for t in spec.history)


def prompt_blocks(spec: RunSpec) -> list[dict]:
    """The question as one message's blocks. Pictures of earlier turns (API keys) come right after their turn's words;
    the question's own pictures come before its words, as always."""
    if not any(t.images for t in spec.history):
        return [_image_block(p) for p in spec.images] + [{"type": "text", "text": prompt_text(spec)}]
    out: list[dict] = []
    words = ["Earlier in this conversation:\n\n"]
    for t in spec.history:
        words.append(("The owner: " if t.role == "user" else "You: ") + t.text.strip() + "\n\n")
        if t.images:
            out.append({"type": "text", "text": "".join(words)})
            out += [_image_block(p) for p in t.images]
            words = ["\n\n"]
    words.append("The owner now asks:\n")
    out.append({"type": "text", "text": "".join(words)})
    out += [_image_block(p) for p in spec.images]
    out.append({"type": "text", "text": spec.prompt})
    return out


def prompt_input(spec: RunSpec) -> str | AsyncIterator[dict]:
    """What Claude Code is given: the text alone, as always, or (with pictures) one message holding the pictures in
    the order given and then the text. Made afresh for each try, so a retry sends the same pictures again."""
    if not has_pictures(spec):
        return prompt_text(spec)
    content = prompt_blocks(spec)

    async def one_message() -> AsyncIterator[dict]:
        # One message, then the end: the SDK closes Claude Code's input once the answer is in.
        yield {"type": "user", "session_id": "", "message": {"role": "user", "content": content},
               "parent_tool_use_id": None}

    return one_message()


SHAPE_FLAG = "--json-schema"
#: Claude Code's own step that hands over a shaped answer; not a tool the app needs to see (only hidden in shaped runs).
SHAPE_TOOL = "StructuredOutput"
NO_SHAPE = "failed: Claude didn't answer in the requested shape."


def reset_time(limits: dict | None) -> str | None:
    """"HH:MM" (PC time) when the plan limit resets, from Claude Code's rate-limit info."""
    if not limits:
        return None
    at = limits.get("resetsAt")
    if not isinstance(at, (int, float)):
        return None
    return time.strftime("%H:%M", time.localtime(at))


@dataclass
class _Attempt:
    done: dict
    got_result: bool  # Claude Code finished in its own words (even if the words were an error)
    touched: bool  # something already reached the caller (text or a tool call), so a retry could repeat it
    signed_out: bool


class Runner:
    def __init__(self, query_fn: QueryFn | None = None, work_root: Path | None = None,
                 claude: ClaudeCode | None = None, open_fn: OpenFn | None = None, settings: Any = None):
        self.query_fn = query_fn or sdk_query
        #: How a Claude Code is opened to be kept warm. With a fake query_fn and no fake of this, nothing is kept.
        self.open_fn = open_fn if (open_fn is not None or query_fn is not None) else sdk_open
        self.settings = settings
        self.warm: list[_Warm] = []
        self._closing: set[asyncio.Task] = set()  # the tasks of ones being closed, until they have gone
        self.work_root = work_root
        self.claude = claude
        self.last_limits: dict | None = None  # Claude Code's latest rate-limit info, for the tray and usage
        if query_fn is None:
            winproc.patch_sdk()
            patch_sdk_parser()

    @property
    def signed_in(self) -> bool | None:
        return self.claude.signed_in if self.claude is not None else None

    def build(self, run: Run, workdir: Path, stderr: Callable[[str], None], path: Path | None = None,
              on_tool: Callable[[], None] | None = None, current: Callable[[], Run | None] | None = None):
        """The SDK options and the tool handlers for [run]. A Claude Code kept open answers several runs in turn:
        [current] then says which one a tool call belongs to."""
        from claude_agent_sdk import ClaudeAgentOptions, SdkMcpTool, create_sdk_mcp_server

        spec = run.spec
        handlers: dict[str, Callable[[dict], Awaitable[dict]]] = {}
        sdk_tools = []
        for t in spec.tools:
            async def handler(args: dict, _name: str = t.name) -> dict:
                if on_tool is not None:
                    on_tool()
                asker = current() if current is not None else run
                if asker is None:
                    return {"content": [{"type": "text", "text": "The run has ended."}], "is_error": True}
                return await asker.call_tool(_name, args)

            handlers[t.name] = handler
            sdk_tools.append(SdkMcpTool(name=t.name, description=t.description, input_schema=t.input_schema,
                                        handler=handler))
        mcp = {BRIDGE_NAME: create_sdk_mcp_server(BRIDGE_NAME, "1", sdk_tools)} if sdk_tools else {}
        system_file = workdir / "system.txt"
        system_file.write_text(spec.system, encoding="utf-8")
        # Flags this Claude Code no longer has are left out (the lock-down ones are required, so the guard has already
        # refused the run if one is gone).
        gone = self.claude.missing_optional() if self.claude is not None else set()
        extra: dict[str, str | None] = {"restricted": None}
        if "--no-session-persistence" not in gone:
            extra["no-session-persistence"] = None
        options = ClaudeAgentOptions(
            model=spec.model,
            system_prompt={"type": "file", "path": str(system_file)},
            tools=list(spec.builtin_tools),
            allowed_tools=list(spec.builtin_tools) + [f"mcp__{BRIDGE_NAME}__{t.name}" for t in spec.tools],
            mcp_servers=mcp,
            strict_mcp_config=True,
            permission_mode="dontAsk",
            setting_sources=[],
            max_budget_usd=None if "--max-budget-usd" in gone else spec.max_budget_usd,
            max_turns=spec.max_turns,
            include_partial_messages="--include-partial-messages" not in gone,
            output_format=({"type": "json_schema", "schema": spec.output_schema}
                           if spec.output_schema is not None else None),
            cwd=str(workdir),
            env=self.claude.env() if self.claude is not None else {"ANTHROPIC_API_KEY": ""},
            extra_args=extra,
            stderr=stderr,
            max_buffer_size=MAX_MESSAGE_BYTES,
            cli_path=str(path) if path is not None else None,
        )
        return options, handlers

    async def execute(self, run: Run) -> dict:
        """Runs [run] to its end; emits its events and returns its done event (not yet sent).

        If Claude Code stops without an answer before anything reached the caller, it is asked once more: that is what
        a hiccup, or an update that changed something, looks like. Never raises Claude Code's problems.
        """
        attempt: _Attempt | None = None
        for tries in (1, 2):
            path: Path | None = None
            if self.claude is not None:
                try:
                    path = await self.claude.ready()
                except Unavailable as e:
                    return runs.done("failed: " + e.message, error_kind="unavailable")
                if run.spec.output_schema is not None and SHAPE_FLAG in self.claude.missing_optional():
                    return runs.done("failed: The Claude Code on the PC is too old to answer in a set shape. Update "
                                     "Claude Code on the PC.", error_kind="unavailable")
            attempt = await self._attempt(run, path)
            if attempt.got_result or attempt.touched or attempt.signed_out or run.closed or tries == 2:
                break
            log.info("Claude Code stopped without an answer; trying once more")
        assert attempt is not None
        if self.claude is not None:
            self.claude.note_run(attempt.got_result or attempt.signed_out)
            if attempt.signed_out:
                self.claude.note_signed_out()
            elif attempt.done.get("ending") in ("done", "cut short", "declined", "rounds"):
                self.claude.note_signed_in()
        return attempt.done

    async def _attempt(self, run: Run, path: Path | None) -> _Attempt:
        from claude_agent_sdk import (AssistantMessage, CLINotFoundError, RateLimitEvent, ResultMessage,
                                      ServerToolUseBlock, StreamEvent, SystemMessage, TextBlock, ToolUseBlock)

        errors: list[str] = []

        def stderr(line: str) -> None:
            errors.append(line)
            del errors[:-40]

        touched = False

        def tool_called() -> None:
            nonlocal touched
            touched = True

        want_shape = run.spec.output_schema is not None
        sess: _Warm | None = None  # the kept-open Claude Code answering this run, if any
        workdir: Path | None = None
        job: winproc.Job | None = None
        token = None
        clean = False  # Claude Code's messages were read to their end
        cost_before = 0.0
        texts: list[str] = []
        messages = 0
        result: Any = None
        limits: dict | None = None
        refused = cut_short = False
        crash: BaseException | None = None
        try:
            run.timing.pop("first_byte_ms", None)  # a second try starts the clock again
            run.timing["warm"] = False
            if self._may_keep(run):
                key = self._warm_key(run, path)
                sess = self._find_warm(run, key)
                if sess is not None:
                    run.timing["warm"] = True
                    question = run.spec.prompt  # it already holds the conversation
                else:
                    sess = self._open_warm(run, key, path)
                    question = prompt_text(run.spec)
                sess.busy, sess.run, sess.on_tool = True, run, tool_called
                del sess.errors[:]
                errors = sess.errors
                cost_before = sess.cost
                stream = sess.ask(question)
            else:
                workdir = Path(tempfile.mkdtemp(prefix="claudein-", dir=self.work_root))
                job = winproc.Job()
                token = winproc.current_job.set(job)
                options, handlers = self.build(run, workdir, stderr, path, tool_called)
                stream = self.query_fn(prompt_input(run.spec), options, handlers)
            run.timing["sent_ms"] = int((time.monotonic() - run.asked_mono) * 1000)
            try:
                async with contextlib.aclosing(stream) as messages_in:
                    async for m in messages_in:
                        # Real activity only: a "ping" says the connection is up, and a system message can be a
                        # retry that gets nowhere.
                        if not (isinstance(m, SystemMessage)
                                or (isinstance(m, StreamEvent) and (m.event or {}).get("type") == "ping")):
                            run.touch()
                        if isinstance(m, StreamEvent):
                            e = m.event or {}
                            et = e.get("type")
                            if et == "message_start":
                                run.mark("first_byte_ms")
                                if messages > 0:
                                    run.emit(runs.text("\n\n"))
                                messages += 1
                            elif et == "content_block_delta":
                                d = e.get("delta") or {}
                                if d.get("type") == "text_delta":
                                    t = d.get("text") or ""
                                    if t:
                                        touched = True
                                        run.mark("first_text_ms")
                                    run.emit(runs.text(t))
                            elif et == "content_block_start":
                                b = e.get("content_block") or {}
                                if b.get("type") in ("tool_use", "server_tool_use"):
                                    w = runs.working_for_tool(b.get("name") or "")
                                    if w:
                                        run.emit(w)
                                elif b.get("type") in ("thinking", "redacted_thinking"):
                                    # Claude's thinking is never passed on, so say why nothing is arriving
                                    run.emit(runs.working(runs.THINKING))
                        elif isinstance(m, AssistantMessage):
                            if m.stop_reason == "refusal":
                                refused = True
                            elif m.stop_reason == "max_tokens":
                                cut_short = True
                            said = []
                            for b in m.content:
                                if isinstance(b, TextBlock):
                                    said.append(b.text)
                                elif (isinstance(b, (ToolUseBlock, ServerToolUseBlock)) and not b.name.startswith("mcp__")
                                      and not (want_shape and b.name == SHAPE_TOOL)):
                                    touched = True
                                    run.emit({"type": "server_tool", "name": b.name,
                                              "input": json.dumps(b.input or {}, separators=(",", ":"))})
                            s = "".join(said).strip()
                            if s:
                                texts.append(s)
                        elif isinstance(m, RateLimitEvent):
                            limits = m.rate_limit_info.raw or None
                        elif isinstance(m, ResultMessage):
                            result = m
                clean = True
            except CLINotFoundError as e:
                crash = e
            except Exception as e:  # Claude Code may exit with an error after its result; the result wins
                if result is None:
                    crash = e
        finally:
            if sess is not None:
                sess.run = sess.on_tool = None
                if not clean:  # stopped, timed out or broken half-way: what it holds can't be trusted any more
                    self._drop_warm(sess, at_once=True)
            else:
                if token is not None:
                    winproc.current_job.reset(token)
                if job is not None:
                    job.close()
                if workdir is not None:
                    shutil.rmtree(workdir, ignore_errors=True)

        if limits:
            self.last_limits = limits
        done, signed_out = self._ending(result, texts, refused, cut_short, limits, crash, errors, want_shape,
                                        cost_before)
        if sess is not None and not sess.dead:
            self._after_warm(sess, run, result, done)
        return _Attempt(done, result is not None, touched, signed_out)

    # --- keeping Claude Code open ----------------------------------------------------------------------------------------

    @property
    def keep_warm(self) -> bool:
        return self.open_fn is not None and (self.settings is None or bool(self.settings.keep_warm))

    @property
    def warm_idle_s(self) -> float:
        return (self.settings.warm_idle_min if self.settings is not None else 10) * 60

    def _may_keep(self, run: Run) -> bool:
        """Plain questions a person is waiting for. Pictures, set shapes and long or background jobs start afresh."""
        spec = run.spec
        return (self.keep_warm and not has_pictures(spec) and spec.output_schema is None and not spec.detach
                and spec.priority == "interactive")

    def _warm_key(self, run: Run, path: Path | None) -> tuple:
        """Everything a kept-open Claude Code was started with: a follow-up must ask for exactly the same."""
        spec = run.spec
        tools = json.dumps([[t.name, t.description, t.input_schema] for t in spec.tools], sort_keys=True)
        env = tuple(sorted(self.claude.env().items())) if self.claude is not None else ()
        return (run.app_id, run.device_id, spec.model, spec.system, tools, tuple(spec.builtin_tools), spec.max_turns,
                spec.max_budget_usd, str(path), env)

    def _find_warm(self, run: Run, key: tuple) -> _Warm | None:
        self.sweep()
        for sess in self.warm:
            if not sess.busy and sess.key == key and sess.continues(run.spec.history):
                return sess
        return None

    def _open_warm(self, run: Run, key: tuple, path: Path | None) -> _Warm:
        # One per app and device: its earlier conversation, if still open, has been left behind.
        for old in [w for w in self.warm if not w.busy and (w.app_id, w.device_id) == (run.app_id, run.device_id)]:
            self._drop_warm(old)
        workdir = Path(tempfile.mkdtemp(prefix="claudein-", dir=self.work_root))
        sess = _Warm(key, run.app_id, run.device_id, run.spec.max_budget_usd, workdir)

        def stderr(line: str) -> None:
            sess.errors.append(line)
            del sess.errors[:-40]

        def tool_called() -> None:
            if sess.on_tool is not None:
                sess.on_tool()

        options, handlers = self.build(run, workdir, stderr, path, tool_called, lambda: sess.run)
        sess.task = asyncio.create_task(self._serve_warm(sess, options, handlers))
        self.warm.append(sess)
        return sess

    async def _serve_warm(self, sess: _Warm, options: Any, handlers: dict) -> None:
        """The one task that talks to a kept-open Claude Code: opens it at the first question, answers each in turn."""
        winproc.current_job.set(sess.job)  # this task's own context: its Claude Code joins this job
        conv = None
        try:
            while True:
                prompt, out = await sess.inbox.get()
                try:
                    if conv is None:
                        conv = await self.open_fn(options, handlers)
                    async with contextlib.aclosing(conv.ask(prompt)) as messages:
                        async for m in messages:
                            out.put_nowait(("message", m))
                    out.put_nowait(("end", None))
                except Exception as e:
                    out.put_nowait(("error", e))
                    return
        finally:
            if conv is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(conv.close(), 5)
            sess.job.close()
            shutil.rmtree(sess.workdir, ignore_errors=True)

    def _after_warm(self, sess: _Warm, run: Run, result: Any, done: dict) -> None:
        """Keeps the Claude Code open for a follow-up if its answer was a normal one; closes it otherwise."""
        spec = run.spec
        total = getattr(result, "total_cost_usd", None) if result is not None else None
        if isinstance(total, (int, float)) and total == total:
            sess.cost = max(sess.cost, float(total))
        answer = _norm(str(done.get("answer") or ""))
        sess.asked += 1
        if (done.get("ending") != "done" or run.closed or not answer or not self.keep_warm
                or sess.asked >= MAX_WARM_QUESTIONS or sess.cost > sess.budget * WARM_BUDGET_SHARE):
            self._drop_warm(sess)
            return
        if sess.asked == 1:
            sess.turns = [(t.role, _norm(t.text), True) for t in spec.history]
        sess.turns += [("user", _norm(spec.prompt), False), ("assistant", answer, True)]
        sess.busy = False
        sess.used = time.monotonic()
        idle = sorted((w for w in self.warm if not w.busy), key=lambda w: w.used)
        for old in idle[:max(0, len(self.warm) - MAX_WARM)]:
            self._drop_warm(old)

    def _drop_warm(self, sess: _Warm, at_once: bool = False) -> None:
        """Ends a kept-open Claude Code with everything it started: an idle one is closed properly by its own task
        (which then ends whatever is left); one in the middle of an answer is ended [at_once]."""
        if sess.dead:
            return
        sess.dead = True
        if sess in self.warm:
            self.warm.remove(sess)
        if at_once or sess.task is None:
            sess.job.close()
            shutil.rmtree(sess.workdir, ignore_errors=True)
        if sess.task is not None:
            sess.task.cancel()
            self._closing.add(sess.task)
            sess.task.add_done_callback(self._closing.discard)

    def sweep(self) -> None:
        """Closes the ones nobody has come back to."""
        now = time.monotonic()
        for sess in [w for w in self.warm if not w.busy and (now - w.used >= self.warm_idle_s or not self.keep_warm)]:
            self._drop_warm(sess)

    def drop_warm(self, device_id: str | None = None, everything: bool = False) -> None:
        """Closes the idle ones of a device (forgotten or switched off), or all of them (sign-out)."""
        for sess in [w for w in self.warm if not w.busy and (everything or w.device_id == device_id)]:
            self._drop_warm(sess)

    async def shutdown(self) -> None:
        """Closes every kept-open Claude Code and waits until they have gone."""
        for sess in list(self.warm):
            self._drop_warm(sess, at_once=sess.busy)
        if self._closing:
            await asyncio.wait(list(self._closing), timeout=10)

    def _ending(self, r: Any, texts: list[str], refused: bool, cut_short: bool, limits: dict | None,
                crash: BaseException | None, errors: list[str], want_shape: bool = False,
                cost_before: float = 0.0) -> tuple[dict, bool]:
        """(the done event, whether Claude Code said it is signed out). [cost_before] is what a kept-open Claude Code
        had already counted before this question: its total is over all its questions."""
        from claude_agent_sdk import CLIJSONDecodeError, CLINotFoundError

        answer = "\n\n".join(texts) or ((r.result or "") if r is not None else "")
        usage = getattr(r, "usage", None) if r is not None else None
        cost = getattr(r, "total_cost_usd", None) if r is not None else None
        if cost_before and isinstance(cost, (int, float)):
            cost = max(0.0, cost - cost_before)
        turns = getattr(r, "num_turns", 0) if r is not None else 0
        kind: str | None = None
        signed_out = False

        if r is None:
            if isinstance(crash, CLINotFoundError):
                ending = ("failed: Claude Code could not be started. Open ClaudeIn on the PC, go to Claude, and "
                          "press Check again.")
                kind = "unavailable"
            else:
                tail = " ".join(x.strip() for x in errors[-3:] if x.strip())[-600:]
                if not tail and crash is not None:
                    tail = _crash_reason(crash, CLIJSONDecodeError)
                ending = f"failed: Claude Code stopped without an answer. {tail}".strip()
                signed_out = _signed_out(tail)
                kind = "unavailable" if signed_out else "service"
            return runs.done(ending, answer, None, None, 0, limits, kind), signed_out

        subtype = r.subtype or ""
        text = (r.result or "").strip()
        status = r.api_error_status
        if refused or r.stop_reason == "refusal":
            ending = "declined"
        elif subtype in ("error_max_budget_usd", "error_max_turns"):
            ending, kind = "rounds", "limit"
        elif want_shape and subtype == "error_max_structured_output_retries":
            ending, kind = NO_SHAPE, "format"
        elif r.is_error or subtype != "success":
            plan_hit = (status == 429 or (limits or {}).get("status") == "rejected"
                        or "usage limit" in text.lower() or "limit reached" in text.lower())
            if plan_hit:
                kind = "rate_limited"
                at = reset_time(limits)
                ending = (f"failed: Claude plan limit reached; it resets at {at}." if at
                          else "failed: " + (text or subtype)[:300])
            else:
                if _signed_out(text):
                    kind = "unavailable"
                    signed_out = True
                elif status is None or status >= 500 or "overloaded" in text.lower():
                    kind = "service"
                ending = "failed: " + (text or subtype)[:300]
        elif cut_short or r.stop_reason == "max_tokens":
            ending = "cut short"
        elif want_shape and getattr(r, "structured_output", None) is None:
            ending, kind = NO_SHAPE, "format"
        else:
            ending = "done"
        shaped = getattr(r, "structured_output", None) if want_shape and ending == "done" else None
        return runs.done(ending, answer, usage, cost, turns or 0, limits, kind, shaped), signed_out


def _crash_reason(crash: BaseException, json_error: type) -> str:
    """One short line on why the run stopped, for when Claude Code itself said nothing."""
    if isinstance(crash, json_error):
        # Its text quotes the start of Claude Code's message, which may hold tool data: never pass that on.
        if "exceeded maximum buffer size" in str(crash):
            return (f"(A message from Claude Code was larger than ClaudeIn's limit of "
                    f"{MAX_MESSAGE_BYTES // (1024 * 1024)} MB.)")
        return "(ClaudeIn could not read a message from Claude Code.)"
    msg = " ".join(str(crash).split())[:200]
    return f"({type(crash).__name__}: {msg})" if msg else f"({type(crash).__name__})"


def _signed_out(text: str) -> bool:
    t = text.lower()
    return "/login" in t or "not logged in" in t or "invalid api key" in t or "please log in" in t
