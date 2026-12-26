# ClaudeIn protocol (version 2)

How an app talks to ClaudeIn. It is the Kotlin analyst host's protocol (`signal-lab-egx/analyst-host`) with optional
additions, so today's Signal Lab phones work unchanged apart from the address.

Version 2 adds pictures in the question (`images`), answers in a set shape (`output_schema`, `structured`,
`error_kind: "format"`), a feature list (`features` in `/hello` and `/check`), numbered events (`seq`), runs that
carry on when the caller goes away (`detach`, `GET /runs/<id>`, `GET /runs/<id>/events`) and background priority
(`priority`). All of it is optional; a version 1 app works unchanged. Check `features` before using an addition.

Web apps (announced by the features `web` and `status`): websites in a browser on the PC (section 1.1), and
`GET /status` for every caller.

API keys (announced by the feature `api_keys`): apps without ClaudeIn support use a ClaudeIn key on the `/v1/`
addresses as they would use Anthropic's or OpenAI's API (section 6).

Later additions, all announced by the feature `timing`: timing facts on `done` (`timing`), a `working` event that says
"Thinking…", and faster follow-up questions (section 4.1). None of them needs anything from an app.

## 1. Where

| Who | Address | Security | Who is asking |
|---|---|---|---|
| Phones and tablets | `https://<PC address>:8790` | TLS with a self-made certificate the device pins by its SHA-256 | `Authorization: Bearer <pairing code>` |
| Programs on the PC | `http://127.0.0.1:8791` | never leaves the PC | `Authorization: Bearer <token>` from `%USERPROFILE%\.claudein\local.json` |
| Websites, in a browser on the PC | `http://127.0.0.1:8791` | never leaves the PC; only pages of the paired website | `Authorization: Bearer <website pairing code>` |
| Apps with an API key (section 6) | `http://127.0.0.1:8791/v1/…` | never leaves the PC | `x-api-key: <key>` or `Authorization: Bearer <key>` |
| Apps with an API key on the owner's other devices (section 6.1) | `https://<PC's Tailscale name>:8792/v1/…` | Tailscale only; a certificate every device trusts | the same, for keys switched on for other devices |

- The phone port only accepts this PC, home networks (10.x, 172.16–31.x, 192.168.x, fe80::/10, fc00::/7) and Tailscale
  (100.64.0.0/10, fd7a:115c:a1e0::/48). The local port only accepts this PC.
- `local.json` is `{"token": "...", "port": 8791}`. It is readable only by the owner's Windows account. "New local token"
  in the tray replaces it, so a program reads it again after a 401.
- **Pairing codes** are 10 characters (shown as `ABCDE-FGH23`; case, spaces and dashes don't matter). Each code belongs to
  one app on one device. A code not used within 30 minutes of pairing expires.
- **The certificate fingerprint** is the SHA-256 of the certificate's DER bytes, as upper-case hex. People compare the
  last 6 characters.
- If ClaudeIn can't be reached at all, the app says **"PC not available"**. There is no other route to Claude.

### 1.1 Web apps (websites)

- The owner pairs a website in "Pair a device" > **Website**: an app name and the website's address. The pairing is
  tied to that **origin** (`https://example.com`, or `http://localhost:<port>` while a site is built). It is one app on
  one website, with a 10-character code like a phone's, kept only as a hash, expiring after 30 minutes if unused.
  Pairing is the permission: there is no other list.
- **The Origin rule** (program port): a request with an `Origin` header is let in only if that website has a
  switched-on web pairing; otherwise **403** with no CORS headers (the browser then shows a failed fetch). It must then
  carry that website's own code: the local token is never accepted with an `Origin`, a code from another website is
  401, and web codes are 401 on the phone port. A web caller is treated like a phone: `app` must match its pairing
  (else 403), and only it can read, resume or stop its runs.
- **The preflight:** `OPTIONS` from a paired website answers **204** with
  `Access-Control-Allow-Origin: <origin>`, `Access-Control-Allow-Methods: GET, POST`,
  `Access-Control-Allow-Headers: Authorization, Content-Type`, `Access-Control-Allow-Private-Network: true`,
  `Access-Control-Max-Age: 7200` and `Vary: Origin`. Every answer to that website, event streams included, carries
  `Access-Control-Allow-Origin` and `Vary: Origin`.
