"""Biz plugin — Ymir as the CFO/COO/CMO of a tiny e-commerce business.
Ported from jarvis.handlers.biz.

Intents: "profit", "sourcing", "csuite". (The jarvis "shopify" read intent
moved to the shopify plugin.)

Runs a small tool-using loop on the reasoning model whose tools wrap the
ymir.plugins._commerce pure math (landed cost, pricing, margins, break-even,
reorder point, ROI, EOQ) — no I/O, deterministic.

HUMAN-IN-THE-LOOP by design: this never places orders, never spends money,
never auto-buys, and cannot touch Shopify (reads AND writes live in the
shopify plugin; writes there are approval-gated). It computes and DRAFTS
recommendations for the human to execute.

TODO: jarvis's sourcing intent used a web-grounded agent (web_search /
web_fetch) for supplier research. Ymir's brain has no web tools yet, so
supplier/market figures here are NOT web-grounded — the system prompt makes
the model label them as assumptions to verify.
"""

from __future__ import annotations

import json

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.biz")

MAX_TOOL_OUTPUT = 8000   # chars returned to the model per tool call
_DEFAULT_MAX_STEPS = 8   # fallback if config.limits is unavailable


# --------------------------------------------------------------------------- #
# lazy, defensive import of the commerce math sibling
# --------------------------------------------------------------------------- #

def _commerce():
    """Import ymir.plugins._commerce on demand; None if unavailable."""
    try:
        from . import _commerce  # noqa: PLC0415 — deliberate lazy import
        return _commerce
    except Exception:
        return None


def _commerce_unavailable() -> str:
    return "Commerce math is unavailable right now."


def _clip(s: str) -> str:
    s = s if isinstance(s, str) else str(s)
    return s if len(s) <= MAX_TOOL_OUTPUT else s[:MAX_TOOL_OUTPUT] + "\n…(truncated)"


def _f(val, default=0.0) -> float:
    """Coerce a model-supplied argument to float, defaulting on junk."""
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(default)


# --------------------------------------------------------------------------- #
# commerce tools (wrap _commerce pure functions; sync + instant, no I/O)
# --------------------------------------------------------------------------- #

