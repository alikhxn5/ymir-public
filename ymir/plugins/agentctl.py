"""agentctl — the shell for Ymir's agent processes (agentic OS, Phase 1).

Text control over long-running agent processes managed by the kernel:
  - "ps" / "agents" / "what agents are running"   → list the process table
  - "spawn an agent to <goal>" / "run an agent…"  → start a new agent process
  - "kill agent <id>" / "stop agent <id>"         → cancel one
  - "agent <id>" / "check on <id>"                → inspect its log + progress
  - "resume agent <id>" / "resume that agent"     → continue from its checkpoint

Agents run with a read/research/compute-only toolset (see ymir/kernel) and
report only to you — they can't contact anyone else. Spawning is free (no
approval): a Phase-1 agent can only research and report back.

Checkpoint/resume (kernel Pillar 1): an agent that was killed, timed out, or
was interrupted by a daemon restart keeps the structured progress record it
emitted, so "resume <id>" continues the goal instead of paying for it twice.
Resume is OWNER-TRIGGERED on purpose — every agent run is ~60-90s of Max quota,
so the kernel never re-spends it unasked; the interruption text always carries
the id, and "ps" flags every resumable agent so it can't be forgotten.
"""

from __future__ import annotations

import re
import time

from .. import log
from ..events import Message, Reply
from ..kernel.grounding import qualification
from .base import Context, Plugin

_log = log.get("plugins.agentctl")

_ID = re.compile(r"\b([0-9a-f]{8})\b", re.I)
_SPAWN_STRIP = re.compile(
    r"^\s*(spawn|start|run|launch|create|make)\s+(an?\s+)?(agent|process|bot)?\s*"
    r"(to|that|for|:)?\s*",
    re.I,
)
_KILL_STRIP = re.compile(
    r"^\s*(kill|stop|cancel|end|terminate)\s+(the\s+)?(agent|process)?\s*", re.I
)
# "resume"/"continue" only ever reach here for AGENT text — the bare intent
# "resume" belongs to the career plugin (CV/ATS), so this never claims it.
_RESUME_STRIP = re.compile(
    r"^\s*(resume|continue|pick\s+up|carry\s+on\s+with)\s+(the\s+|that\s+|it\s*)?"
    r"(agent|process|work|job)?\s*",
    re.I,
)


def _fmt_state(s: str) -> str:
    return {
        "queued": "queued", "spawned": "starting", "running": "running",
        "done": "done", "failed": "failed", "killed": "killed",
    }.get(s, s)


def _ago(ts: float) -> str:
    d = max(0, int(time.time() - ts))
    if d < 60:
        return f"{d}s"
    if d < 3600:
        return f"{d // 60}m"
    return f"{d // 3600}h"


