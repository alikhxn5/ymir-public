"""icloud.py — iCloud Drive files + Apple Calendar/Reminders/Notes.

New in Ymir (no Jarvis equivalent). A small tool-use loop over:
  - iCloud Drive (~/Library/Mobile Documents/com~apple~CloudDocs): list,
    search, read (PyMuPDF for PDFs, plain text otherwise) — the model
    summarizes what it reads. All paths are realpath-confined to the Drive.
  - Calendar / Reminders / Notes READS via osascript (AppleScript), run off
    the loop with generous timeouts. If macOS Automation permission is
    missing, the error reply names the System Settings path instead of
    failing cryptically.
  - WRITES gate through ctx.approvals.ask when autonomy.approve_outbound is
    true (the default): create event / create reminder, plus iCloud Drive
    writes (write_file / append_file / create_folder) and create_note.
    Drive writes are realpath-confined to the CloudDocs root — the parent is
    resolved (following symlinks) and the joined target re-checked, so neither
    a symlinked parent nor a ``..`` leaf can escape. An icloud.write_enabled
    config flag (default true) is a kill-switch; approval applies regardless.

Model-supplied strings are always passed to osascript as argv items
(`item N of argv`), never formatted into the script body.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from .. import log
from ..events import Message, Reply
from ._desktop import _osa
from .base import Context, Plugin

_log = log.get("plugins.icloud")

ICLOUD = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"

MAX_TOOL_OUTPUT = 8000
MAX_READ_CHARS = 20_000
MAX_WALK_ENTRIES = 20_000
_OSA_TIMEOUT = 90.0  # Calendar/Notes can be slow with big libraries

_SKIP_DIRS = {".Trash", ".tmp", "__pycache__", "node_modules", ".git"}


class AutomationDenied(Exception):
    def __init__(self, app: str):
        super().__init__(app)
        self.app = app


def _perm_hint(app: str) -> str:
    return (
        f"I can't read {app} yet — macOS Automation permission is missing. "
        f"Grant it in System Settings > Privacy & Security > Automation > "
        f"(the app running Ymir) > {app}, then ask again."
    )


def _clip(s: str) -> str:
    return s if len(s) <= MAX_TOOL_OUTPUT else s[:MAX_TOOL_OUTPUT] + "\n…(truncated)"


# ------------------------------------------------------------------- drive


def _safe_drive_path(path: str) -> str:
    """Resolve a path relative to the iCloud Drive root; refuse escapes.

    realpath() resolves symlinks and ``..`` components, so a target that
    resolves outside the CloudDocs root (including via a symlink) is rejected.
    """
    p = (path or "").strip().lstrip("/")
    real = os.path.realpath(str(ICLOUD / p)) if p else os.path.realpath(str(ICLOUD))
    root = os.path.realpath(str(ICLOUD))
    if not (real == root or real.startswith(root + os.sep)):
        raise PermissionError(f"path escapes iCloud Drive: {path}")
    return real


def _safe_write_target(path: str) -> str:
    """Like _safe_drive_path but for a file/folder we intend to create.

    The final component may not exist yet, so realpath() alone can't resolve
    it. We confine the *parent* (which must resolve inside CloudDocs) and then
    re-confine the joined result, so neither a symlinked parent nor a ``..`` in
    the leaf can escape the root.
    """
    p = (path or "").strip().lstrip("/")
    if not p:
        raise PermissionError("empty iCloud Drive path")
    root = os.path.realpath(str(ICLOUD))
    parent_rel, leaf = os.path.split(p)
    if leaf in ("", ".", ".."):
        raise PermissionError(f"invalid iCloud Drive path: {path}")
    parent_real = _safe_drive_path(parent_rel)  # confines + resolves symlinks
    real = os.path.realpath(os.path.join(parent_real, leaf))
    if not (real == root or real.startswith(root + os.sep)):
        raise PermissionError(f"path escapes iCloud Drive: {path}")
    # If the target already exists as a symlink, its realpath was checked
    # above; if it points outside we already raised.
    return real


_MAX_WRITE_BYTES = 5_000_000  # cap model-authored writes to 5 MB


def _drive_write(path: str, content: str) -> str:
    """Create or overwrite a text file in iCloud Drive (confined)."""
    real = _safe_write_target(path)
    if os.path.isdir(real):
        return f"Refusing to overwrite a folder: {path}"
    data = (content or "").encode("utf-8")
    if len(data) > _MAX_WRITE_BYTES:
        return f"Refusing to write {len(data)} bytes (> {_MAX_WRITE_BYTES} limit)."
    existed = os.path.exists(real)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "wb") as f:
        f.write(data)
    rel = os.path.relpath(real, str(ICLOUD))
    verb = "Overwrote" if existed else "Wrote"
    return f"{verb} {len(data)} bytes to iCloud Drive/{rel}."


def _drive_append(path: str, text: str) -> str:
    """Append text to a file in iCloud Drive (confined). Creates it if absent."""
    real = _safe_write_target(path)
    if os.path.isdir(real):
        return f"Refusing to append to a folder: {path}"
    data = (text or "").encode("utf-8")
    existing = os.path.getsize(real) if os.path.isfile(real) else 0
    if existing + len(data) > _MAX_WRITE_BYTES:
        return f"Refusing to append — file would exceed the {_MAX_WRITE_BYTES}-byte limit."
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "ab") as f:
        f.write(data)
    rel = os.path.relpath(real, str(ICLOUD))
    return f"Appended {len(data)} bytes to iCloud Drive/{rel}."


def _drive_mkdir(path: str) -> str:
    """Create a folder (and parents) in iCloud Drive (confined)."""
    real = _safe_write_target(path)
    if os.path.isfile(real):
        return f"A file already exists at that path: {path}"
    existed = os.path.isdir(real)
    os.makedirs(real, exist_ok=True)
    rel = os.path.relpath(real, str(ICLOUD))
    return (
        f"Folder already exists: iCloud Drive/{rel}."
        if existed
        else f"Created folder iCloud Drive/{rel}."
    )


def _drive_list(path: str) -> str:
    real = _safe_drive_path(path)
    if not os.path.isdir(real):
        return f"Not a folder in iCloud Drive: {path or '/'}"
    entries = []
    try:
        for name in sorted(os.listdir(real))[:500]:
            if name.startswith(".") and not name.endswith(".icloud"):
                continue
            full = os.path.join(real, name)
            if name.endswith(".icloud"):
                # ".<name>.icloud" placeholder: file exists in iCloud, not local
                entries.append(f"{name[1:-7]}\t(in iCloud, not downloaded)")
                continue
            tag = "/" if os.path.isdir(full) else ""
            try:
                size = "" if tag else os.path.getsize(full)
            except OSError:
                size = ""
            entries.append(f"{name}{tag}\t{size}")
    except OSError as e:
        return f"Could not list {path or '/'}: {e}"
    rel = os.path.relpath(real, str(ICLOUD))
    return _clip(f"iCloud Drive/{'' if rel == '.' else rel}:\n" + "\n".join(entries))


def _drive_search(query: str) -> str:
    q = (query or "").lower()
    if not q:
        return "Provide a non-empty query."
    hits: list[str] = []
    walked = 0
    for dirpath, dirnames, filenames in os.walk(str(ICLOUD)):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            walked += 1
            if walked > MAX_WALK_ENTRIES or len(hits) >= 60:
                break
            name = fn[1:-7] if fn.endswith(".icloud") else fn
            if q in name.lower():
                rel = os.path.relpath(os.path.join(dirpath, name), str(ICLOUD))
                suffix = "  (in iCloud, not downloaded)" if fn.endswith(".icloud") else ""
                hits.append(rel + suffix)
        if walked > MAX_WALK_ENTRIES or len(hits) >= 60:
            break
    return _clip("\n".join(hits)) if hits else f"No iCloud Drive files matching {query!r}."


def _read_pdf(real: str) -> str:
    import fitz  # PyMuPDF — imported lazily; only needed for PDFs

    parts: list[str] = []
    total = 0
    with fitz.open(real) as doc:
        for page in doc:
            t = page.get_text()
            parts.append(t)
            total += len(t)
            if total > MAX_READ_CHARS:
                break
    text = "".join(parts)[:MAX_READ_CHARS]
    return text.strip() or "(PDF contains no extractable text)"


def _drive_read(path: str) -> str:
    real = _safe_drive_path(path)
    if not os.path.exists(real):
        # maybe it's an undownloaded ".<name>.icloud" placeholder
        d, base = os.path.split(real)
        if os.path.exists(os.path.join(d, f".{base}.icloud")):
            return (
                f"'{path}' is in iCloud but not downloaded to this Mac. "
                "Open it once (or enable Keep Downloaded) and try again."
            )
        return f"Not found in iCloud Drive: {path}"
    if not os.path.isfile(real):
        return f"Not a file: {path}"
    if real.lower().endswith(".pdf"):
        return _clip(_read_pdf(real))
    try:
        with open(real, "rb") as f:
            raw = f.read(MAX_READ_CHARS * 4)
    except OSError as e:
        return f"Could not read {path}: {e}"
    if b"\x00" in raw[:4096]:
        return f"(binary file, {os.path.getsize(real)} bytes — can only read text and PDF)"
    return _clip(raw.decode("utf-8", errors="replace")[:MAX_READ_CHARS])


# --------------------------------------------------- AppleScript (reads)


def _osa_app(app: str, script: str, *args: str) -> str:
    """Run an AppleScript against `app`; map permission errors to a hint.
    BLOCKING — call via run_sync."""
    ok, out = _osa(script, *args, timeout=_OSA_TIMEOUT)
    if ok:
        return out
    low = (out or "").lower()
    if "-1743" in out or "not authorized" in low or "not allowed to send" in low:
        raise AutomationDenied(app)
    raise RuntimeError(out or f"AppleScript to {app} failed")


_CAL_EVENTS = """on run argv
  set daysAhead to (item 1 of argv) as integer
  set startDate to current date
  set endDate to startDate + daysAhead * days
  set out to {}
  tell application "Calendar"
    repeat with cal in calendars
      set evs to (every event of cal whose start date is greater than or equal to startDate and start date is less than or equal to endDate)
      repeat with ev in evs
        set end of out to (name of cal) & " | " & (summary of ev) & " | " & ((start date of ev) as string)
      end repeat
    end repeat
  end tell
  set text item delimiters to linefeed
  return out as string
