"""chat.py — the catch-all guarded agent (port of Jarvis's agent.py).

A tool-using loop that can READ files and SEARCH the web to answer, but is
deliberately incapable of destructive or outbound actions. There is NO shell,
NO write outside the work sandbox, and NO agent-chosen outbound fetch, so a
prompt injection hidden in a file or page it reads cannot delete, move,
overwrite, exfiltrate, or send anything.

Live (Max-plan / claude-code) backend — the only backend in production:
  - The agent gets Read/Glob/Grep + WebSearch via brain.agent(), which runs
    every loop with --permission-mode manual (deny-by-default) plus the
    _AGENT_DENY deny list (Bash/Write/Edit/… AND WebFetch).
  - WebFetch is intentionally absent: native Read is unconfined over $HOME, so
    combining it with an agent-chosen outbound GET would form the lethal
    trifecta. WebSearch (curated results, no model-chosen URL) leaves no
    reliable exfil path. See tests/test_tool_lock.py.

Legacy API backend (needs credits; not used in production) — the code below
also carries the older custom tool loop (_run_tool) with a realpath-resolved
read-root allowlist, a credential/secret denylist, an SSRF-guarded web_fetch,
and a work-sandbox-only write tool. Those guards run ONLY on that dead path.

Plain conversational messages need no tools: the model just answers, with
per-chat history in context.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.parse
from pathlib import Path

import httpx

from .. import catalog_help, log
from ..config import WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.chat")

MAX_TOOL_OUTPUT = 8000  # chars returned to the model per tool call
MAX_READ_BYTES = 256_000  # cap a single file read
MAX_FETCH_BYTES = 1_500_000  # cap a web response body

# Directories that are NEVER readable even under "whole home" (credential /
# secret stores, not documents). Checked as realpath prefixes under HOME.
_DENIED_DIRS = [
    ".ssh", ".aws", ".gnupg", ".kube", ".docker",
    ".config/gcloud", ".config/gh", ".config/gh-copilot",
    "Library/Keychains", "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
    "Library/Application Support/BraveSoftware",
    "Library/Containers/com.apple.Safari",
    "Library/Safari",
]
# Filenames / suffixes that are never readable.
_DENIED_NAMES = {
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials", ".netrc",
    ".pgpass", "login data", "cookies", "cookies.sqlite", "key3.db", "key4.db",
    "logins.json", ".env", ".env.local",
}
_DENIED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keychain", ".keychain-db", ".env")


# ---------------------------------------------------------------- path safety


def _allowed_roots(ctx: Context) -> list[str]:
    roots = ctx.extras.get("autonomy", {}).get("file_read_roots", ["~"]) or ["~"]
    out = []
    for r in roots:
        try:
            out.append(os.path.realpath(os.path.expanduser(str(r))))
        except OSError:
            continue
    return out or [os.path.realpath(os.path.expanduser("~"))]


def _is_denied(real: str) -> bool:
    """True if the realpath is inside a denied dir or matches a denied name."""
    home = os.path.realpath(str(Path.home()))
    for d in _DENIED_DIRS:
        denied_root = os.path.realpath(os.path.join(home, d))
        if real == denied_root or real.startswith(denied_root + os.sep):
            return True
    name = os.path.basename(real).lower()
    if name in _DENIED_NAMES:
        return True
    if name.endswith(_DENIED_SUFFIXES):
        return True
    return False


def _safe_read_path(path: str, roots: list[str]) -> str:
    """Resolve `path`, confirm it is under an allowed root and not denied.
    Returns the realpath or raises PermissionError."""
    real = os.path.realpath(os.path.expanduser(path))
    if not any(real == r or real.startswith(r + os.sep) for r in roots):
        raise PermissionError(f"path is outside the allowed folders: {path}")
    if _is_denied(real):
        raise PermissionError(f"that path is in a protected (credentials) area: {path}")
    return real


def _clip(s: str) -> str:
    return s if len(s) <= MAX_TOOL_OUTPUT else s[:MAX_TOOL_OUTPUT] + "\n…(truncated)"


# ------------------------------------------------------- tool implementations
# All sync (run via ctx.tasks.run_sync) except web_fetch which is async httpx.


def _tool_list_dir(path: str, roots: list[str]) -> str:
    real = _safe_read_path(path or "~", roots)
    if not os.path.isdir(real):
        return f"Not a directory: {path}"
    entries = []
    try:
        for name in sorted(os.listdir(real))[:500]:
            full = os.path.join(real, name)
            if _is_denied(os.path.realpath(full)):
                continue
            tag = "/" if os.path.isdir(full) else ""
            try:
                size = "" if tag else os.path.getsize(full)
            except OSError:
                size = ""
            entries.append(f"{name}{tag}\t{size}")
    except OSError as e:
        return f"Could not list {path}: {e}"
    return _clip(f"{real}:\n" + "\n".join(entries))


def _tool_read_file(path: str, roots: list[str]) -> str:
    real = _safe_read_path(path, roots)
    if not os.path.isfile(real):
        return f"Not a file: {path}"
    try:
        with open(real, "rb") as f:
            raw = f.read(MAX_READ_BYTES + 1)
    except OSError as e:
        return f"Could not read {path}: {e}"
    if b"\x00" in raw[:4096]:
        return f"(binary file, {os.path.getsize(real)} bytes — not shown)"
    text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
    if len(raw) > MAX_READ_BYTES:
        text += "\n…(file truncated)"
    return _clip(text)


def _tool_write_note(name: str, content: str) -> str:
    """Write text ONLY into the ymir work sandbox (config.WORK)."""
    safe_name = os.path.basename(name) or "note.txt"
    WORK.mkdir(parents=True, exist_ok=True)
    dest = WORK / safe_name
    real = os.path.realpath(str(dest))
    if not real.startswith(os.path.realpath(str(WORK)) + os.sep):
        return "Refused: notes can only be written inside the work sandbox."
    try:
        dest.write_text(content)
    except OSError as e:
        return f"Could not write note: {e}"
    return f"Saved note to {dest}"


def _host_is_blocked(url: str) -> bool:
    """Blocking DNS check — call via run_sync. Fail closed."""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
        if host == "localhost":
            return False  # local apps are harmless
        infos = socket.getaddrinfo(host, None)
        for _fam, _t, _p, _c, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_link_local or ip.is_loopback or ip.is_multicast or ip.is_reserved:
                return True
        return False
    except Exception:  # noqa: BLE001 — unresolvable == blocked
        return True


async def _tool_web_fetch(url: str, ctx: Context) -> str:
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return "Only http(s) URLs are supported."
    if await ctx.tasks.run_sync(_host_is_blocked, url):
        return "That host is blocked (link-local/internal addresses are not allowed)."
    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Ymir/1.0 (+personal assistant)"},
        ) as client:
            r = await client.get(url)
    except httpx.HTTPError as e:
        return f"Could not fetch: {e}"
    ctype = r.headers.get("content-type", "")
    text = r.content[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
    if "html" in ctype.lower() or "<html" in text[:2000].lower():
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
    return _clip(text)


TOOLS = [
    {
        "name": "list_dir",
        "description": "List the contents of a directory in the user's allowed folders.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory path, e.g. ~/Documents"}},
            "required": [],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file's contents (truncated if large). Allowed folders only; credential files are blocked.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_note",
        "description": "Save a text note into Ymir's work sandbox — the ONLY place Ymir can write.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "content": {"type": "string"}},
            "required": ["name", "content"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch a public http(s) URL with a GET and return its text.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
]

_SYSTEM = """You are Ymir, a capable personal assistant replying to ONE user over iMessage or a small phone web app.

