"""skillctl — manage Ymir's skill library from iMessage.

A "skill" is a markdown playbook the owner writes once (`skills/<name>/
SKILL.md`) that Ymir loads back into context only when it is relevant — the
progressive-disclosure half of roadmap Pillar 3. This plugin is the phone-side
editor for that library:

  • "teach yourself: market-brief — always lead with the header line…"
  • "new skill beat-quality: 140 bpm, swung hats, …"
  • "what skills do you have"                 → the index (names + one-liners)
  • "show me the market-brief skill"          → the full body
  • "forget the market-brief skill"           → moved to skills/_archive/, never deleted

Distinct from `learn`: that stores a ONE-LINE lesson that applies to every
message. A skill is a multi-line playbook that loads only for the requests it
matches, so the library can grow without growing the prompt.

Zero LLM calls: the description of a new skill is derived deterministically
from its first sentence (a summarization call would cost ~60-90s of Max quota
for something the owner can edit himself). All file IO goes through
ctx.tasks.run_sync; writes are atomic (temp + os.replace) via ymir.skills.
"""

from __future__ import annotations

import re

from .. import log, skills
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.skillctl")

# ---- command grammar (deterministic; the router also uses skills.claims) ----

_CREATE = re.compile(
    r"^\s*(?:please\s+)?(?:"
    r"teach\s+yourself|new\s+skill|add\s+(?:a\s+)?(?:new\s+)?skill|"
    r"create\s+(?:a\s+)?(?:new\s+)?skill|make\s+(?:a\s+)?(?:new\s+)?skill|"
    r"write\s+(?:a\s+)?(?:new\s+)?skill|save\s+(?:a\s+)?(?:new\s+)?skill"
    r")\b[:,]?\s*",
    re.I,
)
_LIST = re.compile(
    r"^\s*(?:(?:what|which)\s+skills\s+(?:do|have|are|can)\s+you"
    r"|(?:list|show)\s+(?:me\s+)?(?:your|the|all\s+(?:your|the))\s+skills"
    r"|(?:your\s+)?skills?\s+list"
    r"|skills)\s*[?.!]*\s*$",
    re.I,
)
_SHOW = re.compile(
    r"^\s*(?:show|print|open|read|cat|display)\s+(?:me\s+)?(?:the\s+|your\s+)?"
    r"(?P<name>[^\n]{1,60}?)\s+skill\b",
    re.I,
)
_REMOVE = re.compile(
    r"^\s*(?:forget|delete|remove|drop|archive|retire)\s+(?:the\s+|your\s+)?"
    r"(?P<name>[^\n]{1,60}?)\s+skill\b",
    re.I,
)
# "<name> — <body>" / "<name>: <body>" / "<name>\n<body>". Order matters: a
# bare hyphen must NOT split "market-brief", so it only counts when spaced.
_SEPS = (
    re.compile(r"\s*[—–]\s*"),      # em/en dash (what the phone keyboard makes)
    re.compile(r"\s+-{1,2}\s+"),    # spaced hyphen
    re.compile(r"\s*:\s*"),         # colon
)

MAX_SHOW_CHARS = 3000  # one iMessage-sized dump of a skill body
MAX_NAME_CHARS = 60


def _clean_name(raw: str) -> str:
    raw = re.sub(r"^(the|your|a)\s+", "", str(raw or "").strip(), flags=re.I)
    raw = re.sub(r"\s+skill$", "", raw, flags=re.I)
    return raw.strip().strip("'\"“”")