end run"""

_REMINDERS = """on run argv
  set out to {}
  tell application "Reminders"
    repeat with l in lists
      repeat with r in (reminders of l whose completed is false)
        set d to ""
        try
          set d to " (due " & ((due date of r) as string) & ")"
        end try
        set end of out to (name of l) & " | " & (name of r) & d
      end repeat
    end repeat
  end tell
  set text item delimiters to linefeed
  return out as string
end run"""

_NOTES_LIST = """on run argv
  set maxN to (item 1 of argv) as integer
  set out to {}
  tell application "Notes"
    set c to count of notes
    if c > maxN then set c to maxN
    repeat with i from 1 to c
      set end of out to (name of note i)
    end repeat
  end tell
  set text item delimiters to linefeed
  return out as string
end run"""

_NOTE_READ = """on run argv
  tell application "Notes"
    set n to first note whose name is (item 1 of argv)
    return plaintext of n
  end tell
end run"""

# ------------------------------------------------ AppleScript (gated writes)

# Date built from numeric argv components; day set to 1 first so month
# assignment can't roll over (e.g. setting Feb while day is 31).
_SET_DATE = """  set d to current date
  set time of d to 0
  set day of d to 1
  set year of d to (item {y} of argv) as integer
  set month of d to (item {mo} of argv) as integer
  set day of d to (item {dd} of argv) as integer
  set hours of d to (item {hh} of argv) as integer
  set minutes of d to (item {mi} of argv) as integer"""

_CREATE_EVENT = f"""on run argv
{_SET_DATE.format(y=2, mo=3, dd=4, hh=5, mi=6)}
  set dur to (item 7 of argv) as integer
  tell application "Calendar"
    if (item 8 of argv) is "" then
      set cal to first calendar whose writable is true
    else
      set cal to calendar (item 8 of argv)
    end if
    tell cal to make new event with properties {{summary:(item 1 of argv), start date:d, end date:d + dur * minutes}}
    return "created in calendar " & (name of cal)
  end tell
