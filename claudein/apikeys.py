"""API keys (phase 10a, plan 4.13): a door on the program port that speaks the Anthropic and OpenAI API.

Apps without ClaudeIn support are given a ClaudeIn API key and the address http://127.0.0.1:8791. Their requests are
turned into ordinary ClaudeIn runs (the same queue, caps, usage and lock-down as every other app), and the answers are
turned back into what the real API sends, as a stream of events or as one whole answer.

What can't match: temperature-type settings (ignored), the pause before the first word, batches, file uploads and
caching, and a conversation that ends with the assistant's own words. Tool use is phase 10b; browser apps, Docker,
thinking and picture links are phase 10c.

Nothing here logs or keeps keys, prompts, pictures or answers.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Callable

from aiohttp import web

from . import runs
from .pairing import Device
from .runs import BadRequest, Picture, Run, RunSpec, Turn

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger("claudein")

#: The models /v1/models lists, newest first. Other Claude names an app sends become the key's default model.
KNOWN_MODELS = [
    ("claude-fable-5-2", "Claude Fable 5.2"),
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
]
_KNOWN_IDS = {m for m, _ in KNOWN_MODELS}
_ALIASES = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5",
            "haiku": "claude-haiku-5-5"}
MODELS_CREATED_AT = "2026-01-01T00:00:00Z"

#: Used when the app sends no system prompt (Claude Code always needs one; it replaces Claude Code's own).
DEFAULT_SYSTEM = "You are Claude, a helpful AI assistant made by Anthropic."
CHARS_PER_TOKEN = 4  # a rough count, for max_tokens while the answer arrives and for count_tokens
TOKENS_PER_PICTURE = 1600
MAX_PICTURES = 100  # over the whole conversation, as the real API
MAX_PDF_BYTES = 32 * 1024 * 1024
TOOLS_LATER = ("Tool use isn't available through ClaudeIn API keys yet. Use the app without tools (or functions) for "
               "now.")
WEB_LINKS_LATER = "Pictures and documents given as web links aren't available through ClaudeIn yet; send them as base64."

API_PATHS = ("/v1/", "/messages", "/chat/completions", "/models")

#: Set on the door for the owner's other devices (phase 10d): only keys switched on for it work there.
REMOTE_DOOR = web.AppKey("remote_door", bool)

#: Added to the system prompt when an app asks for JSON without a shape (OpenAI's json_object).
JSON_ONLY = "Answer with one JSON object only: no words before or after it, and no code fences."


def is_api_path(path: str) -> bool:
    return path.startswith(API_PATHS)


# --- errors ------------------------------------------------------------------------------------------------------------

class ApiError(Exception):
    """An error in the real API's shape: [kind] is Anthropic's error type."""

    def __init__(self, status: int, kind: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.retry_after = retry_after


_OPENAI_CODES = {"authentication_error": "invalid_api_key", "rate_limit_error": "rate_limit_exceeded",
                 "not_found_error": "not_found", "permission_error": "permission_denied",
                 "overloaded_error": "service_unavailable"}
_OPENAI_TYPES = {"overloaded_error": "server_error", "api_error": "server_error"}


def request_id() -> str:
    return "req_" + secrets.token_hex(12)


def error_body(e: ApiError, openai: bool) -> dict:
    if openai:
        return {"error": {"message": e.message, "type": _OPENAI_TYPES.get(e.kind, e.kind), "param": None,
                          "code": _OPENAI_CODES.get(e.kind)}}
    return {"type": "error", "error": {"type": e.kind, "message": e.message}}


def error_response(e: ApiError, openai: bool) -> web.Response:
    status = 503 if openai and e.status == 529 else e.status
    headers = {"request-id": request_id()}
    if e.retry_after is not None:
        headers["retry-after"] = str(max(1, e.retry_after))
    return web.json_response(error_body(e, openai), status=status, headers=headers,
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


def bad(message: str) -> ApiError:
    return ApiError(400, "invalid_request_error", message)


def seconds_to_midnight(now: float | None = None) -> int:
    t = time.localtime(now if now is not None else time.time())
    return (23 - t.tm_hour) * 3600 + (59 - t.tm_min) * 60 + (60 - t.tm_sec)


def failure(done: dict, limits: dict | None) -> ApiError:
    """The API error for a run that ended without an answer."""
    ending = str(done.get("ending") or "")
    text = ending[len("failed: "):] if ending.startswith("failed: ") else ending
    kind = done.get("error_kind")
    if kind == "cap":
        return ApiError(429, "rate_limit_error", text, seconds_to_midnight())
    if kind == "rate_limited":
        at = (limits or {}).get("resetsAt")
        wait = int(at - time.time()) if isinstance(at, (int, float)) else 60
        return ApiError(429, "rate_limit_error", text, max(1, wait))
    if kind == "not_allowed":
        return ApiError(403, "permission_error", text)
    if kind in ("unavailable", "paused"):
        return ApiError(529, "overloaded_error", text, 30)
    return ApiError(500, "api_error", text or "Claude Code stopped without an answer.")


# --- models --------------------------------------------------------------------------------------------------------------

def pick_model(asked: Any, dev: Device) -> str:
    """The model to use: a Claude name ClaudeIn knows as sent; anything else (old names, gpt-…), and a model the key
    may not use, the key's default."""
    default = dev.default_model or "claude-sonnet-5-5"
    if not isinstance(asked, str):
        return default
    m = asked.strip().lower()
    m = _ALIASES.get(m, m)
    m = re.sub(r"-(\d{8}|latest)$", "", m)
    if m not in _KNOWN_IDS or (dev.models and m not in dev.models):
        return default
    return m


