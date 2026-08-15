"""Finance plugin — log expenses and answer spend questions.

Intent: "finance". Everything persists to data/finance.json as a flat list of
entries: {ts, amount, category, note, source}.

  - "spent $45 on inventory"  /  "log $12 lunch"
        -> parse amount + category + note, append, confirm.
  - a message with an image attachment (a receipt)
        -> read it via ctx.brain.agent(..., tools=["Read"]) (Max plan), pull
           merchant / total / date, log it.
  - "how much did I spend on inventory this month" / "spending this month"
        -> filter to the current calendar month, sum by category, reply totals.

All file IO is blocking and runs through ctx.tasks.run_sync. Writes are atomic
(temp file + os.replace).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from typing import Any, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.finance")

FINANCE_PATH = DATA / "finance.json"

# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def _load() -> list[dict[str, Any]]:
    """Read the ledger. Returns [] on any error (missing/corrupt)."""
    try:
        raw = json.loads(FINANCE_PATH.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [e for e in raw if isinstance(e, dict)]


def _save(entries: list[dict[str, Any]]) -> None:
    """Atomically write the ledger (temp file + os.replace)."""
    FINANCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(FINANCE_PATH.parent), prefix=".finance.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(entries, f, indent=2, sort_keys=True)
        os.replace(tmp, str(FINANCE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# Serializes the load-modify-save so two concurrent thread-pool _append calls
# can't both read the same ledger and clobber each other's entry (lost write).
_LEDGER_LOCK = threading.Lock()


def _append(entry: dict[str, Any]) -> None:
    with _LEDGER_LOCK:
        entries = _load()
        entries.append(entry)
        _save(entries)


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

# "$45", "$12.50", "45 dollars", "spent 30 on ..."
_AMOUNT_RE = re.compile(
    r"\$\s*(\d+(?:[.,]\d{1,2})?)|(?:\b(\d+(?:[.,]\d{1,2})?)\s*(?:dollars?|usd|bucks)\b)",
    re.IGNORECASE,
)
# a spend verb followed later by a bare number, e.g. "spent 30 on gas"
_SPEND_NUM_RE = re.compile(
    r"\b(?:spent|paid|log(?:ged)?|dropped|bought)\b[^\d$]*?(\d+(?:[.,]\d{1,2})?)\b",
    re.IGNORECASE,
)
# category after "on"/"for": "spent $45 on inventory", "$12 for lunch"
_CATEGORY_RE = re.compile(r"\b(?:on|for)\s+(.+)$", re.IGNORECASE)

_QUERY_RE = re.compile(
    r"\b(how much|spend|spent|spending|total|summary|report)\b", re.IGNORECASE
)
_MONTH_RE = re.compile(r"\bthis month\b", re.IGNORECASE)
_WEEK_RE = re.compile(r"\bthis week\b", re.IGNORECASE)
_TODAY_RE = re.compile(r"\btoday\b", re.IGNORECASE)


def _parse_amount(text: str) -> Optional[float]:
    m = _AMOUNT_RE.search(text)
    raw = None
    if m:
        raw = m.group(1) or m.group(2)
    if raw is None:
        m2 = _SPEND_NUM_RE.search(text)
        if m2:
            raw = m2.group(1)
    if raw is None:
        return None
    try:
        return round(float(raw.replace(",", ".")), 2)
    except ValueError:
        return None


def _clean_category(cat: str) -> str:
    cat = cat.strip().strip(".").strip()
    # trim trailing time qualifiers
    cat = re.sub(r"\b(today|yesterday|this (?:week|month|morning))\b.*$", "", cat,
                 flags=re.IGNORECASE).strip()
    return cat or "misc"


def parse_expense(text: str) -> Optional[dict[str, Any]]:
    """Regex-first extraction of {amount, category, note}. None if no amount."""
    t = (text or "").strip()
    amount = _parse_amount(t)
    if amount is None:
        return None

    category = "misc"
    m = _CATEGORY_RE.search(t)
    if m:
        category = _clean_category(m.group(1))
    else:
        # "log $12 lunch" — trailing word(s) after the amount become category
        after = _AMOUNT_RE.sub(" ", t)
        after = re.sub(
            r"\b(spent|paid|log(?:ged)?|dropped|bought|on|for|a|an|the|dollars?|usd|bucks)\b",
            " ", after, flags=re.IGNORECASE,
        )
        after = after.strip(" .,").strip()
        if after:
            category = _clean_category(after)

    # first word of category is the bucket; keep full phrase as note
    note = category
    bucket = category.split()[0].lower() if category.split() else "misc"
    return {"amount": amount, "category": bucket, "note": note}


def is_query(text: str) -> bool:
    t = (text or "").lower()
    if _QUERY_RE.search(t) and not re.search(r"\b(spent|paid|log|logged|bought|dropped)\s+\$?\d", t):
        return True
    # "how much did I spend ..." style always a query
    return bool(re.search(r"how much", t))


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #

def _period_bounds(text: str) -> tuple[float, str]:
    """Return (start_ts, label) for the requested window; default this month."""
    now = time.time()
    lt = time.localtime(now)
    if _WEEK_RE.search(text):
        # start of the current week (Monday 00:00 local)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        start = midnight - lt.tm_wday * 86400
        return start, "this week"
    if _TODAY_RE.search(text):
        start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        return start, "today"
    # default: this calendar month
    start = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    return start, "this month"


def _do_summary(text: str) -> Reply:
    entries = _load()
    start, label = _period_bounds(text)

    # optional single-category filter, e.g. "spend on inventory this month"
    only = None
    m = re.search(r"\b(?:on|for)\s+([a-zA-Z][\w-]*)", text, re.IGNORECASE)
    if m:
        only = m.group(1).lower()

    picked = [e for e in entries if float(e.get("ts") or 0) >= start]
    if only:
        picked = [e for e in picked if str(e.get("category") or "").lower() == only]

    if not picked:
        scope = f" on {only}" if only else ""
        return Reply(text=f"No spending logged{scope} {label}.")

    by_cat: dict[str, float] = {}
    total = 0.0
    for e in picked:
        amt = float(e.get("amount") or 0)
        cat = str(e.get("category") or "misc")
        by_cat[cat] = by_cat.get(cat, 0.0) + amt
        total += amt

    if only:
        return Reply(text=f"You spent ${total:.2f} on {only} {label} ({len(picked)} entries).")

    lines = [f"Spending {label}: ${total:.2f} total"]
    for cat, amt in sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True):
        lines.append(f"  {cat}: ${amt:.2f}")
    return Reply(text="\n".join(lines))


def _do_log(amount: float, category: str, note: str, source: str) -> Reply:
    _append({
        "ts": time.time(),
        "amount": round(float(amount), 2),
        "category": category,
        "note": note,
        "source": source,
    })
    tail = f" ({note})" if note and note != category else ""
    return Reply(text=f"Logged ${amount:.2f} to {category}{tail}.")


# --------------------------------------------------------------------------- #
# receipt reading (image attachment -> agent with Read tool)
# --------------------------------------------------------------------------- #

_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".pdf")


def _is_image(path: str) -> bool:
    return path.lower().endswith(_IMAGE_EXTS)


def _extract_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class FinancePlugin(Plugin):
    name = "finance"
    intents = ("finance",)
    description = (
        "Track money: 'spent $45 on inventory' / 'log $12 lunch' logs an "
        "expense, a photo of a receipt gets read and logged, and 'how much "
        "did I spend on inventory this month' / 'spending this week' answers."
    )
    timeout = 120.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        text = msg.text or ""

        # 1) Receipt image — let the Max-plan agent Read it and pull fields.
        images = [a for a in (msg.attachments or []) if _is_image(a)]
        if images:
            reply = await self._log_receipt(images[0], ctx)
            if reply:
                return reply
            # fall through to text parsing if the receipt couldn't be read

        # 2) A spend question?
        if is_query(text):
            reply = await ctx.tasks.run_sync(_do_summary, text)
            # Auto-file a monthly snapshot to iCloud Finance/ (best-effort).
            try:
                from .. import icloudfiler
                if icloudfiler.enabled(ctx.extras) and reply.text:
                    month = time.strftime("%Y-%m")
                    await ctx.tasks.run_sync(
                        icloudfiler.file_expense_snapshot, reply.text, month
                    )
            except Exception as e:  # noqa: BLE001 — iCloud must never sink the reply
                _log.warning("icloud file_expense_snapshot failed: %s", e)
            return reply

        # 3) Log an expense — router params win, else regex, else brain fallback.
        amount = params.get("amount")
        category = params.get("category")
        note = params.get("note")

        if amount is None:
            parsed = parse_expense(text)
            if parsed:
                amount = parsed["amount"]
                category = category or parsed["category"]
                note = note or parsed["note"]

        if amount is None:
            # Regex missed — try a small JSON extraction on the Max plan.
            extracted = await self._brain_extract(text, ctx)
            if extracted:
                amount = extracted.get("amount")
                category = category or extracted.get("category")
                note = note or extracted.get("note")

        if amount is None:
            return Reply(text=(
                "Tell me an amount, e.g. 'spent $45 on inventory' or 'log $12 "
                "lunch'. Ask 'spending this month' for a summary."
            ))

        try:
            amount = round(float(amount), 2)
        except (TypeError, ValueError):
            return Reply(text="I couldn't read that amount as a number.")

        category = str(category or "misc").strip().lower() or "misc"
        note = str(note or category).strip()
        return await ctx.tasks.run_sync(_do_log, amount, category, note, "text")

    # -- helpers --------------------------------------------------------------

    async def _brain_extract(self, text: str, ctx: Context) -> Optional[dict]:
        """Fallback: ask the model to pull amount/category/note as JSON."""
        try:
            out = await ctx.brain.chat(
                "Extract the expense from this message as strict JSON with keys "
                'amount (number), category (one lowercase word), note (short '
                'string). If there is no expense, return {}. Message: ' + text,
                system=(
                    "You extract expense data. Reply with ONLY a JSON object, "
                    "no prose, no code fences."
                ),
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("brain extract failed: %s", e)
            return None
        obj = _extract_json(out)
        if not obj or obj.get("amount") is None:
            return None
        return obj

    async def _log_receipt(self, path: str, ctx: Context) -> Optional[Reply]:
        """Read a receipt image with the Read-enabled agent and log the total."""
        prompt = (
            f"Read the receipt image at this exact path: {path}\n"
            "Use the Read tool to open it. Then reply with ONLY a JSON object "
            '(no prose, no code fences) with keys: merchant (string), total '
            "(number, the final amount paid), date (YYYY-MM-DD or empty), "
            "category (one lowercase word guessing the spend type). If you "
            "cannot read a total, return {}."
        )
        try:
            out = await ctx.brain.agent(
                prompt,
                system="You read receipts and return strict JSON only.",
                tools=["Read"],
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("receipt read failed: %s", e)
            return None

        obj = _extract_json(out)
        if not obj or obj.get("total") is None:
            return None
        try:
            amount = round(float(obj["total"]), 2)
        except (TypeError, ValueError):
            return None

        merchant = str(obj.get("merchant") or "").strip()
        category = str(obj.get("category") or "misc").strip().lower() or "misc"
        note = merchant or category
        date = str(obj.get("date") or "").strip()

        ts = time.time()
        if date:
            try:
                ts = time.mktime(time.strptime(date, "%Y-%m-%d"))
            except ValueError:
                pass

        await ctx.tasks.run_sync(_append, {
            "ts": ts,
            "amount": amount,
            "category": category,
            "note": note,
            "source": "receipt",
        })
        where = f" at {merchant}" if merchant else ""
        return Reply(text=f"Logged ${amount:.2f}{where} to {category} (from receipt).")