def _parse_new(text: str) -> tuple[str, str]:
    """Split "<name> — <instructions>" into (slug, body).

    The name is only ever taken from the FIRST line, so a colon deeper in the
    playbook can't be mistaken for the separator. With no separator at all we
    keep every word he wrote as the body and name it from its opening words —
    losing his writing is the one unacceptable outcome.
    """
    body = _CREATE.sub("", text or "", count=1).strip()
    if not body:
        return "", ""
    first, _nl, rest = body.partition("\n")
    for rx in _SEPS:
        parts = rx.split(first, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and len(parts[0]) <= MAX_NAME_CHARS:
            tail = parts[1].strip()
            if rest.strip():
                tail = (tail + "\n" + rest).strip()
            if tail:
                return skills.slug(_clean_name(parts[0])), tail
    if rest.strip() and len(first) <= MAX_NAME_CHARS:
        return skills.slug(_clean_name(first)), rest.strip()
    return skills.slug(" ".join(body.split()[:4])), body


class SkillCtlPlugin(Plugin):
    name = "skillctl"
    intents = ("skillctl", "skills")
    description = (
        "Manage Ymir's SKILL library — reusable multi-step playbooks it loads"
        " only when relevant: 'teach yourself: <name> — <how to do it>', 'what"
        " skills do you have', 'show me the <name> skill', 'forget the <name>"
        " skill'. (A one-line rule for every message is 'learn', not a skill.)"
    )
    timeout = 30.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line, under `skills.CTL_INTENT`, which is the intent the
        # dispatcher's deterministic `_claim_skillctl` correction hands back.
        # `skills` is a pure alias: list, create, show and remove are all chosen
        # from the wording (or from params), never from which intent was picked.
        # It stays in `intents` and stays dispatchable.
        return [{"intent": skills.CTL_INTENT, "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()
        op = str((params or {}).get("op") or "").lower()

        if op == "list" or _LIST.match(text):
            return await self._list(ctx)
        if op == "create" or _CREATE.match(text):
            return await self._create(text, ctx)
        m = _REMOVE.match(text)
        if op == "remove" or m:
            name = (params or {}).get("name") or (m.group("name") if m else "")
            return await self._remove(str(name), ctx)
        m = _SHOW.match(text)
        if op == "show" or m:
            name = (params or {}).get("name") or (m.group("name") if m else "")
            return await self._show(str(name), ctx)
        # router sent it here but the wording is unfamiliar — show the menu
        return await self._list(ctx)

    # ------------------------------------------------------------------ ops

    async def _list(self, ctx: Context) -> Reply:
        try:
            rows = await ctx.tasks.run_sync(skills.discover)
        except Exception as e:  # noqa: BLE001
            _log.warning("skill list failed: %s", e)
            return Reply(text="Couldn't read the skill library right now.")
        if not rows:
            return Reply(
                text="📚 No skills yet.\nTeach me one: “teach yourself: "
                     "<name> - <how you want it done>”."
            )
        lines = [f"📚 {len(rows)} skill(s). I load one only when it fits:"]
        for s in rows:
            desc = s.description
            if len(desc) > 110:
                desc = desc[:109].rstrip() + "…"
            lines.append(f"  • {s.name}: {desc}")
        lines.append("Say “show me the <name> skill” for the full playbook.")
        return Reply(text="\n".join(lines))

    async def _show(self, name: str, ctx: Context) -> Reply:
        want = _clean_name(name)
        try:
            skill = await ctx.tasks.run_sync(skills.load, want)
        except Exception as e:  # noqa: BLE001
            _log.warning("skill show failed: %s", e)
            skill = None
        if skill is None:
            return await self._not_found(want, ctx)
        body = skill.body
        if len(body) > MAX_SHOW_CHARS:
            body = body[:MAX_SHOW_CHARS].rstrip() + "\n…(truncated)"
        head = f"📖 {skill.name}"
        if skill.version:
            head += f" (v{skill.version})"
        parts = [head, skill.description]
        if skill.when_to_use:
            parts.append(f"When: {skill.when_to_use}")
        parts.append("")
        parts.append(body)
        return Reply(text="\n".join(parts))

    async def _create(self, text: str, ctx: Context) -> Reply:
        name, body = _parse_new(text)
        if not name or not body:
            return Reply(
                text="Give me a name and the instructions: “teach yourself: "
                     "<name> - <how you want it done>”."
            )
        try:
            existing = await ctx.tasks.run_sync(skills.load, name)
            version = "1"
            if existing is not None:
                try:
                    version = str(int(existing.version or 1) + 1)
                except ValueError:
                    version = "2"
            file_text = skills.render_file(
                name, body, version=version,
                keywords=[w for w in name.split("-") if len(w) > 2],
            )
            path = await ctx.tasks.run_sync(skills.write, name, file_text)
            saved = await ctx.tasks.run_sync(skills.load, name)
        except Exception:  # noqa: BLE001 — never crash on a write
            # The traceback is in the log. The reply says only what he can act
            # on, and does NOT claim the file is untouched: the write is atomic
            # but the read-back after it is not, so the new version may or may
            # not have landed. "Ask me to list your skills" is the way to know.
            _log.exception("skill write failed")
            return Reply(text="Couldn't finish saving that skill. Ask me to"
                              " list your skills to see which version is"
                              " there, then send it again. The reason is in"
                              " my log.")
        if saved is None:
            return Reply(text="Saved it, but I can't read it back. Check the format.")
        verb = "Updated" if existing is not None else "Learned"
        return Reply(
            text=f"✅ {verb} skill “{saved.name}” (v{saved.version}).\n"
                 f"{saved.description}\n"
                 f"I'll pull it in when it fits. Edit it at {path}."
        )

    async def _remove(self, name: str, ctx: Context) -> Reply:
        want = _clean_name(name)
        try:
            skill = await ctx.tasks.run_sync(skills.load, want)
            if skill is None:
                return await self._not_found(want, ctx)
            dest = await ctx.tasks.run_sync(skills.archive, skill.name)
        except Exception:  # noqa: BLE001
            _log.exception("skill archive failed")
            return Reply(text="Couldn't retire that skill, so assume I'm still"
                              " loading it. Try again; the reason is in my"
                              " log.")
        if dest is None:
            return await self._not_found(want, ctx)
        return Reply(
            text=f"🗄 Retired “{skill.name}”. I won't load it anymore.\n"
                 f"Your writing stays at {dest}. I deleted nothing."
        )

    async def _not_found(self, want: str, ctx: Context) -> Reply:
        try:
            rows = await ctx.tasks.run_sync(skills.discover)
        except Exception:  # noqa: BLE001
            rows = []
        known = ", ".join(s.name for s in rows) or "none yet"
        return Reply(text=f"No skill called “{want}”. I have: {known}.")