- **Host:** the program port answers only when `Host` is `127.0.0.1:<port>` or `localhost:<port>` (403 otherwise), so a
  website can't reach it through a name of its own (DNS rebinding). Call `127.0.0.1`.
- **Wrong codes** from a website count for that website only (blocked for an hour after 20), never against programs.
  A request with no code at all isn't counted.
- **The browser's prompt:** Chrome and Edge ask once per site whether it may "access other devices on your local
  network". The owner must allow it. Firefox and Safari are untested.
- `client/web/claudein.js` does all of this for a page (see `connecting-an-app.md`, Step 2C).

## 2. Routes

Every route except `/hello` needs the `Authorization` header. Bodies are JSON in UTF-8.

### `GET /hello`
No code needed. A device reads the certificate here while pairing.
```json
{"app": "Signal Lab analyst host", "protocol": 2, "claude": "2.1.325", "service": "ClaudeIn", "version": "1.0.0",
 "features": ["images", "output_schema", "detach", "priority", "timing"]}
```
`app` keeps the Kotlin host's name until both phone apps also accept `"ClaudeIn"`. New apps should look at `service`.
`claude` is missing when its version is unknown.

`features` lists what this PC can do **right now**, worked out from the Claude Code it checked:

| Feature | Meaning |
|---|---|
| `images` | `POST /runs` takes `images` |
| `output_schema` | `POST /runs` takes `output_schema` (this Claude Code has `--json-schema`) |
| `detach` | `POST /runs` takes `detach`; `GET /runs/<id>` and `GET /runs/<id>/events` work |
| `priority` | `POST /runs` takes `priority` |
| `timing` | every `done` carries `timing` (3.2), and follow-up questions may be answered by a Claude Code kept open (4.1) |
| `status` | `GET /status` works |
| `web` | websites can pair and connect (1.1) |