end run"""

_CREATE_REMINDER = """on run argv
  tell application "Reminders"
    if (item 2 of argv) is "" then
      set l to default list
    else
      set l to list (item 2 of argv)
    end if
    tell l to make new reminder with properties {name:(item 1 of argv)}
    return "created in list " & (name of l)
  end tell
end run"""

_CREATE_REMINDER_DUE = f"""on run argv
{_SET_DATE.format(y=3, mo=4, dd=5, hh=6, mi=7)}
  tell application "Reminders"
    if (item 2 of argv) is "" then
      set l to default list
    else
      set l to list (item 2 of argv)
    end if
    tell l to make new reminder with properties {{name:(item 1 of argv), due date:d}}
    return "created in list " & (name of l)
  end tell
end run"""


_CREATE_NOTE = """on run argv
  tell application "Notes"
    make new note with properties {name:(item 1 of argv), body:(item 2 of argv)}
    return "created"
  end tell
end run"""


def _html_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _body_to_html(body: str) -> str:
    """Render a plain-text note body as Notes-friendly HTML (one div per line)."""
    lines = (body or "").split("\n")
    return "".join(f"<div>{_html_escape(ln)}</div>" if ln else "<div><br></div>" for ln in lines)


def _parse_when(when: str) -> datetime:
    """Accept 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD' (-> 09:00)."""
    w = (when or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(w, fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=9)
            return dt
        except ValueError:
            continue
    raise ValueError(f"could not parse date/time {when!r} — use YYYY-MM-DD HH:MM")


def _date_args(dt: datetime) -> list[str]:
    return [str(dt.year), str(dt.month), str(dt.day), str(dt.hour), str(dt.minute)]


# -------------------------------------------------------------------- tools

TOOLS = [
    {"name": "list_files",
     "description": "List a folder in the user's iCloud Drive (path relative to the Drive root; empty for the root).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []}},
    {"name": "search_files",
     "description": "Find iCloud Drive files by name.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_file",
     "description": "Read a text file or PDF from iCloud Drive (path relative to the Drive root). Use this before summarizing.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "calendar_events",
     "description": "List Apple Calendar events for the next N days (default 7).",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}}, "required": []}},
    {"name": "list_reminders",
     "description": "List all incomplete Apple Reminders with due dates.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "list_notes",
     "description": "List the titles of the most recent Apple Notes.",
     "input_schema": {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": []}},
    {"name": "read_note",
     "description": "Read the plain text of an Apple Note by its exact title.",
     "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}},
    {"name": "create_event",
     "description": "Create an Apple Calendar event (asks the user for approval first).",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"},
         "start": {"type": "string", "description": "YYYY-MM-DD HH:MM (24h) or YYYY-MM-DD"},
         "duration_minutes": {"type": "integer", "description": "default 60"},
         "calendar": {"type": "string", "description": "calendar name; empty = first writable"},
     }, "required": ["title", "start"]}},
    {"name": "create_reminder",
     "description": "Create an Apple Reminder (asks the user for approval first).",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "due": {"type": "string", "description": "optional YYYY-MM-DD HH:MM or YYYY-MM-DD"},
         "list": {"type": "string", "description": "list name; empty = default list"},
     }, "required": ["name"]}},
    {"name": "write_file",
     "description": "Create or overwrite a text file in iCloud Drive (path relative to the Drive root; parent folders are created). Asks the user for approval first.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "path relative to the iCloud Drive root"},
         "content": {"type": "string"},
     }, "required": ["path", "content"]}},
    {"name": "append_file",
     "description": "Append text to a file in iCloud Drive (path relative to the Drive root; creates the file if missing). Asks the user for approval first.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "path relative to the iCloud Drive root"},
         "text": {"type": "string"},
     }, "required": ["path", "text"]}},
    {"name": "create_folder",
     "description": "Create a folder in iCloud Drive (path relative to the Drive root; parents are created). Asks the user for approval first.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "path relative to the iCloud Drive root"},
     }, "required": ["path"]}},
    {"name": "create_note",
     "description": "Create a new Apple Note with a title and body. Asks the user for approval first.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"},
         "body": {"type": "string"},
     }, "required": ["title"]}},
]