def allowed_models(dev: Device, app_models: list[str]) -> list[str]:
    """What a key may use: its own list and the app's "Allowed models", each when set (empty = no limit)."""
    if dev.models and app_models:
        return [m for m in dev.models if m in app_models] or ["(none)"]
    return list(dev.models or app_models)


def model_list(allowed: list[str]) -> dict:
    """/v1/models, in a shape both Anthropic's and OpenAI's libraries read."""
    data = [{"type": "model", "id": mid, "display_name": name, "created_at": MODELS_CREATED_AT,
             "object": "model", "created": 1767225600, "owned_by": "anthropic"}
            for mid, name in KNOWN_MODELS if not allowed or mid in allowed]
    return {"object": "list", "data": data, "has_more": False,
            "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None}


# --- reading requests ----------------------------------------------------------------------------------------------------

def _picture(mime: str, data: str, where: str) -> Picture:
    try:
        return runs._pictures([{"data": data, "mime_type": mime}])[0]
    except BadRequest as e:
        msg = str(e).replace("Picture 1: the", "The").replace("Picture 1", "The picture")
        raise bad(f"{where}: {msg}") from None


def _pdf(data: str, where: str) -> Picture:
    data = re.sub(r"\s+", "", data)
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise bad(f"{where}: the PDF is not valid base64.") from None
    if not raw.startswith(b"%PDF-"):
        raise bad(f"{where}: that is not a PDF.")
    if len(raw) > MAX_PDF_BYTES:
        raise bad(f"{where}: the PDF is larger than 32 MB.")
    return Picture(data, "application/pdf")


def _system_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts = []
        for b in v:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif isinstance(b, str):
                parts.append(b)
            else:
                raise bad("system: each part must be a text block.")
        return "\n\n".join(parts)
    raise bad("system must be text or a list of text blocks.")


def _stops(v: Any, most: int) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
        raise bad("Stop sequences must be text.")
    v = [s for s in v if s]
    if len(v) > most:
        raise bad(f"At most {most} stop sequences.")
    return v


def _max_tokens(v: Any, name: str) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise bad(f"{name} must be a whole number of 1 or more.")
    return v


class _Conversation:
    """Turns as the app sent them, made into ClaudeIn's history and question."""

    def __init__(self):
        self.turns: list[tuple[str, list[str], list[Picture]]] = []
        self.pictures = 0

    def add(self, role: str, texts: list[str], pictures: list[Picture]) -> None:
        self.pictures += len(pictures)
        if self.pictures > MAX_PICTURES:
            raise bad(f"Too many pictures: at most {MAX_PICTURES}.")
        if self.turns and self.turns[-1][0] == role:  # two turns in a row from one side are one turn
            self.turns[-1][1].extend(texts)
            self.turns[-1][2].extend(pictures)
        else:
            self.turns.append((role, list(texts), list(pictures)))

    def spec(self, model: str, system: str, builtin: list[str], stops: list[str], max_tokens: int | None,
             priority: str) -> RunSpec:
        if not self.turns:
            raise bad("messages: at least one message is needed.")
        role, texts, pictures = self.turns[-1]
        if role != "user":
            raise bad("The last message must be from the user. ClaudeIn can't continue an answer the app has "
                      "started.")
        history = [Turn(r, "\n\n".join(t), list(p)) for r, t, p in self.turns[:-1]]
        prompt = "\n\n".join(texts)
        if not prompt.strip():
            prompt = "(See the pictures above.)" if pictures else "(No words.)"
        return RunSpec(model=model, system=system or DEFAULT_SYSTEM, prompt=prompt, history=history,
                       builtin_tools=builtin, max_budget_usd=5.0, images=[p for p in pictures],
                       priority=priority, stop_sequences=stops, max_tokens=max_tokens)


def _no_tools(blocks_have_tools: bool) -> None:
    if blocks_have_tools:
        raise bad(TOOLS_LATER)


def parse_anthropic(o: Any, dev: Device) -> tuple[RunSpec, bool]:
    """A /v1/messages request: (the run, whether to stream)."""
    if not isinstance(o, dict):
        raise bad("The request is not a JSON object.")
    if not isinstance(o.get("model"), str) or not o["model"].strip():
        raise bad("model: Field required")
    msgs = o.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise bad("messages: Field required")
    builtin: list[str] = []
    for t in o.get("tools") or []:
        kind = str(t.get("type") or "") if isinstance(t, dict) else ""
        if kind.startswith("web_search"):
            builtin.append("WebSearch")
        elif kind.startswith("web_fetch"):
            builtin.append("WebFetch")
        else:
            raise bad(TOOLS_LATER)
    conv = _Conversation()
    for i, msg in enumerate(msgs):
        where = f"messages.{i}"
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            raise bad(f"{where}: role must be user or assistant.")
        content = msg.get("content")
        texts: list[str] = []
        pictures: list[Picture] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for j, b in enumerate(content):
                w = f"{where}.content.{j}"
                kind = b.get("type") if isinstance(b, dict) else None
                if kind == "text" and isinstance(b.get("text"), str):
                    texts.append(b["text"])
                elif kind in ("image", "document"):
                    src = b.get("source") if isinstance(b.get("source"), dict) else {}
                    st = src.get("type")
                    if st == "url" or st == "file":
                        raise bad(WEB_LINKS_LATER)
                    if kind == "document" and st == "text" and isinstance(src.get("data"), str):
                        texts.append(src["data"])
                    elif st == "base64" and isinstance(src.get("data"), str):
                        mime = str(src.get("media_type") or "")
                        if kind == "document":
                            if mime != "application/pdf":
                                raise bad(f"{w}: only PDF documents can be sent.")
                            pictures.append(_pdf(src["data"], w))
                        else:
                            pictures.append(_picture(mime, src["data"], w))
                    else:
                        raise bad(f"{w}: the {kind} needs a base64 source.")
                elif kind in ("tool_use", "tool_result", "server_tool_use", "web_search_tool_result"):
                    _no_tools(kind in ("tool_use", "tool_result"))
                elif kind in ("thinking", "redacted_thinking"):
                    continue  # earlier thinking an app sends back: Claude doesn't need it again
                else:
                    raise bad(f"{w}: unknown content type {kind!r}.")
        else:
            raise bad(f"{where}: content must be text or a list of blocks.")
        conv.add(msg["role"], texts, pictures)
    spec = conv.spec(pick_model(o.get("model"), dev), _system_text(o.get("system")), builtin,
                     _stops(o.get("stop_sequences"), 8), _max_tokens(o.get("max_tokens"), "max_tokens"),
                     dev.priority)
    return spec, bool(o.get("stream"))


def _data_url(url: str, where: str) -> Picture:
    m = re.fullmatch(r"data:([\w./+-]+);base64,(.*)", url, re.S)
    if not m:
        raise bad(WEB_LINKS_LATER)
    mime, data = m.group(1).lower(), m.group(2)
    if mime == "application/pdf":
        return _pdf(data, where)
    return _picture(mime, data, where)


def parse_openai(o: Any, dev: Device) -> tuple[RunSpec, bool, bool]:
    """A /v1/chat/completions request: (the run, whether to stream, whether to send usage at the end of a stream)."""
    if not isinstance(o, dict):
        raise bad("The request is not a JSON object.")
    if not isinstance(o.get("model"), str) or not o["model"].strip():
        raise bad("you must provide a model parameter")
    msgs = o.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise bad("messages: at least one message is needed.")
    if o.get("tools") or o.get("functions"):
        raise bad(TOOLS_LATER)
    n = o.get("n", 1)
    if n not in (None, 1):
        raise bad("n: ClaudeIn gives one answer per request.")
    system: list[str] = []
    conv = _Conversation()
    for i, msg in enumerate(msgs):
        where = f"messages[{i}]"
        role = msg.get("role") if isinstance(msg, dict) else None
        if role in ("tool", "function") or (role == "assistant" and (msg.get("tool_calls") or msg.get("function_call"))):
            raise bad(TOOLS_LATER)
        if role not in ("system", "developer", "user", "assistant"):
            raise bad(f"{where}: role must be system, developer, user or assistant.")
        content = msg.get("content")
        texts: list[str] = []
        pictures: list[Picture] = []
        if content is None:
            pass
        elif isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for j, b in enumerate(content):
                w = f"{where}.content[{j}]"
                kind = b.get("type") if isinstance(b, dict) else None
                if kind == "text" and isinstance(b.get("text"), str):
                    texts.append(b["text"])
                elif kind == "image_url":
                    iu = b.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else iu
                    if not isinstance(url, str):
                        raise bad(f"{w}: image_url needs a url.")
                    pictures.append(_data_url(url, w))
                elif kind == "file":
                    f = b.get("file") if isinstance(b.get("file"), dict) else {}
                    if not isinstance(f.get("file_data"), str):
                        raise bad(WEB_LINKS_LATER)
                    pictures.append(_data_url(f["file_data"], w))
                else:
                    raise bad(f"{w}: unknown content type {kind!r}.")
        else:
            raise bad(f"{where}: content must be text or a list of parts.")
        if role in ("system", "developer"):
            if pictures:
                raise bad(f"{where}: a system message can only hold words.")
            system.extend(texts)
        else:
            conv.add(role, texts, pictures)
    mt = o.get("max_completion_tokens")
    mt = _max_tokens(mt, "max_completion_tokens") if mt is not None else _max_tokens(o.get("max_tokens"), "max_tokens")
    spec = conv.spec(pick_model(o.get("model"), dev), "\n\n".join(system), [], _stops(o.get("stop"), 4), mt,
                     dev.priority)
    opts = o.get("stream_options") if isinstance(o.get("stream_options"), dict) else {}
    return spec, bool(o.get("stream")), bool(opts.get("include_usage"))


def _schema_of(fmt: Any) -> dict | None:
    """The JSON Schema in an answer-format request, if it is one ClaudeIn can hand to Claude Code."""
    if not isinstance(fmt, dict):
        return None
    schema = fmt.get("schema")
    if schema is None and isinstance(fmt.get("json_schema"), dict):
        schema = fmt["json_schema"].get("schema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return None
    if len(json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > runs.MAX_SCHEMA_BYTES:
        return None
    return schema


def answer_format(o: Any, openai: bool) -> tuple[bool, dict | None]:
    """(JSON wanted, the exact shape if there is one). OpenAI: response_format json_object or json_schema. Anthropic:
    output_format, or output_config.format, of type json_schema. A shape ClaudeIn can't use becomes plain JSON."""
    if not isinstance(o, dict):
        return False, None
    if openai:
        fmt = o.get("response_format")
    else:
        fmt = o.get("output_format")
        if fmt is None and isinstance(o.get("output_config"), dict):
            fmt = o["output_config"].get("format")
    if not isinstance(fmt, dict) or fmt.get("type") not in ("json_object", "json_schema"):
        return False, None
    return True, _schema_of(fmt) if fmt.get("type") == "json_schema" else None


def json_only(text: str) -> str:
    """The JSON in an answer, without code fences or words around it. The text as it was when no JSON is found."""
    t = text.strip()
    fence = re.fullmatch(r"```[a-zA-Z]*\s*(.*?)\s*```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        json.loads(t)
        return t
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        a, b = t.find(opener), t.rfind(closer)
        if 0 <= a < b:
            try:
                json.loads(t[a:b + 1])
                return t[a:b + 1]
            except ValueError:
                continue
    return text


def apply_format(spec: RunSpec, want_json: bool, schema: dict | None) -> None:
    """Asks Claude for JSON: in a set shape through Claude Code when there is one, else by instruction."""
    if schema is not None:
        spec.output_schema = schema
    elif want_json:
        spec.system = (spec.system + "\n\n" + JSON_ONLY).strip()


def estimate_tokens(spec: RunSpec) -> int:
    chars = len(spec.system) + len(spec.prompt) + sum(len(t.text) for t in spec.history)
    pictures = len(spec.images) + sum(len(t.images) for t in spec.history)
    return math.ceil(chars / CHARS_PER_TOKEN) + pictures * TOKENS_PER_PICTURE


# --- where the answer stops -----------------------------------------------------------------------------------------------

class TextGate:
    """Passes the answer on as it arrives, and stops it at a stop sequence or at about max_tokens.

    A piece of text that could be the start of a stop sequence is held back until it is clear it isn't, so the stop
    sequence itself never reaches the app (as with the real API)."""

    def __init__(self, stops: list[str], max_tokens: int | None):
        self.stops = stops
        self.max_chars = max_tokens * CHARS_PER_TOKEN if max_tokens is not None else None
        self.held = ""
        self.sent = 0
        self.stop_reason: str | None = None
        self.stop_sequence: str | None = None

    def feed(self, delta: str) -> str:
        """The text to send now ('' if none). Once stop_reason is set, nothing more is sent."""
        if self.stop_reason is not None:
            return ""
        buf = self.held + delta
        cut = None
        for s in self.stops:
            i = buf.find(s)
            if i >= 0 and (cut is None or i < cut[0]):
                cut = (i, s)
        if cut is not None:
            out = buf[:cut[0]]
            self.held = ""
            self.stop_reason, self.stop_sequence = "stop_sequence", cut[1]
            return self._limit(out)
        keep = 0
        for s in self.stops:  # the longest end of buf that is a start of a stop sequence
            for n in range(min(len(s) - 1, len(buf)), 0, -1):
                if s.startswith(buf[-n:]):
                    keep = max(keep, n)
                    break
        out, self.held = (buf[:-keep], buf[-keep:]) if keep else (buf, "")
        return self._limit(out)

    def _limit(self, out: str) -> str:
        if self.max_chars is not None and self.sent + len(out) > self.max_chars:
            out = out[:max(0, self.max_chars - self.sent)]
            self.held = ""
            self.stop_reason, self.stop_sequence = "max_tokens", None
        self.sent += len(out)
        return out

    def finish(self) -> str:
        """The held-back text, once the answer has ended without reaching a stop sequence."""
        out, self.held = self.held, ""
        return self._limit(out) if self.stop_reason is None else ""


# --- the door ---------------------------------------------------------------------------------------------------------

def _usage(done: dict | None, spec: RunSpec, gate: TextGate) -> dict:
    u = (done or {}).get("usage") or {}
    if u.get("input") or u.get("output"):
        return {"input_tokens": int(u.get("input", 0)), "output_tokens": int(u.get("output", 0)),
                "cache_creation_input_tokens": int(u.get("cache_write", 0)),
                "cache_read_input_tokens": int(u.get("cache_read", 0))}
    # stopped early by ClaudeIn: Claude Code never said, so a rough count
    return {"input_tokens": estimate_tokens(spec), "output_tokens": math.ceil(gate.sent / CHARS_PER_TOKEN),
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def _openai_usage(u: dict) -> dict:
    prompt = u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"]
    return {"prompt_tokens": prompt, "completion_tokens": u["output_tokens"],
            "total_tokens": prompt + u["output_tokens"],
            "prompt_tokens_details": {"cached_tokens": u["cache_read_input_tokens"]}}


_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "content_filter"}


class ApiDoor:
    """The /v1/ addresses on the program port."""

    def __init__(self, service: "Service", keepalive: Callable[[], float]):
        self.service = service
        self.keepalive = keepalive

    def routes(self, app: web.Application) -> None:
        for prefix in ("/v1", ""):
            app.router.add_post(prefix + "/messages", self.messages)
            app.router.add_post(prefix + "/messages/count_tokens", self.count_tokens)
            app.router.add_post(prefix + "/chat/completions", self.chat)
            app.router.add_get(prefix + "/models", self.models)
            app.router.add_get(prefix + "/models/{model}", self.model)
        app.router.add_route("*", "/v1/{rest:.*}", self.not_found)

    # --- who is asking -------------------------------------------------------------------------------------------------

    async def _key(self, request: web.Request) -> Device:
        """The key's pairing, or an ApiError. Wrong keys are counted apart from programs and websites."""
        svc = self.service
        remote = bool(request.app.get(REMOTE_DOOR, False))
        guard_key = f"apikey:{request.remote}" if remote else "apikey"  # other devices: counted per device
        if svc.guard.blocked(guard_key):
            raise ApiError(429, "rate_limit_error", "Too many wrong API keys. Try again in an hour.", 3600)
        sent = request.headers.get("x-api-key", "").strip()
        if not sent:
            auth = request.headers.get("Authorization", "")
            sent = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not sent:
            raise ApiError(401, "authentication_error", "x-api-key header is required")
        dev = svc.pairings.check(sent)
        if dev is None or not dev.is_key:
            await asyncio.sleep(svc.guard.failed(guard_key))
            raise ApiError(401, "authentication_error", "invalid x-api-key")
        svc.guard.succeeded(guard_key)
        if not dev.enabled:
            raise ApiError(401, "authentication_error", "This API key is switched off in ClaudeIn on the PC.")
        if remote and not (dev.remote and svc.settings.remote_keys):
            raise ApiError(403, "permission_error", "This API key works only on the PC. In ClaudeIn, on the API keys "
                                                    "page, switch on “Other devices” for it.")
        svc.changed()
        return dev

    @staticmethod
    async def _json(request: web.Request) -> Any:
        try:
            return await request.json()
        except (ValueError, UnicodeDecodeError):
            raise bad("The request body is not valid JSON.") from None

    # --- small addresses ---------------------------------------------------------------------------------------------

    async def models(self, request: web.Request) -> web.Response:
        openai = "anthropic-version" not in request.headers
        try:
            dev = await self._key(request)
        except ApiError as e:
            return error_response(e, openai)
        app = self.service.pairings.apps.get(dev.app_id)
        return web.json_response(model_list(allowed_models(dev, app.models if app else [])))

    async def model(self, request: web.Request) -> web.Response:
        openai = "anthropic-version" not in request.headers
        try:
            dev = await self._key(request)
        except ApiError as e:
            return error_response(e, openai)
        app = self.service.pairings.apps.get(dev.app_id)
        for m in model_list(allowed_models(dev, app.models if app else []))["data"]:
            if m["id"] == request.match_info["model"]:
                return web.json_response(m)
        return error_response(ApiError(404, "not_found_error", f"model: {request.match_info['model']}"), openai)

    async def count_tokens(self, request: web.Request) -> web.Response:
        try:
            dev = await self._key(request)
            o = await self._json(request)
            if isinstance(o, dict):
                o = {**o, "tools": [], "stream": False}  # tools are counted as words, not refused, when counting
            spec, _ = parse_anthropic(o, dev)
        except ApiError as e:
            return error_response(e, False)
        return web.json_response({"input_tokens": estimate_tokens(spec)})

    async def not_found(self, request: web.Request) -> web.Response:
        openai = "anthropic-version" not in request.headers and "x-api-key" not in request.headers
        return error_response(ApiError(404, "not_found_error",
                                       "ClaudeIn doesn't offer this part of the API (batches, files and embeddings "
                                       "aren't available)."), openai)

    # --- questions ---------------------------------------------------------------------------------------------------

    async def messages(self, request: web.Request) -> web.StreamResponse:
        try:
            dev = await self._key(request)
            body = await self._json(request)
            spec, stream = parse_anthropic(body, dev)
        except ApiError as e:
            return error_response(e, False)
        want_json, schema = answer_format(body, openai=False)
        apply_format(spec, want_json, schema)
        return await self._answer(request, dev, spec, stream, openai=False, usage_chunk=False, want_json=want_json)

    async def chat(self, request: web.Request) -> web.StreamResponse:
        try:
            dev = await self._key(request)
            body = await self._json(request)
            spec, stream, usage_chunk = parse_openai(body, dev)
        except ApiError as e:
            return error_response(e, True)
        want_json, schema = answer_format(body, openai=True)
        apply_format(spec, want_json, schema)
        return await self._answer(request, dev, spec, stream, openai=True, usage_chunk=usage_chunk,
                                  want_json=want_json)

    def _start(self, dev: Device, spec: RunSpec) -> Run:
        svc = self.service
        run = Run(spec, dev.app_id, dev.app_name, dev.id, dev.label, is_phone=False)
        if not svc.pairings.model_allowed(dev.app_id, spec.model):
            run.finish(runs.done(f"failed: {dev.app_name} isn't allowed to use {spec.model}.",
                                 error_kind="not_allowed"))
            svc.run_finished(run)
        else:
            svc.scheduler.submit(run)
        return run

    async def _answer(self, request: web.Request, dev: Device, spec: RunSpec, stream: bool, openai: bool,
                      usage_chunk: bool, want_json: bool = False) -> web.StreamResponse:
        run = self._start(dev, spec)
        if run.result is not None and str(run.result.get("ending", "")).startswith("failed"):
            return error_response(failure(run.result, self.service.runner.last_limits), openai)  # refused at once
        gate = TextGate(spec.stop_sequences, spec.max_tokens)
        try:
            if stream:
                return await self._stream(request, run, gate, openai, usage_chunk, want_json)
            return await self._whole(request, run, gate, openai, want_json)
        finally:
            if run.result is None:  # the app went away, or the answer was stopped early
                run.close(ending=_ending_for(gate))

    async def _events(self, request: web.Request, run: Run, gate: TextGate):
        """(kind, value) as the run goes: ("text", words), ("wait", None) now and then, ("end", done or None)."""
        seen = 0
        while True:
            while seen < len(run.log):
                e = run.log[seen]
                seen += 1
                if e.get("type") == "text":
                    out = gate.feed(e.get("delta") or "")
                    if out:
                        yield "text", out
                    if gate.stop_reason is not None:
                        yield "end", None
                        return
                elif e.get("type") == "working":
                    yield "wait", None
                elif e.get("type") == "done":
                    if str(e.get("ending") or "").startswith("failed") or e.get("ending") in ("stopped", "rounds") \
                            and not gate.sent:
                        yield "end", e
                        return
                    out = gate.finish()
                    if out:
                        yield "text", out
                    yield "end", e
                    return
            if request.transport is None or request.transport.is_closing():
                return
            if not await run.wait_past(seen, self.keepalive()):
                yield "wait", None

    def _stop_reason(self, done: dict | None, gate: TextGate) -> str:
        if gate.stop_reason is not None:
            return gate.stop_reason
        ending = (done or {}).get("ending")
        if ending == "cut short":
            return "max_tokens"
        if ending == "declined":
            return "refusal"
        return "end_turn"

    @staticmethod
    def _final_text(text: str, done: dict | None, want_json: bool) -> str:
        """The answer as the app gets it: the shaped answer when Claude Code made one, the JSON alone when JSON was
        asked for, else the words as they came."""
        if done is not None and done.get("structured") is not None:
            return json.dumps(done["structured"], ensure_ascii=False)
        return json_only(text) if want_json else text

    async def _whole(self, request: web.Request, run: Run, gate: TextGate, openai: bool,
                     want_json: bool = False) -> web.Response:
        parts: list[str] = []
        done = None
        async for kind, value in self._events(request, run, gate):
            if kind == "text":
                parts.append(value)
            elif kind == "end":
                done = value
        if done is not None and (str(done.get("ending") or "").startswith("failed") or not gate.sent and
                                 done.get("ending") in ("stopped", "rounds")):
            return error_response(failure(done, self.service.runner.last_limits), openai)
        text = self._final_text("".join(parts), done, want_json)
        reason = self._stop_reason(done, gate)
        u = _usage(done, run.spec, gate)
        if openai:
            return web.json_response({
                "id": "chatcmpl-" + secrets.token_hex(12), "object": "chat.completion", "created": int(time.time()),
                "model": run.spec.model, "system_fingerprint": None,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text, "refusal": None},
                             "logprobs": None, "finish_reason": _FINISH[reason]}],
                "usage": _openai_usage(u)}, dumps=lambda o: json.dumps(o, ensure_ascii=False))
        return web.json_response({
            "id": "msg_" + secrets.token_hex(12), "type": "message", "role": "assistant", "model": run.spec.model,
            "content": [{"type": "text", "text": text}] if text else [],
            "stop_reason": reason, "stop_sequence": gate.stop_sequence, "usage": u},
            headers={"request-id": request_id()}, dumps=lambda o: json.dumps(o, ensure_ascii=False))

    async def _stream(self, request: web.Request, run: Run, gate: TextGate, openai: bool,
                      usage_chunk: bool, want_json: bool = False) -> web.StreamResponse:
        # JSON is sent in one piece at the end, once it can be cleaned (or taken from Claude Code's set shape).
        hold = want_json or run.spec.output_schema is not None
        held: list[str] = []
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8",
                                           "Cache-Control": "no-cache", "request-id": request_id()})
        msg_id = ("chatcmpl-" if openai else "msg_") + secrets.token_hex(12)
        created = int(time.time())
        model = run.spec.model

        async def send(event: str | None, data: Any) -> None:
            body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            line = (f"event: {event}\n" if event else "") + f"data: {body}\n\n"
            await resp.write(line.encode("utf-8"))

        def chunk(delta: dict, finish: str | None = None) -> dict:
            return {"id": msg_id, "object": "chat.completion.chunk", "created": created, "model": model,
                    "system_fingerprint": None,
                    "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}]}

        try:
            await resp.prepare(request)
            if openai:
                await send(None, chunk({"role": "assistant", "content": ""}))
            else:
                await send("message_start", {"type": "message_start", "message": {
                    "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": estimate_tokens(run.spec), "output_tokens": 1}}})
            block_open = False

            async def send_text(value: str) -> None:
                nonlocal block_open
                if openai:
                    await send(None, chunk({"content": value}))
                    return
                if not block_open:
                    await send("content_block_start", {"type": "content_block_start", "index": 0,
                                                       "content_block": {"type": "text", "text": ""}})
                    block_open = True
                await send("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                   "delta": {"type": "text_delta", "text": value}})

            async for kind, value in self._events(request, run, gate):
                if kind == "text" and hold:
                    held.append(value)
                    kind = "wait"  # the app still hears that ClaudeIn is working
                if kind == "wait":
                    if openai:
                        await resp.write(b": ping\n\n")
                    else:
                        await send("ping", {"type": "ping"})
                elif kind == "text":
                    await send_text(value)
                elif kind == "end":
                    done = value
                    if done is not None and (str(done.get("ending") or "").startswith("failed") or not gate.sent
                                             and done.get("ending") in ("stopped", "rounds")):
                        e = failure(done, self.service.runner.last_limits)
                        await send(None if openai else "error", error_body(e, openai))
                        if openai:
                            await send(None, "[DONE]")
                        break
                    if hold:
                        final = self._final_text("".join(held), done, want_json)
                        if final:
                            await send_text(final)
                    reason = self._stop_reason(done, gate)
                    u = _usage(done, run.spec, gate)
                    if openai:
                        await send(None, chunk({}, _FINISH[reason]))
                        if usage_chunk:
                            await send(None, {"id": msg_id, "object": "chat.completion.chunk", "created": created,
                                              "model": model, "choices": [], "usage": _openai_usage(u)})
                        await send(None, "[DONE]")
                    else:
                        if block_open:
                            await send("content_block_stop", {"type": "content_block_stop", "index": 0})
                        await send("message_delta", {"type": "message_delta",
                                                     "delta": {"stop_reason": reason,
                                                               "stop_sequence": gate.stop_sequence},
                                                     "usage": {"output_tokens": u["output_tokens"],
                                                               "input_tokens": u["input_tokens"],
                                                               "cache_creation_input_tokens":
                                                                   u["cache_creation_input_tokens"],
                                                               "cache_read_input_tokens": u["cache_read_input_tokens"]}})
                        await send("message_stop", {"type": "message_stop"})
                    break
            await resp.write_eof()
        except (ConnectionError, RuntimeError):
            log.info("An app using an API key went away; its question is stopped.")
        return resp


def _ending_for(gate: TextGate) -> str:
    """How a run ClaudeIn stopped itself is recorded: a stop sequence is a normal end, max_tokens is cut short."""
    if gate.stop_reason == "stop_sequence":
        return "done"
    if gate.stop_reason == "max_tokens":
        return "cut short"
    return "stopped"
