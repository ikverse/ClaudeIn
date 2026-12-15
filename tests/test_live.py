"""One tiny Haiku question through the real Claude Code. Off by default; it uses a little plan time.

    set CLAUDEIN_LIVE=1 && .venv\\Scripts\\python.exe -m pytest tests\\test_live.py -s

ClaudeIn uses its own Claude login, so sign in once in ClaudeIn first, or also set CLAUDEIN_LIVE_PC_LOGIN=1 to use the
login of the Claude Code installed on this PC instead. (The test folder is a temporary one, so it needs the second.)
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio

from claudein.service import Service

from .conftest import Phone

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(os.environ.get("CLAUDEIN_LIVE") != "1", reason="live test: set CLAUDEIN_LIVE=1")]


@pytest_asyncio.fixture
async def real(home):
    s = Service(home)  # the real Claude Code installed on this PC, through the SDK
    if os.environ.get("CLAUDEIN_LIVE_PC_LOGIN") == "1":
        s.settings.own_login = False  # use this PC's own Claude Code login (ClaudeIn's own login needs a browser sign-in)
    await s.start(use_tls=False, phone_port=0, local_port=0)
    try:
        yield s
    finally:
        await s.stop()


async def test_live_haiku_with_a_tool(real):
    _, code = real.pair("Signal Lab", "Phone")
    p = Phone(f"http://127.0.0.1:{real.phone_port}", code)
    tool = {"name": "secret_word", "description": "Gives the secret word.",
            "input_schema": {"type": "object", "properties": {}}}
    try:
        events = await p.ask(
            {"model": "claude-haiku-5-5", "system": "Answer in one word.", "max_budget_usd": 0.5,
             "prompt": "Call the secret_word tool, then reply with only the word it gives.",
             "tools": [tool], "builtin_tools": []},
            on_tool=lambda e: {"text": "pelican", "is_error": False})
    finally:
        await p.close()
    done = events[-1]
    print({k: v for k, v in done.items() if k != "answer"}, "answer:", done["answer"])
    assert any(e["type"] == "tool" for e in events)
    assert done["ending"] == "done"
    assert "pelican" in done["answer"].lower()
    assert done["usage"]["output"] > 0
    assert real.claude.signed_in is True and real.claude.state == "ok"


def tiny_pdf(words: str) -> bytes:
    """A one-page PDF with [words] on it, made by hand (no PDF library needed)."""
    stream = f"BT /F1 24 Tf 72 720 Td ({words}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


async def test_live_api_key_with_a_pdf(real):
    """Phase 10a: Anthropic's own library, a ClaudeIn API key, and a PDF, through the real Claude Code."""
    import base64

    anthropic = pytest.importorskip("anthropic")
    _, key = real.pair_key("Live Check", "claude-haiku-5-5")
    client = anthropic.AsyncAnthropic(api_key=key, base_url=f"http://127.0.0.1:{real.local_port}", max_retries=0)
    pdf = base64.b64encode(tiny_pdf("The secret word is pelican.")).decode()
    msg = await client.messages.create(model="claude-haiku-5-5", max_tokens=50, messages=[{"role": "user", "content": [
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf}},
        {"type": "text", "text": "Reply with only the secret word in the document."}]}])
    print(msg.stop_reason, msg.usage, msg.content)
    assert msg.stop_reason == "end_turn" and "pelican" in msg.content[0].text.lower()
