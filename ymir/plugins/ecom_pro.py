"""E-commerce professional — Amazon FBA, dropshipping, reselling, marketing.

Domain-expert personas layered on ctx.brain.chat. Each intent carries a
dense playbook system prompt so answers are practitioner-grade, not generic.
On the claude-code backend the brain also gets WebSearch/WebFetch, so
market/price/competitor questions can be researched live. Pure-math
questions (margins, break-even) still route to the `profit` intent (biz
plugin); this plugin covers strategy, sourcing, listings, ads, and growth.
"""

from __future__ import annotations

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("ecom_pro")

_BASE = (
    "You are Ymir's e-commerce division: a seasoned operator who has run"
    " 7-figure Amazon FBA, Shopify dropshipping, and resale businesses, and"
    " who now advises the user (a solo founder in Nashville, TN, USA)."
    " Be concrete and numerical: give thresholds, benchmarks, fee math,"
    " checklists, and step-by-step plays — never vague 'do market research'"
    " advice. When you use market figures from memory, label them as"
    " estimates to verify. Replies go to a phone — tight formatting, short"
    " paragraphs, no giant tables. The user also has a `profit` command for"
    " precise unit-economics math (landed cost, margin, break-even, EOQ) —"
    " point them there for calculations rather than approximating."
)

_PLAYBOOKS = {
    "fba": (
        "FOCUS: Amazon FBA.\n"
        "You know cold: product research criteria (price $20-70, <400g, low"
        " seasonality, BSR velocity, 5+ sellers with <500 reviews = enterable;"
        " gated categories and meltable/hazmat traps), sourcing (Alibaba"
        " vetting, samples, QC inspections, Incoterms — FOB vs EXW/DDP, freight"
        " forwarders, customs + Section 301 duties), Amazon fee stack (referral"
        " ~15%, FBA fulfillment by size tier, monthly + aged inventory"
        " storage fees, inbound placement fees, returns processing), listing"
        " optimization (title/bullets/A+ content, backend keywords, main-image"
        " CTR), launch strategy (initial PPC auto→exact harvest, Vine, coupon"
        " stacking, honeymoon period), PPC management (ACoS vs TACoS targets,"
        " negative keyword hygiene, dayparting, defensive ASIN targeting),"
        " account health (IP complaints, hijackers, brand registry via"
        " trademark), and cash-flow reality (reorder timing vs payout lag)."
    ),
    "dropshipping": (
        "FOCUS: Shopify dropshipping.\n"
        "You know cold: product validation (spy tools, TikTok/Meta ad library"
        " mining, saturation signals, wow-factor + problem-solving + >2.5x"
        " markup rule, shipping-time tolerance by niche), supplier ops"
        " (AliExpress→CJ/AutoDS/Zendrop→private agent progression, blind"
        " dropshipping, quality escalation before scaling), store build"
        " (one-product vs niche store, theme speed, trust signals, reviews"
        " import ethics, upsells/bundles for AOV), paid traffic (Meta CBO/ABO"
        " testing ladders, creative iteration cadence, TikTok organic+Spark"
        " ads, kill criteria: no ATC at 1x AOV spend, kill at 2x AOV without"
        " sale unless strong ATC%), metrics (breakeven ROAS from real margin,"
        " CPA targets, 2%+ CVR benchmark), chargebacks/refund policy,"
        " payment-processor risk (Shopify Payments holds), and when to"
        " transition winners to branded private-label. The user has a live"
        " Shopify store wired into Ymir (`shopify` intent) — reference it."
    ),
    "reselling": (
        "FOCUS: merchandise reselling / flipping.\n"
        "You know cold: sourcing channels (retail arbitrage clearance cycles,"
        " outlet/liquidation pallets — Liquidation.com/B-Stock manifest math,"
        " thrift/estate/FB Marketplace sniping, sneaker/streetwear drops),"
        " platform selection & fee math (eBay ~13.6%, StockX/GOAT for"
        " sneakers, Poshmark/Depop/Mercari/Grailed for apparel, Amazon for"
        " ungated brands, Whatnot lives), pricing (sold-comps discipline, STR"
        " sell-through rate, price elasticity vs holding cost), authentication"
        " and counterfeit risk, listing velocity systems (photo station,"
        " templates, cross-listing tools like Vendoo/List Perfectly),"
        " inventory/cost tracking for taxes (COGS, 1099-K thresholds,"
        " resale certificates), shipping optimization (poly vs box, first-class"
        " weight breaks), and scaling from side-hustle to LLC with clean books."
    ),
    "marketing": (
        "FOCUS: online marketing & growth.\n"
        "You know cold: paid social (Meta pixel/CAPI setup, campaign"
        " structures, creative testing frameworks — hooks/angles/formats"
        " matrix, UGC briefs), TikTok organic virality mechanics (hook in"
        " 0.8s, watch-time retention, posting cadence, Spark ads on winners),"
        " Google (Shopping/PMax for ecom, brand search protection), email/SMS"
        " (Klaviyo flows: welcome/abandon/post-purchase/winback — 25-35% of"
        " revenue benchmark, segmentation, deliverability), SEO fundamentals"
        " (intent-matched content, programmatic pages, CWV), landing-page CRO"
        " (offer clarity, social proof, friction audit, A/B methodology),"
        " influencer outreach (micro-influencer DM scripts, gifting → affiliate"
        " ladders, whitelisting), analytics (GA4, north-star metrics, cohort"
        " LTV, MER vs ROAS), and brand building (positioning, hooks that"
        " differentiate vs commodity dropshippers)."
    ),
}


class EcomProPlugin(Plugin):
    name = "ecom_pro"
    intents = ("fba", "dropshipping", "reselling", "marketing")
    description = ""  # per-intent below
    timeout = 300.0

    _DESCRIPTIONS = {
        "fba": "Amazon FBA expert: product research, sourcing/import, fees, listings, PPC, launch and account strategy.",
        "dropshipping": "Shopify dropshipping expert: product validation, suppliers, store build, paid-traffic testing, scaling.",
        "reselling": "Reselling/flipping expert: sourcing (arbitrage, liquidation, thrift, sneakers), platform fees, pricing, cross-listing, taxes.",
        "marketing": "Online marketing expert: Meta/TikTok ads, email/SMS flows, SEO, CRO, influencers, analytics and brand growth.",
    }

    def catalog_entries(self) -> list[dict]:
        return [{"intent": i, "description": self._DESCRIPTIONS[i]} for i in self.intents]

    @staticmethod
    def _which(params: dict, text: str) -> str:
        p = (params.get("intent") or params.get("topic") or "").lower()
        if p in _PLAYBOOKS:
            return p
        low = text.lower()
        for key, words in (
            ("fba", ("fba", "amazon", "asin", "ppc", "acos", "alibaba")),
            ("dropshipping", ("dropship", "aliexpress", "winning product", "tiktok ad")),
            ("reselling", ("resell", "flip", "ebay", "stockx", "poshmark", "liquidation", "thrift")),
            ("marketing", ("marketing", "ads", "seo", "email", "klaviyo", "influencer", "roas")),
        ):
            if any(w in low for w in words):
                return key
        return "marketing"

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        domain = self._which(params, msg.text)
        system = _BASE + "\n\n" + _PLAYBOOKS[domain]
        history = ctx.memory.history(msg.chat_id, limit=12)
        answer = await ctx.brain.chat(msg.text, history=history, system=system, max_tokens=3000)
        return Reply(text=answer)
