"""reply_guard — outbound checks at the one seam every reply passes.

Two layers, independently config-gated through ``extras["reply_guard"]``:

VALIDATORS (deterministic, zero tokens, zero latency worth naming)
    Regex checks over the outgoing text for things that must never leave the
    machine — API keys, tokens, private-key blocks. ``shadow`` logs hits to
    ``data/reply_guard.jsonl`` and changes nothing; ``enforce`` replaces the
    reply with a blocked notice, but ONLY for the high-confidence rules in
    ``BLOCKING_RULES``. The low-confidence ``password-pair`` rule is
    informational forever: "your wifi password: …" may be exactly what the
    owner asked for, and a guard that eats real answers is worse than none.

SHADOW JUDGE (sampled, capped, after send)
    A quality verdict on a small sample of ordinary replies, produced by the
    kernel's tool-free verify pass (``kernel.verify.verify_result`` →
    ``brain.judge``) and appended to ``data/verify_shadow.jsonl``. It runs
    AFTER the reply is sent, so it can never add latency and never gate
    delivery — there deliberately is no enforce mode. The point is a corpus
    of verdicts to read before ever letting a verifier gate anything, per the
    self-correction research the kernel already cites. Each judged reply is
    one reasoning call on the Max plan, so it is sampled AND capped per day.

Both layers are best-effort throughout: any internal failure logs and lets
the reply through exactly as it was. The guard must never be the outage.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import log
from .events import Reply
from .kernel.verify import verify_result

_log = log.get("reply_guard")

GUARD_LOG = "reply_guard.jsonl"      # validator hits, one JSON row each
JUDGE_LOG = "verify_shadow.jsonl"    # shadow-judge verdicts, one row each
STATE_FILE = "reply_guard_state.json"  # daily judge counter (atomic replace)

_VALIDATOR_MODES = {"off", "shadow", "enforce"}
_JUDGE_MODES = {"off", "shadow"}     # no enforce: the judge never gates

_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}")),
    ("password-pair", re.compile(r"(?i)\bpassword\s*[:=]\s*\S{8,}")),
]

#: Rules allowed to BLOCK in enforce mode. Everything else only ever logs.
BLOCKING_RULES = frozenset({
    "anthropic-key", "api-key", "aws-key", "github-token",
    "slack-token", "private-key", "jwt",
})

#: Prefixes of replies that are themselves error/status text — never judged.
_SKIP_PREFIXES = ("⚠️", "⏳", "⏹")


def check_text(text: str) -> list[dict]:
    """Findings for ``text``: ``[{"rule": name, "chars": match_len}]``.

    Deliberately carries the match LENGTH and never the match itself, so a
    finding written to a log cannot re-leak the secret it found.
    """
    hits = []
    for rule, pat in _PATTERNS:
        m = pat.search(text or "")
        if m:
            hits.append({"rule": rule, "chars": len(m.group(0))})
    return hits


@dataclass(frozen=True)
class GuardCfg:
    validators_mode: str = "shadow"
    judge_mode: str = "off"
    judge_sample: float = 0.1
    judge_daily_cap: int = 15
    judge_min_chars: int = 200

    @classmethod
    def from_extras(cls, extras: dict | None) -> "GuardCfg":
        """Parse ``extras["reply_guard"]``. Bad values yield defaults —
        config must never break boot (same contract as the skills block).

        Every field is parsed on its OWN, because these fields are not
        equally important. The validators are the security layer; the judge
        is a sampled quality probe. Parsing them under one ``try`` meant a
        typo in a judge number (``daily_cap: "unlimited"``) threw before the
        validators mode was ever returned, so the whole block fell back to
        defaults and a configured ``enforce`` silently became ``shadow`` —
        the guard downgrading itself over an unrelated typo. One bad field
        now costs exactly that field.
        """
        raw = (extras or {}).get("reply_guard")
        if not isinstance(raw, dict):
            if raw is not None:
                _log.warning("reply_guard config is not an object, using defaults")
            return cls()
        v = raw.get("validators")
        j = raw.get("judge")
        v = v if isinstance(v, dict) else {}
        j = j if isinstance(j, dict) else {}
        d = cls()  # the defaults, field by field

        def _mode(block: dict, key: str, allowed: frozenset | set, fallback: str) -> str:
            try:
                m = block.get(key, fallback)
                m = m if isinstance(m, str) else fallback
                if m in allowed:
                    return m
                _log.warning("reply_guard: unknown %s mode %r, using %r",
                             key, m, fallback)
            except Exception as e:  # noqa: BLE001
                _log.warning("reply_guard: bad %s mode (%s), using %r",
                             key, e, fallback)
            return fallback

        def _num(block: dict, key: str, cast, fallback, lo, hi=None):
            try:
                raw_v = block.get(key, fallback)
                if isinstance(raw_v, bool):  # bool is an int; never a real value here
                    raise TypeError("bool is not a number")
                n = cast(raw_v)
                n = max(lo, n)
                return n if hi is None else min(hi, n)
            except Exception as e:  # noqa: BLE001
                _log.warning("reply_guard: bad %s (%s), using %r", key, e, fallback)
                return fallback

        return cls(
            validators_mode=_mode(v, "mode", _VALIDATOR_MODES, d.validators_mode),
            judge_mode=_mode(j, "mode", _JUDGE_MODES, d.judge_mode),
            judge_sample=_num(j, "sample", float, d.judge_sample, 0.0, 1.0),
            judge_daily_cap=_num(j, "daily_cap", int, d.judge_daily_cap, 0),
            judge_min_chars=_num(j, "min_chars", int, d.judge_min_chars, 0),
        )


class Guard:
    """The dispatcher-facing surface. All methods are best-effort."""

    def __init__(self, cfg: GuardCfg, data_dir: Path | None = None):
        self.cfg = cfg
        if data_dir is None:
            from .config import DATA
            data_dir = DATA
        self.data_dir = Path(data_dir)

    # ------------------------------------------------------------ validators
    async def inspect(self, reply: Reply, intent: str, plugin_name: str,
                      tasks) -> Reply:
        """Run the validators over an outbound reply.

        Returns the reply unchanged, or (enforce mode, blocking rule hit) a
        replacement notice that carries none of the original — text or files,
        since an attached file could carry the same leak.
        """
        if self.cfg.validators_mode == "off" or not reply or not reply.text:
            return reply
        try:
            hits = check_text(reply.text)
            if not hits:
                return reply
            blocking = sorted({
                h["rule"] for h in hits if h["rule"] in BLOCKING_RULES
            })
            blocked = bool(blocking) and self.cfg.validators_mode == "enforce"
            await tasks.run_sync(self._append, GUARD_LOG, {
                "ts": time.time(), "intent": intent, "plugin": plugin_name,
                "rules": [h["rule"] for h in hits], "blocked": blocked,
                "chars": len(reply.text),
            })
            if not blocked:
                return reply
            _log.warning("reply blocked %s", log.kv(
                intent=intent, plugin=plugin_name, rules=",".join(blocking),
            ))
            return Reply(text=(
                "⚠️ reply_guard stopped my reply: the draft contained what "
                f"looks like a credential ({', '.join(blocking)}). Nothing "
                "was sent. The hit is logged in data/reply_guard.jsonl."
            ))
        except Exception as e:  # noqa: BLE001 — the guard must never eat a reply
            _log.warning("reply_guard inspect failed (reply sent as-is): %s", e)
            return reply

    # ----------------------------------------------------------- shadow judge
    async def should_judge(self, msg, reply: Reply, intent: str, tasks) -> bool:
        """Sampling + eligibility + the daily cap. Consumes one cap slot on
        True, so call it once per reply and only when prepared to judge."""
        cfg = self.cfg
        if cfg.judge_mode != "shadow" or not reply:
            return False
        text = reply.text or ""
        if len(text) < cfg.judge_min_chars or reply.ephemeral:
            return False
        if text.startswith(_SKIP_PREFIXES):
            return False
        try:
            # A reply with ANY validator finding is never judged, in any
            # validator mode. Findings carry only a match length so a log can
            # never re-leak them; the judge has no such discipline — it writes
            # up to 400 chars of free-text `gap` about the reply it was given,
            # so a verdict that quotes the credential puts it straight back on
            # disk in verify_shadow.jsonl. Redaction cannot catch prose, so the
            # secret never reaches the judge in the first place. Checked before
            # sampling so a skipped reply does not spend a daily cap slot.
            if check_text(text):
                _log.info("reply_guard: not judging a reply with findings")
                return False
            if random.random() >= cfg.judge_sample:
                return False
            return await tasks.run_sync(self._consume_cap)
        except Exception as e:  # noqa: BLE001 — no verdict is always safe
            _log.warning("reply_guard sampling failed: %s", e)
            return False

    async def judge(self, brain, msg, reply: Reply, intent: str,
                    plugin_name: str, tasks) -> None:
        """One after-send verdict, appended to the jsonl. Runs the kernel's
        fail-open verify pass, so a judge failure records ok=true rather than
        blocking anything — this coroutine has no way to affect delivery."""
        try:
            # Second gate, on purpose. should_judge() already refuses replies
            # with findings, but judge() is spawned as a separate task and a
            # future caller could reach it directly. The cost of re-checking is
            # a regex sweep; the cost of missing it is a credential written to
            # verify_shadow.jsonl inside a free-text verdict.
            if check_text(reply.text or ""):
                _log.warning("reply_guard: refusing to judge a reply with findings")
                return
            t0 = time.monotonic()
            goal = "Answer the owner's message well:\n" + (msg.text or "")[:1500]
            ok, gap = await verify_result(brain, goal, reply.text or "")
            await tasks.run_sync(self._append, JUDGE_LOG, {
                "ts": time.time(), "intent": intent, "plugin": plugin_name,
                "chars": len(reply.text or ""), "ok": ok, "gap": gap,
                "latency_s": round(time.monotonic() - t0, 1),
            })
        except Exception as e:  # noqa: BLE001 — a lost verdict is a shrug
            _log.warning("reply_guard judge failed: %s", e)

    # -------------------------------------------------------------- plumbing
    def _append(self, name: str, row: dict) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.data_dir / name, "a") as f:
            f.write(json.dumps(row) + "\n")

    def _consume_cap(self) -> bool:
        """True and increments if a judge slot remains today. Atomic
        temp+replace per the DATA state-file convention."""
        today = _dt.date.today().isoformat()
        path = self.data_dir / STATE_FILE
        count = 0
        try:
            if path.exists():
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict) and loaded.get("date") == today:
                    count = int(loaded.get("count", 0))
        except Exception:  # noqa: BLE001 — a corrupt counter resets, never blocks
            count = 0
        if count >= self.cfg.judge_daily_cap:
            return False
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.data_dir, prefix=".guardstate-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"date": today, "count": count + 1}, f)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