The list holds only `status` and `web` while Claude Code is missing, not yet checked, or not usable (those two are
ClaudeIn's own and are always in `/hello`; `/check` lists only the Claude Code ones). More names will be added; ignore ones you
don't know.

### `GET /check`
```json
{"ok": true, "busy": false, "queue": 0, "features": ["images", "output_schema", "detach", "priority", "timing"]}
```
`busy` is true only when ClaudeIn is paused or the line for interactive questions is full. `queue` is how many runs are waiting. `features` is the
same list as in `/hello`.

### `GET /status`
How things stand, for an app's status screen. Every caller may ask; programs name their app with `?app=<name>`.
```json
{"ok": true, "service": "ClaudeIn", "version": "1.3.0", "busy": false, "paused": false, "queue": 0,
 "features": ["images", "output_schema", "detach", "priority", "timing"],
 "claude": {"state": "ok", "version": "2.1.325", "signed_in": true, "plan": "max", "email": "…"},
 "plan_use": {"five_hour": 0.34, "seven_day": 0.12, "resets_at": 1764950400},
 "app": {"id": "my-app", "name": "My App", "points_today": 3.5, "cap_points": 20, "cap_reached": false}}
```
- `claude.email` is there only for a pairing (phone or website) whose "Account email" switch the owner turned on. It
  is never logged.
- `plan_use` is the whole plan's use (0–1) as Claude Code last reported it, or `null` before any run.
- `app` is missing for a program that didn't send `?app=`. Points are estimates (3.2.1).

### `POST /runs`
Asks one question. The answer is a stream of server-sent events (see 3).

```json
{
  "model": "claude-opus-5-5",
  "system": "You are …",
  "prompt": "What changed today?",
  "history": [{"role": "user", "text": "…"}, {"role": "assistant", "text": "…"}],
  "tools": [{"name": "get_prices", "description": "…", "input_schema": {"type": "object", "properties": {}}}],
  "max_budget_usd": 5,

  "app": "village",
  "builtin_tools": ["WebSearch", "WebFetch"],
  "max_turns": 20,
  "tool_timeout_s": 60,

  "images": [{"data": "<base64>", "mime_type": "image/png"}],
  "output_schema": {"type": "object", "properties": {"up": {"type": "boolean"}}, "required": ["up"]},
  "detach": true,
  "priority": "background"
}
```

| Field | Needed | Meaning |
|---|---|---|
| `model` | yes | model id: lower-case letters, digits, `.` and `-` |
| `system` | yes | the system prompt (it replaces Claude Code's own) |
| `prompt` | yes | the question |
| `history` | no | earlier turns, words only; put in front of the question as the Kotlin host does |
| `tools` | no | tools the app runs itself (3.3). Names: letters, digits, `_`, `-`, up to 64 |
| `max_budget_usd` | no | 0.1–50, default 5. A ceiling at API prices; on a plan it only stops a runaway run |
| `app` | programs: yes; phones: no | which app is asking. From a phone it must match the pairing's app or the request gets 403 |
| `builtin_tools` | no | default `["WebSearch","WebFetch"]`; `[]` for none. Nothing else is allowed |
| `max_turns` | no | 1–200 |
| `tool_timeout_s` | no | 5–600, default 60: how long a tool call waits for the app's answer |
| `images` | no | pictures Claude sees before the prompt, in this order (feature `images`) |
| `output_schema` | no | a JSON Schema the answer must follow; its top-level `type` must be `"object"`, at most 16 KB (feature `output_schema`) |
| `detach` | no | `true`: the run carries on if the caller goes away (see "Long runs" below). Not with `tools` (400) |
| `priority` | no | `"interactive"` (default) or `"background"`: wait behind every interactive question (section 4) |

App names become ids: `"Signal Lab EGX"` → `signal-lab-egx`.

**Pictures** (`images`): each is `{"data": "<base64>", "mime_type": "..."}`. Types: `image/png`, `image/jpeg`
(`image/jpg` is fine too), `image/webp`, `image/gif`. Up to 20, each at most 5 MB once decoded, and the whole request
within 32 MB. Line breaks in the base64 are fine. A picture whose bytes aren't the type it says, bad base64, an empty
picture, an unknown type or too many pictures get a 400 that says which picture is wrong. Claude gets one message: the
pictures, then the prompt (with `history` in front of it, as always). Pictures are never logged or kept.

**Answers in a set shape** (`output_schema`): Claude's answer must fit the schema. When it does, `done` carries the
parsed answer as `structured` (and `answer` still has the text). When it doesn't, the run ends with `failed: Claude
didn't answer in the requested shape.` and `error_kind: "format"`. The 16 KB limit is because the schema is given to
Claude Code on its command line, which Windows keeps short. If this PC's Claude Code can't do it (`output_schema` is
not in `features`), a run that asks for it ends with `error_kind: "unavailable"`.

Errors before the stream starts: 400 `{"error": "Missing \"prompt\"."}` (bad request), 401 (wrong code or token),
403 (device switched off, or `app` doesn't match the pairing), 429 (address blocked after 20 wrong codes for an hour,
or, with `detach`, the app already has 10 detached runs; the `error` text says which).
A wrong code waits a little longer each time, up to 5 s.

### `POST /runs/<id>/tools/<call>`
The app's answer to a tool call.
```json
{"text": "BTC 64,210", "is_error": false}
```
Or, with pictures (new):
```json
{"content": [{"type": "text", "text": "Here is the chart."},
             {"type": "image", "data": "<base64>", "mime_type": "image/png"}],
 "is_error": false}
```
Answers `{"ok": true}`, or 404 when no such call is waiting (it timed out, or the run ended). Only the device or program
that asked the run may answer.

### `POST /runs/<id>/stop`
Stops the run at once (Claude Code and everything it started end). Body `{}`. Answers `{"ok": true}` or 404. A run still
waiting in line just leaves the line. On a **finished detached** run it drops the kept answer, freeing one of the app's
10 places.

### Long runs: `detach` (version 2)
With `"detach": true` the stream is sent as usual, but if the caller goes away (the phone sleeps, the network drops, the
app is closed) the run carries on. The app picks it up again with:

- `GET /runs/<id>`: `{"id": "...", "state": "waiting" | "running" | "done", "done": {...} | null, "queued_ms": 1200,
  "last_seq": 14}`. `done` is the run's `done` event once it has ended; `last_seq` is the newest event's number.
- `GET /runs/<id>/events?after=<seq>`: the same event stream, starting with the events after number `seq` (leave
  `after` out, or 0, for all of them), then new ones live until `done`. Leaving this stream never stops the run.
  An `after` that isn't a whole number of 0 or more gets 400.

Rules:
- A finished detached run is kept for **60 minutes**, then dropped (404 after that). Detached runs live only in memory:
  **if ClaudeIn or the PC restarts, they are gone** (404).
- At most **10** detached runs per app, waiting, running or kept. One more gets **429**. Stop a kept run you have read
  (`/stop`) to free its place.
- Only the device that started a run can read it, pick it up or stop it. Programs on this PC all share the local token,
  so any of them can read a program's run. Anyone else gets 404, as for a run that doesn't exist.
- Forgetting the device, or switching it off, ends its detached runs and drops their kept answers. (Switching a device
  off doesn't stop its other runs, which it is still watching.)
- `detach` can't be used with `tools`: a tool call would have nobody to answer it. `builtin_tools` are fine.
- There is no time limit, but a run with no sign of activity for an hour is stuck and is stopped (section 4).

## 3. The event stream

`Content-Type: text/event-stream`. Each event is one line `data: <JSON>` and a blank line. A comment line
`: still working` goes out every 5 seconds; if it can't be delivered, ClaudeIn stops the run (unless it was started with
`detach`). Apps must ignore event types and fields they don't know.

Every event has `seq` (version 2): its number in the run, from 1 (the `run` event) upwards with no gaps, the same in
every stream of that run. Use it with `GET /runs/<id>/events?after=<seq>`.

### 3.1 Events
| `type` | Fields | Meaning |
|---|---|---|
| `run` | `id` | always first: the run's id, for `/stop` and tool answers |
| `working` | `what` | something to show while waiting: `"Waiting for the PC (1 ahead)…"`, `"Searching the web…"`, `"Reading a page…"`, `"Thinking…"` |
| `text` | `delta` | the answer as it is written; `"\n\n"` between Claude's messages |
| `server_tool` | `name`, `input` (a JSON string) | Claude used a built-in tool such as WebSearch |
| `tool` | `id`, `name`, `input` (object) | the app must run this tool and answer at `/runs/<run id>/tools/<id>` |
| `done` | see 3.2 | always last |

### 3.2 `done`
```json
{"type": "done", "ending": "done", "answer": "…", "turns": 2,
 "usage": {"input": 12, "output": 340, "cache_read": 5000, "cache_write": 800, "searches": 1, "fetches": 0},
 "api_price_usd": 0.08,
 "limits": {"status": "allowed", "five_hour": 0.34, "seven_day": 0.12},
 "queued_ms": 0,
 "timing": {"queued_ms": 0, "warm": true, "sent_ms": 2, "first_byte_ms": 790, "first_text_ms": 800, "total_ms": 1120},
 "error_kind": "rate_limited",
 "structured": {"up": true}}
```
- `usage` may be `{}` and `api_price_usd`, `limits` and `error_kind` may be missing (for example on a refusal).
- `limits` is for the whole Claude plan: `five_hour` and `seven_day` are 0–1.
- `queued_ms` (new) is how long the run waited in line.
- `structured` (version 2) is there only when the run asked for `output_schema` and got an answer in that shape.
- `timing` (feature `timing`) says where the time went. Every number is milliseconds since ClaudeIn received the
  `POST /runs`:

  | Field | Meaning |
  |---|---|
  | `queued_ms` | waited in line until here (the same number as `queued_ms` above) |
  | `sent_ms` | the question was handed to Claude Code |
  | `first_byte_ms` | Claude's servers sent the first byte of the first reply |
  | `first_text_ms` | the first `text` event with words in it went out |
  | `total_ms` | the `done` event |
  | `warm` | `true`: a Claude Code kept open from the question before answered (4.1); `false`: one was started |

  `queued_ms` and `total_ms` are always there. The others are missing when the run never got that far (a refusal, a
  run stopped in line, an answer with no text). After a tool call, the gap between `first_byte_ms` and
  `first_text_ms` is the tool and Claude's thinking.

**"Thinking…"**: Claude sometimes thinks before it writes, mostly after a web search or a tool answer. The thinking
itself is never sent. ClaudeIn sends `working` with `"Thinking…"` when it starts, so an app can show or say something.
Claude's servers then deliver that answer in one piece rather than word by word; ClaudeIn can't change that.

**Endings** (as the Kotlin host):

| `ending` | Meaning |
|---|---|
| `done` | answered |
| `stopped` | stopped by `/stop`, a dropped connection, or the owner forgetting the device |
| `declined` | Claude declined to answer |
| `rounds` | the run reached `max_budget_usd` or `max_turns` |
| `cut short` | the answer hit the length limit |
| `failed: <reason>` | anything else; show the reason to the person |

**`error_kind`** (new) says what kind of failure it was, so programs can react:

| `error_kind` | When | What an app might do |
|---|---|---|
| `rate_limited` | the Claude plan's limit is reached (ending says when it resets) | wait until then |
| `service` | Claude's service had a problem, Claude Code stopped without an answer, or the run was stuck (section 4) | try again later |
| `limit` | `rounds`, or the run passed the time limit, if the owner set one (there is none by default) | ask a smaller question |
| `paused` | the owner paused ClaudeIn | say the PC is paused |
| `cap` | today's cap for this app is used up (phase 2) | wait until midnight |
| `not_allowed` | the owner hasn't allowed this app to use that model | use another model |
| `format` | the run asked for `output_schema` and Claude didn't answer in that shape (version 2) | ask again, perhaps with a simpler schema or clearer prompt |
| `unavailable` | Claude Code can't run (not installed, won't start, too old, not compatible with ClaudeIn yet, or signed out), it can't do something the run asked for (such as `output_schema`), the line was full, or the run waited too long. The ending says which, in words for the owner | say the PC is not available |

**ClaudeIn's own refusals** are normal `done` events, so phones show them unchanged:
- `failed: ClaudeIn is paused on the PC.`
- `failed: The PC has too many questions waiting.`
- `failed: The PC was busy for too long. Try again.`
- `failed: <app> isn't allowed to use <model>.`
- `failed: Claude plan limit reached; it resets at HH:MM.`
- `failed: Today's limit for <app> is used up (resets at midnight).` (phase 2)

### 3.2.1 Daily caps (phase 2)
The owner may give an app a daily cap in **plan points** (100 points = one full 5-hour window of the Claude plan). Caps
are off unless the owner switches one on. Once an app's points for the day reach its cap, its new runs end at once with
`failed: Today's limit for <app> is used up (resets at midnight).` and `error_kind: "cap"`; runs already going finish.
The check is made when a run is asked and again just before a waiting run starts. Days run midnight to midnight, PC
time.

Points are estimates, because Claude Code only reports how full the whole plan's 5-hour window is (`limits.five_hour`).
After each run, the rise since the previous report goes to the runs that ended in between, split by their tokens, but
only if ClaudeIn was busy the whole time since that report (no idle gap over 30 seconds), so the owner's own Claude use
while ClaudeIn sat idle isn't charged to an app. If the number went down (the window reset), the new number counts as
the rise. If it didn't move, or the rise isn't trusted, a run's points come from its tokens at the measured
points-per-token rate: today's, else the most recent day's in the last 7 days, else 0. Points aren't sent to apps.

### 3.3 Tools
When Claude calls one of the app's tools, ClaudeIn sends a `tool` event and waits up to `tool_timeout_s` seconds for the
answer. With no answer in time, Claude is told "The phone did not answer within 60 seconds." (or "The app …") and goes on.

## 3.4 Using the Python client (programs on this PC)

Python programs don't need to speak this protocol themselves. The `claudein_client` package (in ClaudeIn's `client\`
folder) does it, with no add-ons to install. Install it into the program's own environment with:
`pip install -e <path to ClaudeIn>\client`

```python
import claudein_client
from claudein_client import Tool, Image

async def get_notes(args):                 # a normal or an async function
    return "the notes"                     # text, Image(...), a list of both, or an MCP-style dict

async for event in claudein_client.run(app="village", model="claude-opus-5-5", system="...", prompt="...",
                                       tools=[Tool("get_notes", "Reads the notes.", schema, get_notes)],
                                       builtin_tools=[], max_turns=20, max_budget_usd=2):
    ...   # Started, Text, Working, ServerTool, ToolCall, then Done(result)

result = await claudein_client.ask(...)    # the same, just the result
result.ok, result.ending, result.answer, result.messages, result.usage, result.api_price_usd,
result.turns, result.limits, result.error_kind, result.reason, result.structured
result.timing                              # {"queued_ms", "sent_ms", "first_byte_ms", "first_text_ms", "total_ms", "warm"}

result = await claudein_client.ask(..., images=[Image(png_bytes), Image(jpeg_bytes, "image/jpeg")],
                                   output_schema={"type": "object", ...})   # version 2
result.structured                          # the parsed answer, or None

stream = claudein_client.run(..., detach=True, priority="background")   # version 2: a long job
started = await stream.__anext__()         # Started(run_id, seq=1); every event has .seq
await stream.aclose()                      # with detach, leaving does not stop the run
state = await claudein_client.get_run(started.run_id)       # RunState: state, result, queued_ms, last_seq
async for event in claudein_client.resume(started.run_id, after=started.seq):
    ...                                    # the events after that number, then live, ending with Done
```
- It reads `local.json` for the token and port, and reads it again once if ClaudeIn says the token is wrong.
- It runs the program's tool handlers and sends their answers back. A handler that crashes becomes an error answer for
  Claude. A normal (non-async) handler runs on the event loop's own thread.
- `result.messages` is the answer split where Claude stopped to use a tool, in order.
- `ClaudeInUnavailable` means "PC not available" (ClaudeIn isn't running or set up). `ClaudeInError` means ClaudeIn
  refused the request outright (400, 401, 403).
- Stopping early (`break` with `aclose()`, or cancelling the task) stops the run on the PC too, unless it was started
  with `detach=True`.
- For tests, `claudein_client.testing.FakeClaudeIn` has the same `run()`, `ask()`, `get_run()` and `resume()`, scripted
  with `reply()`, `fail()` and `unavailable()`. `reply(..., structured={...})` fakes a shaped answer and
  `fail("format", ...)` a shape failure. The fake keeps every run, so `get_run` and `resume` work on any of them.

## 4. Queue

ClaudeIn runs a few questions at once (2 by default; the owner can pick 1–10). The rest wait in this order:

1. interactive phone questions,
2. interactive program questions,
3. `"priority": "background"` runs, from phones and programs alike, in the order they arrived.

Within each group, runs keep their order. A run already going is never stopped to make room. A waiting run gets
`working` events with its place in line (counting everything ahead of it). At most 20 interactive runs wait, and
separately at most 20 background runs, so background jobs never crowd out a person; one more gets
`failed: The PC has too many questions waiting.` An interactive run waits at most 10 minutes, a background run at most
**30 minutes**, then gets `failed: The PC was busy for too long. Try again.`
**There is no 409 any more.**

A run may last as long as it needs, unless the owner sets a time limit (`"run_limit_min"` in `settings.json`; 0, the
default, means none). **A stuck run is stopped:** when Claude Code and the app's tools have shown no activity for 60
minutes (`"stuck_limit_min"`; 0 switches this off), the run ends with `failed: The question was stuck (no activity for
60 minutes) and was stopped.` and `error_kind: service`. Thinking, text, searches and tool calls all count as activity,
so a long run that is getting somewhere is left alone. After 10 quiet minutes the PC's Overview says it may be stuck.

### 4.1 Follow-up questions are faster (Claude Code kept open)

Starting Claude Code and reaching Claude afresh costs about a second on every question. So after a normal answer,
ClaudeIn keeps that Claude Code open for a while. A follow-up question in the same conversation goes straight to it,
and only the new `prompt` is passed on (it already holds the conversation). The first word then comes about 0.5–1 s
sooner. An app does not ask for this and cannot tell the difference except by `timing.warm`.

A question counts as a follow-up when **all** of this holds; anything else simply starts a Claude Code as before:

- the same app on the same device (programs on the PC: the same `app`);
- `model`, `system`, `tools`, `builtin_tools`, `max_turns` and `max_budget_usd` are exactly as in the question before.
  **A `system` that changes with every question (the time, remembered facts) is never a follow-up**: put such things
  in `prompt` instead;
- `history` is not empty and is the end of the conversation so far: its last turn is the previous answer and the turn
  before it is a `user` turn, and so on back for as many turns as the app sends (sending only the latest turns is
  fine). Answers must be the text ClaudeIn sent (the `answer` of `done`, or the `text` deltas joined); spaces and line
  breaks don't matter. The words of the `user` turns are not compared, so an app may keep its questions in another
  form than it sent them;
- the question has no `images`, no `output_schema`, no `detach`, and is not `"priority": "background"`;
- the answer before ended `done` with some text, and was not stopped.

Limits: at most 4 kept open over all apps (the one unused longest goes first) and one per app and device; closed after
10 minutes with no follow-up, after 30 questions, when half of `max_budget_usd` is used over its questions (Claude Code
counts cost over all of them; `api_price_usd` is still per question), when the device is forgotten or switched off,
and on sign-out. If a kept-open Claude Code fails before anything reached the caller, the question is asked again
afresh with the full `history`, so **an app should always send `history` as it does today**. Tokens, turns, `usage`
and the time limits (section 4) are per question as always. The owner can switch this off (`"keep_warm": false` in
`settings.json`) or change the minutes (`"warm_idle_min"`, 1–60).

## 5. What ClaudeIn never keeps

`/status` sends the account email only to pairings whose email switch is on; it is never logged.
Logs and usage records hold only: time, app, device, model, wait, duration, the kind of ending, and token counts. Never
codes, tokens, prompts, pictures, schemas, answers or tool data.

## 6. API keys (phase 10a)

For apps that don't know ClaudeIn but can use an **Anthropic or OpenAI API key with their own address** ("Base URL").
The owner makes a key in Settings > **API keys** (an app name, a default model, a priority). The app is given:

| The app uses | API key | Address (Base URL) |
|---|---|---|
| the Anthropic API | the key | `http://127.0.0.1:8791` |
| the OpenAI API | the key | `http://127.0.0.1:8791/v1` |

Questions run as ordinary ClaudeIn runs of that app: the same queue, caps, allowed models, usage and lock-down. A key
sits with the programs in the queue; a key set to **background** waits behind every person.

**Keys.** `sk-ant-claudein-` and 40 letters. Shown once, kept only as a hash, never expiring unused. Each can be
switched off (then 401) or forgotten. Sent as `x-api-key` or `Authorization: Bearer`. `anthropic-version` and
`anthropic-beta` are accepted. Keys work only on these addresses, and these addresses take only keys: a key on the
old routes is 401, and the local token or a pairing code here is 401. Wrong keys are counted apart from programs and
websites (blocked for an hour after 20). A request with an `Origin` header (a page in a browser) is 403 for now.

**Addresses** (each also without `/v1`):

| Address | What |
|---|---|
| `POST /v1/messages` | Anthropic's Messages API: a stream (`"stream": true`) or one whole answer |
| `POST /v1/messages/count_tokens` | an estimate (about 4 characters a token, 1600 a picture) |
| `POST /v1/chat/completions` | OpenAI's Chat Completions: a stream (with `stream_options.include_usage`) or one whole answer |
| `GET /v1/models`, `GET /v1/models/<id>` | the models below (only the app's allowed ones, if it has a list), in a shape both libraries read |
| anything else under `/v1/` | 404 `not_found_error` (batches, files, embeddings) |

**Models.** `claude-fable-5-2`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` are used as sent, also as
`opus`/`sonnet`/`haiku`/`fable` or with a date or `-latest` at the end. Any other name (an older Claude, `gpt-…`) uses
the key's default model.

**Models per key.** Each key may use all models (the default) or only the ones the owner ticks ("Models" on the API
keys page). `/v1/models` then lists only those (and, when the app has "Allowed models", only those in both lists). A
model the key may not use is answered by the key's default model, which is always one of the key's models, so the
app keeps working.

**What is read.**
- `system` as text or text blocks (OpenAI: `system` and `developer` messages). No system prompt: a plain "You are
  Claude…" one.
- Messages as text or blocks. Two messages in a row from one side are one turn. Earlier turns reach Claude as text in
  front of the question, as `history` does, each with its pictures right after it.
- Pictures: base64 PNG, JPEG, WebP or GIF, 5 MB each, 100 in all (OpenAI: `data:` URLs). PDFs: base64
  (`document` blocks; OpenAI `file` parts with a `data:application/pdf` URL). Text documents become words. Pictures or
  documents given as web links or file ids: 400.
- `max_tokens` (OpenAI: `max_completion_tokens` or `max_tokens`) and `stop_sequences` (OpenAI: `stop`) are kept by
  ClaudeIn itself: it watches the answer and stops Claude Code. A stop sequence is never sent to the app.
  `max_tokens` is counted roughly (4 characters a token).
- Web search is **off**, unless the request lists Anthropic's web search or web fetch tool.
- Accepted and ignored: `temperature`, `top_p`, `top_k`, `metadata`, `service_tier`, `cache_control`, `thinking`,
  `tool_choice` (without tools), `response_format`, `user`.
- Refused with 400: other tools, `tool_use`/`tool_result` blocks, OpenAI `tool`/`function` messages and `tool_calls`
  (tool use is phase 10b); `n` above 1; a conversation that ends with the assistant.

**Answers.** Anthropic: `msg_…` ids, `stop_reason` `end_turn`, `max_tokens`, `stop_sequence` or `refusal`, and the
real event names (`message_start`, `content_block_start`, `content_block_delta`, `content_block_stop`,
`message_delta`, `message_stop`, and `ping` while a question waits). OpenAI: `chatcmpl-…` chunks, `finish_reason`
`stop`, `length` or `content_filter`, a `: ping` comment while waiting, and `data: [DONE]`. `usage` carries Claude
Code's token counts; when ClaudeIn stopped the answer itself, a rough count.

**Errors**, in each API's own shape (Anthropic `{"type":"error","error":{"type","message"}}`, OpenAI
`{"error":{"message","type","param","code"}}`), with a `request-id` header:

| Status | Type | When |
|---|---|---|
| 400 | `invalid_request_error` | a request ClaudeIn can't read or doesn't offer |
| 401 | `authentication_error` | no key, a wrong key, a switched-off or forgotten key |
| 403 | `permission_error` | the model isn't allowed for the app; a page in a browser |
| 404 | `not_found_error` | a part of the API ClaudeIn doesn't offer |
| 429 | `rate_limit_error` | the app's daily cap (`retry-after` until midnight) or the plan's limit (until it resets); too many wrong keys |
| 529 (OpenAI: 503) | `overloaded_error` | ClaudeIn paused, too many questions waiting, Claude Code not ready or signed out (`retry-after: 30`) |
| 500 | `api_error` | Claude Code stopped without an answer, or the question took too long |

Once a stream has started, a failure is an `error` event (OpenAI: a `data: {"error": …}` line, then `[DONE]`).

**Answers as JSON.** OpenAI's `response_format` `{"type": "json_object"}`: Claude is told to answer with one JSON
object only, and ClaudeIn removes code fences or words around it. A `json_schema` (OpenAI's `response_format`, or
Anthropic's `output_format` / `output_config.format`) whose top-level `type` is `"object"` and that is at most 16 KB
is handed to Claude Code as a set shape (as `output_schema`), and the answer is that JSON; any other shape becomes
plain JSON as above. In a stream, a JSON answer comes in one piece at the end (with keep-alives until then).

**What can never match:** temperature-type settings, the pause before the first word (shorter for follow-ups, 4.1),
batches, file uploads and caching, and continuing an answer the app has started. Answers can differ slightly from the
real API's, because earlier turns reach Claude as text. Apps that ask on every keystroke (code autocomplete) are a
poor fit.

### 6.1 API keys on the owner's other devices (phase 10d)

Phones, tablets and other computers with the owner's Tailscale on them may use a key at home and away, like a normal
API key, with no pairing:

| The app uses | Address (Base URL) |
|---|---|
| the Anthropic API | `https://<PC's Tailscale name>:8792`, such as `https://my-pc.example.ts.net:8792` |
| the OpenAI API | the same with `/v1` |

- **Two switches, both off by default:** "API keys on my other devices" on the API keys page (the door), and "Other
  devices" on each key. A key without it is refused there with 403 `permission_error`.
- **The door** listens on the PC's Tailscale addresses only, and lets in only Tailscale devices (100.64.0.0/10,
  fd7a:115c:a1e0::/48). One Windows Firewall rule, "ClaudeIn API keys", allows port 8792 from Tailscale only, for
  ClaudeIn's program only; the API keys page sets it up (Windows asks once). Nothing is opened to the internet.
- **The certificate** is Tailscale's own for the PC's Tailscale name (`tailscale cert`, from Let's Encrypt), so every
  device trusts it. It needs MagicDNS and HTTPS Certificates switched on in Tailscale's admin page. ClaudeIn asks
  Tailscale for it when the door opens and once a day after; a renewed one is used at once. Getting it puts the
  Tailscale name in the public list of certificates (only the name).
- **Only the `/v1/` addresses**, only API keys (not the local token or pairing codes). `Host` must be the Tailscale name
  or address with the port. A request with an `Origin` header is 403. Wrong keys count per device (blocked for an hour
  after 20), apart from programs on the PC.
- Everything else is as in section 6.