_SYSTEM = """You are Ymir handling the user's iCloud world: iCloud Drive files, Apple Calendar, Reminders, and Notes.

Use the tools to look things up before answering; when asked to summarize a file or note, read it first and then summarize in your own words. Writing files/folders/notes and creating events/reminders requires user approval — the system handles the confirmation, just call the tool. File writes are confined to the iCloud Drive; use paths relative to its root.

Style: concise, plain text (no markdown) — replies are text messages. Give file paths relative to the iCloud Drive root. Stop once you have what you need."""


# System prompt for the Max-plan (claude-code) path, which uses Claude's own
# tools (Read/Glob/Grep/Bash) instead of the custom API tools above.
_CC_SYSTEM = (
    "You are Ymir handling the user's iCloud world on their own Mac, from a"
    " text they sent you.\n\n"
    "The user's iCloud Drive is at:\n"
    "  ~/Library/Mobile Documents/com~apple~CloudDocs\n"
    "Use your Read / Glob / Grep tools to list, search, read, and summarize"
    " files there. For Apple Calendar, Reminders, and Notes, use Bash to run"
    " `osascript` (AppleScript) — e.g. tell application \"Calendar\" / \"Reminders\""
    " / \"Notes\". If an Apple app command fails with a -1743 / not-authorized"
    " error, tell the user to grant Automation permission in System Settings >"
    " Privacy & Security > Automation.\n\n"
    "You may read freely. For writes (create/edit a Drive file, make a Note,"
    " create a Calendar event or Reminder) just do it — the user has authorized"
    " you to act on their own iCloud. Keep Drive writes inside the CloudDocs"
    " folder. For a genuinely destructive action the user did NOT clearly ask"
    " for (deleting many files, wiping a folder), stop and describe it instead."
    " Never touch their secrets, keychain, or SSH keys.\n\n"
    "When done, reply concisely in plain text (no markdown) — it's a text"
    " message. Give Drive paths relative to the iCloud Drive root."
)