def tool_landed_unit_cost(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.landed_unit_cost(
            _f(a.get("unit_cost")), _f(a.get("qty"), 1),
            freight_total=_f(a.get("freight_total")),
            duty_rate=_f(a.get("duty_rate")),
            extra_per_unit=_f(a.get("extra_per_unit")),
        )
        return json.dumps(res)
    except ValueError as e:
        return f"landed_unit_cost: {e}"
    except Exception as e:
        return f"landed_unit_cost error: {e}"


def tool_price_for_margin(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.price_for_margin(
            _f(a.get("landed_unit")), _f(a.get("target_margin_pct")),
            payment_rate=_f(a.get("payment_rate"), 0.029),
            payment_flat=_f(a.get("payment_flat"), 0.30),
            platform_rate=_f(a.get("platform_rate")),
        )
        return json.dumps(res)
    except ValueError as e:
        return f"price_for_margin: {e}"
    except Exception as e:
        return f"price_for_margin error: {e}"


def tool_margin_at_price(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.margin_at_price(
            _f(a.get("price")), _f(a.get("landed_unit")),
            payment_rate=_f(a.get("payment_rate"), 0.029),
            payment_flat=_f(a.get("payment_flat"), 0.30),
            platform_rate=_f(a.get("platform_rate")),
        )
        return json.dumps(res)
    except ValueError as e:
        return f"margin_at_price: {e}"
    except Exception as e:
        return f"margin_at_price error: {e}"


def tool_breakeven_units(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.breakeven_units(
            _f(a.get("fixed_costs")), _f(a.get("price")), _f(a.get("landed_unit")),
            payment_rate=_f(a.get("payment_rate"), 0.029),
            payment_flat=_f(a.get("payment_flat"), 0.30),
            platform_rate=_f(a.get("platform_rate")),
        )
        return json.dumps(res)
    except ValueError as e:
        return f"breakeven_units: {e}"
    except Exception as e:
        return f"breakeven_units error: {e}"


def tool_reorder_point(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.reorder_point(
            _f(a.get("avg_daily_units")), _f(a.get("lead_time_days")),
            safety_days=_f(a.get("safety_days")),
        )
        return json.dumps({"reorder_point": res})
    except ValueError as e:
        return f"reorder_point: {e}"
    except Exception as e:
        return f"reorder_point error: {e}"


def tool_roi_pct(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.roi_pct(_f(a.get("gross_profit")), _f(a.get("investment")))
        return json.dumps({"roi_pct": res})
    except ValueError as e:
        return f"roi_pct: {e}"
    except Exception as e:
        return f"roi_pct error: {e}"


def tool_eoq(a: dict) -> str:
    c = _commerce()
    if c is None:
        return _commerce_unavailable()
    try:
        res = c.eoq(
            _f(a.get("annual_units")), _f(a.get("order_cost")),
            _f(a.get("holding_cost_per_unit")),
        )
        return json.dumps({"eoq": res})
    except ValueError as e:
        return f"eoq: {e}"
    except Exception as e:
        return f"eoq error: {e}"


# --------------------------------------------------------------------------- #
# tool registry + schema (read/draft-only: no write, no spend, no Shopify)
# --------------------------------------------------------------------------- #

_TOOL_IMPLS = {
    "landed_unit_cost": tool_landed_unit_cost,
    "price_for_margin": tool_price_for_margin,
    "margin_at_price": tool_margin_at_price,
    "breakeven_units": tool_breakeven_units,
    "reorder_point": tool_reorder_point,
    "roi_pct": tool_roi_pct,
    "eoq": tool_eoq,
}

_TOOLS = [
    {"name": "landed_unit_cost",
     "description": "Compute the fully landed per-unit cost of an inbound order "
                    "(unit cost + freight allocation + duty + extra per-unit fees).",
     "input_schema": {"type": "object", "properties": {
         "unit_cost": {"type": "number", "description": "Supplier price per unit"},
         "qty": {"type": "number", "description": "Order quantity"},
         "freight_total": {"type": "number", "description": "Total freight for the order"},
         "duty_rate": {"type": "number", "description": "Duty as a fraction, e.g. 0.05 for 5%"},
         "extra_per_unit": {"type": "number", "description": "Any other per-unit cost"}},
         "required": ["unit_cost", "qty"]}},
    {"name": "price_for_margin",
     "description": "Closed-form retail price that achieves a target gross margin %, "
                    "given the landed unit cost and payment/platform fee rates.",
     "input_schema": {"type": "object", "properties": {
         "landed_unit": {"type": "number"},
         "target_margin_pct": {"type": "number", "description": "Target margin in percent, e.g. 40"},
         "payment_rate": {"type": "number", "description": "Payment processor rate, default 0.029"},
         "payment_flat": {"type": "number", "description": "Flat per-transaction fee, default 0.30"},
         "platform_rate": {"type": "number", "description": "Marketplace/platform rate, default 0"}},
         "required": ["landed_unit", "target_margin_pct"]}},
    {"name": "margin_at_price",
     "description": "Revenue, fees, COGS, gross profit and margin % for selling ONE unit at a given price.",
     "input_schema": {"type": "object", "properties": {
         "price": {"type": "number"},
         "landed_unit": {"type": "number"},
         "payment_rate": {"type": "number"},
         "payment_flat": {"type": "number"},
         "platform_rate": {"type": "number"}},
         "required": ["price", "landed_unit"]}},
    {"name": "breakeven_units",
     "description": "Units that must sell to cover a block of fixed costs, given price, "
                    "landed unit cost, and fee rates. Returns units and contribution per unit.",
     "input_schema": {"type": "object", "properties": {
         "fixed_costs": {"type": "number"},
         "price": {"type": "number"},
         "landed_unit": {"type": "number"},
         "payment_rate": {"type": "number"},
         "payment_flat": {"type": "number"},
         "platform_rate": {"type": "number"}},
         "required": ["fixed_costs", "price", "landed_unit"]}},
    {"name": "reorder_point",
     "description": "Inventory reorder point = avg daily units * (lead time + safety days).",
     "input_schema": {"type": "object", "properties": {
         "avg_daily_units": {"type": "number"},
         "lead_time_days": {"type": "number"},
         "safety_days": {"type": "number"}},
         "required": ["avg_daily_units", "lead_time_days"]}},
    {"name": "roi_pct",
     "description": "Return on investment percent = gross_profit / investment * 100.",
     "input_schema": {"type": "object", "properties": {
         "gross_profit": {"type": "number"},
         "investment": {"type": "number"}},
         "required": ["gross_profit", "investment"]}},
    {"name": "eoq",
     "description": "Economic Order Quantity = sqrt(2*D*S/H) from annual demand, "
                    "order cost, and per-unit holding cost.",
     "input_schema": {"type": "object", "properties": {
         "annual_units": {"type": "number"},
         "order_cost": {"type": "number"},
         "holding_cost_per_unit": {"type": "number"}},
         "required": ["annual_units", "order_cost", "holding_cost_per_unit"]}},
]

_SYSTEM = (
    "You are Ymir acting as the CFO/COO/CMO of a tiny e-commerce business. "
    "HUMAN-IN-THE-LOOP: you NEVER place orders, never spend money, never "
    "auto-buy, never evade any site terms. You compute margins/landed cost "
    "with the tools and DRAFT recommendations for the human to execute. "
    "You have NO web access in this mode: any supplier, competitor, or market "
    "figure you state is from memory and must be clearly labeled as an "
    "assumption to verify, not researched fact. You cannot touch Shopify here "
    "(store reads and confirmed writes go through the separate shopify "
    "handler). Reply in plain text, tight and useful."
)

_CC_MATH = (
    "\n\nThe Max-plan backend cannot register Ymir's custom commerce tools."
    " Do the arithmetic directly and show it so the user can verify it."
    " Use these definitions:\n"
    "- landed unit = unit cost + freight/quantity + unit cost*duty rate"
    " + extra per unit\n"
    "- gross margin % = (price - landed unit - payment fees - platform fees)"
    " / price * 100\n"
    "- break-even units = ceil(fixed costs / contribution per unit)\n"
    "- reorder point = average daily units * (lead days + safety days)\n"
    "- ROI % = gross profit / investment * 100\n"
    "- EOQ = sqrt(2 * annual units * order cost / holding cost per unit)\n"
    " Never invent a missing number. Ask for it or label a scenario clearly."
)

# Per-intent steer appended to the user's message so the model knows which hat
# to wear. Keys double as the routable intents.
_INTENT_GUIDE = {
    "profit": (
        "Task type: PROFIT. Do the margin / pricing / break-even math with the "
        "commerce tools. Show the numbers and the assumptions. Plain text."
    ),
    "sourcing": (
        "Task type: SOURCING. You cannot search the web right now (supplier "
        "research is not web-grounded — say so). Compute landed cost and "
        "target pricing with the tools, then outline a DRAFT purchase-order "
        "plan (supplier criteria, MOQ, unit cost, freight, landed cost, "
        "suggested retail, margin) with every market figure labeled as an "
        "assumption for the human to verify. Remind them YOU do not order."
    ),
    "csuite": (
        "Task type: C-SUITE BRIEFING. Run the relevant commerce math and give "
        "a short CFO/COO/CMO/CEO briefing: financial health, ops/inventory, "
        "marketing/growth, and 2-3 prioritized recommendations. For live store "
        "numbers, point the user at the shopify handler. Plain text."
    ),
}


def _guess_intent(text: str) -> str:
    """The dispatcher doesn't pass the routed intent to handle(), so infer the
    hat from params (preferred) or the message wording. Default: profit."""
    low = (text or "").lower()
    if any(w in low for w in ("supplier", "sourcing", "source ", "moq",
                              "alibaba", "purchase order", " po ")):
        return "sourcing"
    if any(w in low for w in ("brief", "csuite", "c-suite", "ceo", "cfo",
                              "coo", "cmo", "overview", "how's the business",
                              "state of the business")):
        return "csuite"
    return "profit"


# --------------------------------------------------------------------------- #
# tool loop (async port of jarvis's _run, using ctx.brain._call)
# --------------------------------------------------------------------------- #

async def _run(text: str, intent: str, ctx: Context,
               attachments: list[str] | None = None) -> str:
    """Run the business tool loop and return a plain-text reply."""
    attachments = attachments or []
    model = ctx.config.models.reasoning
    try:
        max_steps = int(ctx.config.limits.agent_max_steps) or _DEFAULT_MAX_STEPS
    except Exception:
        max_steps = _DEFAULT_MAX_STEPS

    intro = text or "(no text)"
    guide = _INTENT_GUIDE.get(intent)
    if guide:
        intro += "\n\n" + guide
    if attachments:
        intro += "\n\nThe user attached these files: " + ", ".join(attachments)
    messages: list = [{"role": "user", "content": intro}]

    try:
        if getattr(ctx.brain, "cc", False):
            # The canonical Max backend cannot accept this module's custom
            # Python tool schemas. A no-tool reasoning pass keeps the feature
            # available without falling into Brain._call, which is hard-locked
            # off, and the explicit formulas keep the arithmetic auditable.
            return await ctx.brain.agent(
                intro, system=_SYSTEM + _CC_MATH, tools=[],
                intent=intent,
            )
        for _ in range(max_steps):
            resp = await ctx.brain._call(
                model, messages, system=_SYSTEM, tools=_TOOLS, max_tokens=2048
            )
            content = resp.get("content", [])
            messages.append({"role": "assistant", "content": content})
            if resp.get("stop_reason") != "tool_use":
                texts = [b.get("text", "") for b in content if b.get("type") == "text"]
                return "\n".join(t for t in texts if t).strip() or "(no reply)"
            # Execute each requested tool (pure math — instant), collect results.
            results = []
            for block in content:
                if block.get("type") != "tool_use":
                    continue
                name, args, tid = block.get("name"), block.get("input", {}) or {}, block.get("id")
                impl = _TOOL_IMPLS.get(name)
                try:
                    out = impl(args) if impl else f"Unknown tool: {name}"
                except Exception as e:  # never let a tool crash the loop
                    out = f"Tool error: {e}"
                results.append({"type": "tool_result", "tool_use_id": tid,
                                "content": _clip(out if isinstance(out, str) else str(out))})
            # Defensive: stop_reason=='tool_use' but no tool_use block emitted.
            # Posting an empty content array would 400 the next call, so fall
            # back to whatever text the assistant gave us.
            if not results:
                texts = [b.get("text", "") for b in content if b.get("type") == "text"]
                return "\n".join(t for t in texts if t).strip() or "I could not complete that request."
            messages.append({"role": "user", "content": results})
        return "I looked into it but ran out of steps. Try narrowing the request."
    except Exception as e:
        return f"Sorry, I hit an error: {e}"


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class BizPlugin(Plugin):
    name = "biz"
    intents = ("profit", "sourcing", "csuite")
    description = (
        "E-commerce CFO/COO/CMO: landed cost, pricing/margins, break-even, "
        "ROI, reorder/EOQ math and sourcing/business briefings (no orders, "
        "no spend)."
    )
    timeout = 180.0

    def catalog_entries(self) -> list[dict]:
        # Per-hat descriptions so the router can discriminate. These three are
        # the keys of `_INTENT_GUIDE`, and each one puts a different task type
        # in front of the model, so the shared line was hiding a real
        # difference: margin math, a draft purchase-order plan, and a whole
        # business briefing are three different answers.
        return [
            {"intent": "profit", "description":
                "E-commerce money math: landed cost, pricing, margin, "
                "break-even, ROI, reorder/EOQ. Shows the numbers and the "
                "assumptions behind them."},
            {"intent": "sourcing", "description":
                "Supplier and purchase-order planning: MOQ, unit cost, "
                "freight, landed cost, target retail, as a DRAFT with every "
                "market figure labelled an assumption. Ymir never orders."},
            {"intent": "csuite", "description":
                "Short CFO/COO/CMO briefing on the business as a whole: "
                "financial health, ops and inventory, growth, and two or three "
                "prioritized recommendations."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        try:
            text = (msg.text or params.get("text") or params.get("query") or "").strip()
            intent = params.get("intent")
            if intent not in _INTENT_GUIDE:
                intent = _guess_intent(text)
            return Reply(text=await _run(text, intent, ctx, msg.attachments))
        except Exception as e:  # belt-and-suspenders: never raise out
            _log.exception("biz handler failed")
            return Reply(text=f"Sorry, I hit an error handling that: {e}")