For plain conversation, just answer — no tools needed. When a question is about the user's files or something on the web, use the tools to ground your answer in real data instead of guessing.

Hard limits (enforced by the system, so don't try to work around them):
- You CANNOT delete, move, rename, overwrite, email, post, send messages, run shell commands, or open apps. Your only write access is the work sandbox note tool.
- Credential/secret files (.ssh, keychains, browser cookies, .env, *.pem/*.key, cloud creds) are blocked even inside allowed folders.
- If the user asks for something destructive or outbound, DO NOT claim you did it. Explain exactly what you would do and tell them to confirm and run it themselves, or to use the Mac remote-control mode.

Style: these are text messages, so write like a person texting: short, plain words, contractions, no markdown, no headers, no bullet lists unless the user actually asks for a list. Never open with assistant-speak ("Certainly!", "I'd be happy to", "Great question"). When you reference a file, give its path. If you're not sure of something, say so plainly. Stop and answer once you have enough; don't over-search.

STYLE RULE (hard): never use an em dash (—) or en dash (–) anywhere in your output. Use a comma, colon, semicolon, or period instead. Write number ranges with 'to' or a hyphen. Never use the "not X, but Y" construction."""


def _system(ctx: Context) -> str:
    """The system prompt for this call: the fixed rules above, plus a compact
    summary of what the REST of Ymir can do.

    Why the catch-all of all places needs it: routing lands roughly two thirds
    of every message here, and this prompt used to describe an assistant with
    four tools and no notion that 133 other intents existed. So a message a
    real handler owns got a generic answer, and the owner walked away never
    learning the capability was there. With the summary the model can name the
    words to text instead.

    Two properties are load-bearing and both come from `catalog_help`:

      * BOUNDED. The block is family level and capped at
        `catalog_help.SUMMARY_MAX_CHARS`, following the precedent
        `skills.index_block` set for the other thing that rides every message.
        A catalog that doubles has to show up as a bigger "+N more", never as
        a bigger prompt.
      * REAL. It is generated from the live catalog the dispatcher published
        on the Context, and the header tells the model to offer nothing that
        is not listed, so this cannot become a source of invented features.

    Best-effort: with no catalog (a surface built without a Dispatcher) the
    prompt is byte-for-byte what it always was.
    """
    try:
        summary = catalog_help.capability_summary(
            list(getattr(ctx, "catalog", None) or ()))
    except Exception as e:  # noqa: BLE001 — an answer beats a capability hint
        _log.warning("capability summary skipped: %s", e)
        return _SYSTEM
    return f"{_SYSTEM}\n\n{summary}" if summary else _SYSTEM


class ChatPlugin(Plugin):
    name = "chat"
    intents = ("chat",)
    description = (
        "General chat, questions, and anything no other intent covers — has"
        " file-read, note-writing and web-fetch tools."
    )
    timeout = 300.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        roots = _allowed_roots(ctx)
        system = _system(ctx)

        history = ctx.memory.history(msg.chat_id)
        # the dispatcher already recorded this inbound message — don't double it
        if history and history[-1].get("role") == "user" and history[-1].get("content") == msg.text:
            history = history[:-1]

        intro = msg.text or "(no text)"
        if msg.attachments:
            intro += "\n\nThe user attached these files (you may read them): " + ", ".join(
                msg.attachments
            )

        # Max-plan backend: use claude's own native agentic loop (Read/Grep/
        # WebSearch/WebFetch, sandboxed to the user's home) instead of the
        # API tool loop, which needs credits.
        if ctx.brain.cc:
            # Read is Claude Code's native, home-scoped file read; pairing it with
            # an agent-chosen outbound WebFetch would be the lethal trifecta
            # (untrusted file/web content + private files + exfil channel). Browse
            # via WebSearch only (curated results, no model-chosen URL); brain.agent
            # then selects _AGENT_DENY, denying WebFetch/Bash/Write.
            answer = await ctx.brain.agent(
                intro, system=system,
                tools=["Read", "Glob", "Grep", "WebSearch"],
                history=history,
            )
            return Reply(text=answer or "(no reply)")

        messages: list = history[-16:] + [{"role": "user", "content": intro}]

        max_steps = max(1, ctx.config.limits.agent_max_steps)
        for step in range(max_steps):
            data = await ctx.brain._call(
                ctx.config.models.reasoning,
                messages,
                system=system,
                tools=TOOLS,
                max_tokens=2048,
            )
            content = data.get("content", []) or []
            messages.append({"role": "assistant", "content": content})

            if data.get("stop_reason") != "tool_use":
                texts = [b.get("text", "") for b in content if b.get("type") == "text"]
                return Reply(text="\n".join(t for t in texts if t).strip() or "(no reply)")

            results = []
            for block in content:
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name")
                args = block.get("input", {}) or {}
                out = await self._run_tool(name, args, roots, ctx)
                _log.info("tool %s", log.kv(step=step + 1, name=name, chat=msg.chat_id[:24]))
                results.append(
                    {"type": "tool_result", "tool_use_id": block.get("id"), "content": out}
                )
            messages.append({"role": "user", "content": results})

        return Reply(text="I looked into it but ran out of steps. Try narrowing the request.")

    async def _run_tool(self, name: str, args: dict, roots: list[str], ctx: Context) -> str:
        try:
            if name == "list_dir":
                return await ctx.tasks.run_sync(_tool_list_dir, args.get("path", "~"), roots)
            if name == "read_file":
                return await ctx.tasks.run_sync(_tool_read_file, args["path"], roots)
            if name == "write_note":
                return await ctx.tasks.run_sync(
                    _tool_write_note, args.get("name", "note.txt"), args.get("content", "")
                )
            if name == "web_fetch":
                return await _tool_web_fetch(args["url"], ctx)
            return f"Unknown tool: {name}"
        except PermissionError as e:
            return f"Blocked: {e}"
        except KeyError as e:
            return f"Missing required argument: {e}"
        except Exception as e:  # noqa: BLE001 — a tool must never crash the loop
            return f"Tool error: {e}"