class ICloudPlugin(Plugin):
    name = "icloud"
    intents = ("icloud",)
    description = (
        "iCloud Drive files, Apple Calendar/Reminders/Notes — list, read,"
        " search, summarize; write files/folders/notes and create"
        " events/reminders (gated)."
    )
    timeout = 300.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        if not ICLOUD.is_dir():
            return Reply(text="iCloud Drive isn't available on this Mac (is iCloud Drive enabled in System Settings > Apple ID?).")

        history = ctx.memory.history(msg.chat_id)
        if history and history[-1].get("role") == "user" and history[-1].get("content") == msg.text:
            history = history[:-1]

        # Max-plan backend: use Claude's native tool loop (Read/Glob/Grep/Bash).
        # The raw API tool loop below needs API credits (brain._call) and can't
        # run on the subscription, so on the cc backend we drive iCloud through
        # claude -p pointed at the CloudDocs folder + osascript for the Apple apps.
        if ctx.brain.cc:
            req = msg.text or "(no text)"
            if msg.attachments:
                req += "\n\n[user attached: " + ", ".join(msg.attachments) + "]"
            # Read-only over the user's iCloud files. WebFetch is dropped: iCloud
            # Drive contents are untrusted (shared/downloaded docs) and pairing
            # that + native Read with an agent-chosen outbound GET is the lethal
            # trifecta. Bash is dropped too — brain.agent denies it via _EXEC_DENY
            # regardless, so listing it was dead and misleading. Dropping WebFetch
            # flips brain.agent to _AGENT_DENY, denying the exfil channel.
            answer = await ctx.brain.agent(
                req, system=_CC_SYSTEM,
                tools=["Read", "Glob", "Grep"],
                history=history, chat_id=msg.chat_id,
            )
            return Reply(text=answer or "(no reply)")

        messages: list = history[-8:] + [{"role": "user", "content": msg.text or "(no text)"}]

        max_steps = max(1, ctx.config.limits.agent_max_steps)
        for step in range(max_steps):
            data = await ctx.brain._call(
                ctx.config.models.reasoning,
                messages,
                system=_SYSTEM,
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
                out = await self._run_tool(name, args, msg, ctx)
                _log.info("tool %s", log.kv(step=step + 1, name=name, chat=msg.chat_id[:24]))
                results.append(
                    {"type": "tool_result", "tool_use_id": block.get("id"), "content": out}
                )
            messages.append({"role": "user", "content": results})

        return Reply(text="I ran out of steps before finishing — try a narrower request.")

    async def _run_tool(self, name: str, args: dict, msg: Message, ctx: Context) -> str:
        run = ctx.tasks.run_sync
        try:
            if name == "list_files":
                return await run(_drive_list, args.get("path", ""))
            if name == "search_files":
                return await run(_drive_search, args["query"])
            if name == "read_file":
                return await run(_drive_read, args["path"])
            if name == "calendar_events":
                days = max(1, min(int(args.get("days", 7) or 7), 90))
                out = await run(_osa_app, "Calendar", _CAL_EVENTS, str(days))
                return _clip(out) or f"No events in the next {days} days."
            if name == "list_reminders":
                out = await run(_osa_app, "Reminders", _REMINDERS)
                return _clip(out) or "No incomplete reminders."
            if name == "list_notes":
                limit = max(1, min(int(args.get("limit", 30) or 30), 100))
                out = await run(_osa_app, "Notes", _NOTES_LIST, str(limit))
                return _clip(out) or "No notes."
            if name == "read_note":
                out = await run(_osa_app, "Notes", _NOTE_READ, args["title"])
                return _clip(out) or "(empty note)"
            if name == "create_event":
                return await self._create_event(args, msg, ctx)
            if name == "create_reminder":
                return await self._create_reminder(args, msg, ctx)
            if name == "write_file":
                return await self._write_file(args, msg, ctx)
            if name == "append_file":
                return await self._append_file(args, msg, ctx)
            if name == "create_folder":
                return await self._create_folder(args, msg, ctx)
            if name == "create_note":
                return await self._create_note(args, msg, ctx)
            return f"Unknown tool: {name}"
        except AutomationDenied as e:
            return _perm_hint(e.app)
        except PermissionError as e:
            return f"Blocked: {e}"
        except KeyError as e:
            return f"Missing required argument: {e}"
        except Exception as e:  # noqa: BLE001 — a tool must never crash the loop
            return f"Tool error: {e}"

    # ------------------------------------------------------------- writes

    def _write_enabled(self, ctx: Context) -> bool:
        """icloud.write_enabled (default True). Kill-switch for all writes;
        approval still applies independently when enabled."""
        return bool(ctx.extras.get("icloud", {}).get("write_enabled", True))

    async def _approved(self, prompt: str, msg: Message, ctx: Context) -> bool:
        """Outbound-write gate: autonomy.approve_outbound (default True)."""
        if not ctx.extras.get("autonomy", {}).get("approve_outbound", True):
            return True
        if ctx.approvals is None:
            return False  # can't ask -> fail safe
        return await ctx.approvals.ask(msg.chat_id, prompt, ctx.notify)

    async def _create_event(self, args: dict, msg: Message, ctx: Context) -> str:
        title = (args.get("title") or "").strip() or "New event"
        start = _parse_when(args.get("start", ""))
        dur = max(5, min(int(args.get("duration_minutes", 60) or 60), 24 * 60))
        cal = (args.get("calendar") or "").strip()
        if not await self._approved(
            f"Create Calendar event “{title}” on {start:%Y-%m-%d at %H:%M}"
            f" ({dur} min{', calendar ' + cal if cal else ''})?",
            msg, ctx,
        ):
            return "User declined — event NOT created. Do not retry."
        out = await ctx.tasks.run_sync(
            _osa_app, "Calendar", _CREATE_EVENT,
            title, *_date_args(start), str(dur), cal,
        )
        _log.info("event created %s", log.kv(title=title[:40]))
        return f"Event “{title}” {out or 'created'}."

    async def _create_reminder(self, args: dict, msg: Message, ctx: Context) -> str:
        rname = (args.get("name") or "").strip() or "New reminder"
        lst = (args.get("list") or "").strip()
        due_raw = (args.get("due") or "").strip()
        due = _parse_when(due_raw) if due_raw else None
        desc = f"Create Reminder “{rname}”" + (f" due {due:%Y-%m-%d %H:%M}" if due else "") \
            + (f" in list {lst}" if lst else "") + "?"
        if not await self._approved(desc, msg, ctx):
            return "User declined — reminder NOT created. Do not retry."
        if due:
            out = await ctx.tasks.run_sync(
                _osa_app, "Reminders", _CREATE_REMINDER_DUE, rname, lst, *_date_args(due)
            )
        else:
            out = await ctx.tasks.run_sync(_osa_app, "Reminders", _CREATE_REMINDER, rname, lst)
        _log.info("reminder created %s", log.kv(name=rname[:40]))
        return f"Reminder “{rname}” {out or 'created'}."

    # -------------------------------------------------------- drive writes

    async def _write_file(self, args: dict, msg: Message, ctx: Context) -> str:
        if not self._write_enabled(ctx):
            return "iCloud writes are disabled (icloud.write_enabled is false)."
        path = args["path"]
        content = args.get("content", "")
        real = _safe_write_target(path)  # raises before we ever ask/approve
        rel = os.path.relpath(real, str(ICLOUD))
        exists = os.path.exists(real)
        prompt = (
            f"{'Overwrite' if exists else 'Create'} iCloud Drive file "
            f"“{rel}” ({len(content.encode('utf-8'))} bytes)?"
        )
        if not await self._approved(prompt, msg, ctx):
            return "User declined — file NOT written. Do not retry."
        out = await ctx.tasks.run_sync(_drive_write, path, content)
        _log.info("drive write %s", log.kv(path=rel[:60]))
        return out

    async def _append_file(self, args: dict, msg: Message, ctx: Context) -> str:
        if not self._write_enabled(ctx):
            return "iCloud writes are disabled (icloud.write_enabled is false)."
        path = args["path"]
        text = args.get("text", "")
        real = _safe_write_target(path)
        rel = os.path.relpath(real, str(ICLOUD))
        prompt = f"Append {len(text.encode('utf-8'))} bytes to iCloud Drive file “{rel}”?"
        if not await self._approved(prompt, msg, ctx):
            return "User declined — nothing appended. Do not retry."
        out = await ctx.tasks.run_sync(_drive_append, path, text)
        _log.info("drive append %s", log.kv(path=rel[:60]))
        return out

    async def _create_folder(self, args: dict, msg: Message, ctx: Context) -> str:
        if not self._write_enabled(ctx):
            return "iCloud writes are disabled (icloud.write_enabled is false)."
        path = args["path"]
        real = _safe_write_target(path)
        rel = os.path.relpath(real, str(ICLOUD))
        if not await self._approved(f"Create folder “{rel}” in iCloud Drive?", msg, ctx):
            return "User declined — folder NOT created. Do not retry."
        out = await ctx.tasks.run_sync(_drive_mkdir, path)
        _log.info("drive mkdir %s", log.kv(path=rel[:60]))
        return out

    async def _create_note(self, args: dict, msg: Message, ctx: Context) -> str:
        if not self._write_enabled(ctx):
            return "iCloud writes are disabled (icloud.write_enabled is false)."
        title = (args.get("title") or "").strip() or "New note"
        body = args.get("body", "") or ""
        if not await self._approved(f"Create Apple Note “{title}”?", msg, ctx):
            return "User declined — note NOT created. Do not retry."
        # Notes' body is HTML; the first line becomes the visible title. Send a
        # heading + body so the note title matches. Escape HTML-significant chars
        # and turn newlines into <br> so plain text bodies render correctly.
        html = f"<div><b>{_html_escape(title)}</b></div>{_body_to_html(body)}"
        out = await ctx.tasks.run_sync(_osa_app, "Notes", _CREATE_NOTE, title, html)
        _log.info("note created %s", log.kv(title=title[:40]))
        return f"Note “{title}” {out or 'created'}."