class AgentCtlPlugin(Plugin):
    name = "agentctl"
    intents = ("ps", "spawn", "killagent", "agentlog", "resumeagent")
    description = (
        "Manage Ymir's agent processes. List running agents (ps). Spawn an"
        " agent to work a goal in the background. Kill an agent, check an"
        " agent's status and progress, or resume an interrupted agent from"
        " its saved checkpoint."
    )
    timeout = 20.0

    def catalog_entries(self) -> list[dict]:
        # Per-intent descriptions so the router can discriminate. These five
        # intents are NOT aliases of each other: spawn starts a real agent run
        # and kill ends one, while ps and agentlog only read. A single shared
        # line made those indistinguishable in the routing catalog, which is
        # the one place the difference between "show me" and "start one" has
        # to be legible.
        return [
            {"intent": "ps", "description":
                "List the agent processes Ymir is running: id, state, queue "
                "level, and which ones are resumable. Read-only."},
            {"intent": "spawn", "description":
                "Start a NEW background agent to work a goal on its own "
                "('spawn an agent to research X'). Starts real work."},
            {"intent": "killagent", "description":
                "Stop a running agent by its id ('kill agent 1a2b3c4d') and "
                "free the slot it was holding."},
            {"intent": "agentlog", "description":
                "Show one agent's status, progress and output so far, by id. "
                "Read-only, starts no new work."},
            {"intent": "resumeagent", "description":
                "Resume an INTERRUPTED agent from its saved checkpoint, "
                "instead of paying for a fresh run of the same goal."},
        ]

    def _which(self, intent: str, text: str) -> str:
        if intent in ("ps", "spawn", "killagent", "agentlog", "resumeagent"):
            return intent
        # Text fallback (the router often doesn't pass an explicit intent). Only
        # treat a message as spawn/kill when it actually names an agent/process
        # — otherwise a bare leading verb ("make me a sandwich", "run the
        # report") would silently spawn a background agent. Default to the safe
        # read (ps) when unsure.
        low = text.lower()
        has_noun = bool(re.search(r"\b(agent|process|bot)s?\b", low))
        has_id = bool(_ID.search(text))
        if has_noun and _KILL_STRIP.match(low):
            return "killagent"
        # Resume is checked before spawn so "continue that agent" picks the
        # existing process back up instead of paying for a fresh run of the
        # same goal. An id alone is enough ("resume 1a2b3c4d").
        if (has_noun or has_id) and _RESUME_STRIP.match(low):
            return "resumeagent"
        if has_noun and _SPAWN_STRIP.match(low):
            return "spawn"
        if has_id and (has_noun or re.match(r"^\s*[0-9a-f]{8}\b", low)):
            return "agentlog"
        return "ps"

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        if ctx.kernel is None:
            return Reply(text="The agent kernel isn't available.")
        params = params or {}
        action = self._which(params.get("intent") or "", msg.text or "")
        text = msg.text or ""

        # ---- list (ps) ----
        if action == "ps":
            procs = ctx.kernel.list(limit=20)
            if not procs:
                return Reply(text="No agents. Spawn one: “spawn an agent to <goal>”.")
            run = [p for p in procs if p["state"] in ("running", "spawned")]
            qd = [p for p in procs if p["state"] == "queued"]
            res = [p for p in procs if p.get("resumable")]
            head = f"🤖 Agents ({len(run)} running"
            if qd:
                head += f", {len(qd)} queued"
            if res:
                head += f", {len(res)} resumable"
            head += f", {len(procs)} total):"
            lines = [head]
            for p in procs[:12]:
                st = _fmt_state(p["state"])
                # Qn = the MLFQ priority level (0 interactive … 2 background)
                # 📍 = interrupted but checkpointed — "resume <id>" continues it
                mark = " · 📍resumable" if p.get("resumable") else ""
                lines.append(f"  {p['id']} · {st} · Q{p.get('level', 0)}"
                             f" · {p['elapsed']:g}s · {p['name']}{mark}")
            if res:
                lines.append(f"↩︎ Say “resume {res[0]['id']}” to pick one back up.")
            return Reply(text="\n".join(lines))

        # ---- spawn ----
        if action == "spawn":
            goal = (params.get("goal") or params.get("command") or "").strip()
            if not goal:
                goal = _SPAWN_STRIP.sub("", text).strip()
            if not goal or len(goal) < 4:
                return Reply(text="What should the agent do? e.g. “spawn an agent to research the best 4TB SSD deals.”")
            proc = ctx.kernel.spawn(goal, owner=msg.chat_id)
            if not proc.running and proc.state == "failed":
                return Reply(text=f"Couldn't spawn: {proc.detail}.")
            if proc.state == "queued":
                return Reply(text=(
                    f"🤖 Agent {proc.id} “{proc.name}” is in the queue. All"
                    " slots are busy, it starts as soon as one frees. (Say"
                    f" “kill agent {proc.id}” to cancel, or “ps” to see the"
                    " queue.)"
                ))
            return Reply(text=(
                f"🤖 Spawned agent {proc.id} “{proc.name}”. It's working in the "
                "background. I'll text you the result when it's done. (Say "
                f"“kill agent {proc.id}” to stop it, or “ps” to see all agents.)"
            ))

        # ---- kill ----
        if action == "killagent":
            m = _ID.search(params.get("id") or "") or _ID.search(text)
            if not m:
                return Reply(text="Which agent? Give its id: “kill agent <id>” (see “ps”).")
            pid = m.group(1).lower()
            ok = ctx.kernel.kill(pid)
            if not ok:
                return Reply(text=f"Agent {pid} isn't running (already finished, or bad id).")
            proc = ctx.kernel.table.get(pid)
            tail = ""
            if proc is not None and proc.checkpoints:
                tail = (f" I kept its progress. Say “resume {pid}” to pick it"
                        " back up where it stopped.")
            return Reply(text=f"⏹ Killed agent {pid}.{tail}")

        # ---- resume (continue from checkpoint) ----
        if action == "resumeagent":
            m = _ID.search(params.get("id") or "") or _ID.search(text)
            pid = m.group(1).lower() if m else ""
            if not pid:
                # "resume that agent" with no id: unambiguous only when exactly
                # one agent is actually resumable. Never guess between several.
                cands = ctx.kernel.resumable()
                if not cands:
                    return Reply(text="Nothing to resume. No agent has saved progress. (“ps” to see them.)")
                if len(cands) > 1:
                    lines = ["Which one? These have saved progress:"]
                    lines += [f"  {p.id} · {p.name}" for p in cands[:6]]
                    return Reply(text="\n".join(lines))
                pid = cands[0].id
            proc, why = ctx.kernel.resume(pid)
            if proc is None:
                return Reply(text=f"Can't resume {pid}: {why}.")
            st = "queued" if proc.state == "queued" else "running"
            return Reply(text=(
                f"▶️ Resuming agent {proc.id} “{proc.name}” from its checkpoint"
                f" ({len(proc.checkpoints)} saved, resume"
                f" {proc.resumes_used}/{proc.max_resumes}), now {st}. It picks"
                " up from what it already confirmed. I'll text you the result."
            ))

        # ---- inspect (agentlog) ----
        m = _ID.search(params.get("id") or "") or _ID.search(text)
        if not m:
            return Reply(text="Which agent? Give its id (see “ps”).")
        proc = ctx.kernel.table.get(m.group(1).lower())
        if not proc:
            return Reply(text=f"No agent {m.group(1)}.")
        d = proc.as_dict()
        body = [f"🤖 {d['id']} “{d['name']}” · {_fmt_state(d['state'])} ({d['elapsed']:g}s)",
                f"goal: {d['goal']}"]
        if d.get("detail"):
            body.append(f"note: {d['detail']}")
        # "What has it actually done so far" — the checkpoint, in one message.
        cp = d.get("checkpoint")
        if cp:
            body.append(f"progress ({cp['count']} checkpoint(s)"
                        + (f", agent says: {cp['status']}" if cp["status"] else "")
                        + "):")
            for label, key in (("done", "done"), ("found", "found"), ("next", "next")):
                for item in cp[key][:4]:
                    body.append(f"  {label}: {item}")
        recent = proc.logs(6)
        if recent:
            body.append("log:")
            body += [f"  • {e['msg']}" for e in recent]
        if d.get("resumable"):
            body.append(f"↩︎ resumable. Say “resume {d['id']}”"
                        f" ({d['resumes']}/{d['max_resumes']} resumes used)")
        if d.get("result"):
            res = d["result"]
            more = "\n… (truncated. I texted you the full result when the agent finished.)" if len(res) > 600 else ""
            body.append("result:\n" + res[:600] + more)
        # AFTER the result, deliberately. The 600-char cut above would eat a
        # caveat that lived inside the result text, and "nothing checked this"
        # is precisely the line that must not be the part that falls off.
        q = qualification(d.get("verification") or "")
        if q:
            body.append(q)
        return Reply(text="\n".join(body))
