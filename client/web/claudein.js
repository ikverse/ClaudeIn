// claudein.js: ask Claude through ClaudeIn, from a website open in a browser on the owner's PC.
//
//   import { ClaudeIn } from "./claudein.js";
//   const ci = new ClaudeIn({ app: "my-app", code: "ABCDE-FGH23" });   // the code from "Pair a device" > Website
//   const info = await ci.status();          // Claude Code, the plan's use, this app's use today
//   for await (const e of ci.run({ model: "claude-opus-5-5", system: "Be brief.", prompt: "Hi",
//                                  builtin_tools: [],
//                                  tools: [{ name: "get_notes", description: "Reads the notes.",
//                                            input_schema: { type: "object", properties: {} },
//                                            handler: async (input) => "the notes" }] })) {
//     if (e.type === "text") show(e.delta);
//     if (e.type === "done") finish(e);      // e.ending, e.answer, e.error_kind, ...
//   }
//
// The whole protocol is in docs/protocol.md. No add-ons are needed; it works in any modern browser.
// ClaudeIn not reachable throws ClaudeInUnavailable ("PC not available"). There is never another route to Claude.

export class ClaudeInUnavailable extends Error {
  constructor(message = "PC not available: ClaudeIn isn't running on this PC, or this website isn't paired.") {
    super(message);
    this.name = "ClaudeInUnavailable";
  }
}

export class ClaudeInError extends Error {
  constructor(status, message) {
    super(message);
    this.name = "ClaudeInError";
    this.status = status; // 400 bad request, 401 wrong code, 403 switched off or wrong app, 429 blocked
  }
}

export class ClaudeIn {
  /**
   * @param {object} o
   * @param {string} o.app   the app name it was paired with (its id, such as "my-app", is fine too)
   * @param {string} o.code  the website's pairing code (keep it in this browser only, never on your server)
   * @param {number} [o.port=8791]
   */
  constructor({ app, code, port = 8791 }) {
    this.app = app;
    this.code = code;
    this.base = `http://127.0.0.1:${port}`;
  }

  async _fetch(path, init = {}) {
    const headers = { Authorization: `Bearer ${this.code}`, ...(init.headers || {}) };
    let resp;
    try {
      resp = await fetch(this.base + path, { ...init, headers });
    } catch (e) {
      // ClaudeIn off, the website not paired (the browser hides which), or local network access not allowed
      throw new ClaudeInUnavailable();
    }
    if (!resp.ok) {
      let msg = `ClaudeIn refused the request (${resp.status}).`;
      try { msg = (await resp.json()).error || msg; } catch (_) { /* not JSON */ }
      throw new ClaudeInError(resp.status, msg);
    }
    return resp;
  }

  async _json(path, body) {
    const init = body === undefined ? {} : {
      method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json" },
    };
    return (await this._fetch(path, init)).json();
  }

  /** {"ok", "busy", "queue", "features"}: whether ClaudeIn is up and the code works. */
  check() { return this._json("/check"); }

  /** How things stand: version, busy, claude {state, version, signed_in, plan, email?}, plan_use, app {...}. */
  status() { return this._json("/status"); }

  /** Stops a run (or drops a finished detached run's kept answer). */
  stop(runId) { return this._json(`/runs/${encodeURIComponent(runId)}/stop`, {}); }

  /** Where a detached run stands: {id, state, done, queued_ms, last_seq}. */
  getRun(runId) { return this._json(`/runs/${encodeURIComponent(runId)}`); }

  /**
   * Asks one question. Yields every event ({type: "run" | "working" | "text" | "server_tool" | "tool" | "done", ...})
   * and answers tool calls with each tool's handler. Leaving the loop early stops the run (unless `detach`).
   * A handler returns text, or {text, is_error}, or {content: [...], is_error}; a handler that throws becomes an error
   * answer for Claude.
   */
  async *run({ tools = [], signal, ...spec }) {
    const handlers = new Map(tools.map((t) => [t.name, t.handler]));
    const body = { app: this.app, ...spec,
      tools: tools.map(({ name, description, input_schema }) => ({ name, description, input_schema })) };
    if (!tools.length) delete body.tools;
    const resp = await this._fetch("/runs", {
      method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json" }, signal,
    });
    let runId = null;
    let finished = false;
    try {
      for await (const e of readEvents(resp)) {
        if (e.type === "run") runId = e.id;
        yield e;
        if (e.type === "tool") this._answer(runId, e, handlers.get(e.name));
        if (e.type === "done") { finished = true; return; }
      }
      throw new ClaudeInUnavailable("PC not available: ClaudeIn stopped before answering.");
    } finally {
      if (!finished && runId && !spec.detach) this.stop(runId).catch(() => {});
    }
  }

  /** The events of a detached run after number `after`, then new ones until done. Leaving never stops the run. */
  async *resume(runId, after = 0) {
    const resp = await this._fetch(`/runs/${encodeURIComponent(runId)}/events?after=${Number(after) | 0}`);
    for await (const e of readEvents(resp)) {
      yield e;
      if (e.type === "done") return;
    }
  }

  /** Like run(), but returns only the done event; text deltas go to onText if given. */
  async ask({ onText, ...spec }) {
    for await (const e of this.run(spec)) {
      if (e.type === "text" && onText) onText(e.delta);
      if (e.type === "done") return e;
    }
    throw new ClaudeInUnavailable("PC not available: ClaudeIn stopped before answering.");
  }

  async _answer(runId, e, handler) {
    let answer;
    try {
      if (!handler) throw new Error(`This page has no tool called ${e.name}.`);
      const out = await handler(e.input || {});
      answer = typeof out === "string" ? { text: out, is_error: false } : { is_error: false, ...out };
    } catch (err) {
      answer = { text: String((err && err.message) || err), is_error: true };
    }
    try {
      await this._json(`/runs/${encodeURIComponent(runId)}/tools/${encodeURIComponent(e.id)}`, answer);
    } catch (_) { /* the call timed out or the run ended: nothing to do */ }
  }
}

/** The events of a text/event-stream answer, as objects. */
async function* readEvents(resp) {
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return;
      buf += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, cut);
        buf = buf.slice(cut + 2);
        for (const line of block.split("\n")) {
          if (line.startsWith("data: ")) yield JSON.parse(line.slice(6));
        }
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}
