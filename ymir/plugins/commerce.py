"""Commerce plugin — Phase 0: read-only Shopify status/ledger digest.

Intent "commerce" (+ natural aliases "ledger", "storeops") → a READ-ONLY
digest that pulls orders / inventory / analytics summaries through the
version-pinned Admin GraphQL client in ``_commerce_core`` and formats them into
a tight plain-text iMessage brief. When nothing is configured it replies with a
short setup hint naming the least-privilege custom-app scopes the brief calls
for (read_products / read_orders / read_reports).

Zero mutations, zero consequential actions — this is the "Eyes" foundation of
the phased commerce build (design brief §5, Phase 0). Writes, approvals and
fulfillment all live in later phases; the approval-card formatter and audit
store they need are built (and tested) in ``_commerce_core`` but not wired to
send or mutate anything here.

startup() optionally registers a debounced daily ``commerce_ledger`` scheduler
job that texts the Ledger digest to the owner via ctx.notify. It is OFF by
default (config ``commerce.daily_ledger``) so it never surprises the user, and
it debounces via an atomic JSON state file in DATA/ so a restart can't double-fire.

config.json "commerce" block (unknown keys land in ctx.extras per Ymir
convention):

    "commerce": {
        "enabled": false,
        "api_version": "2025-07",
        "daily_ledger": false,
        "shop_domain": ""
    }
"""

from __future__ import annotations

import json
import time

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin
from . import _commerce_core as core

_log = log.get("plugins.commerce")

_STATE = DATA / "commerce_ledger_state.json"

_LEDGER_HOUR = 8  # default daily digest hour (local)

_SETUP_HINT = (
    "Commerce isn't connected yet. Create a least-privilege Shopify "
    "custom-app Admin API access token with read-only scopes: read_products, "
    "read_orders, read_reports (read_reports unlocks ShopifyQL analytics). "
    'Then add "commerce": {"enabled": true, "shop_domain": '
    '"my-shop.myshopify.com"} to config.json and store the token via the '
    "SHOPIFY_ADMIN_TOKEN env var or the ymir-shopify-token Keychain item. "
    "Everything stays read-only until later phases add approval-gated writes."
)


class CommercePlugin(Plugin):
    name = "commerce"
    intents = ("commerce", "ledger", "storeops")
    description = (
        "Commerce Ledger — READ-ONLY Shopify store digest: recent orders, "
        "revenue, low-stock inventory and analytics summary in one brief "
        "(\"commerce\", \"store ledger\", \"how's the shop\"). No changes made."
    )
    timeout = 180.0

    def catalog_entries(self) -> list[dict]:
        return [
            {"intent": "commerce",
             "description": "READ-ONLY Shopify digest: orders, revenue, "
                            "low-stock inventory, analytics summary."},
            {"intent": "ledger",
             "description": "The daily commerce Ledger brief (P&L pulse) — "
                            "read-only, no mutations."},
            {"intent": "storeops",
             "description": "Read-only store operations status snapshot."},
        ]

    # -- test / DI seams --------------------------------------------------- #

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("commerce", {})
        return cfg if isinstance(cfg, dict) else {}

    def _build_client(self, creds: dict) -> core.GraphQLClient:
        """Build the GraphQL client from resolved creds. Patched in tests."""
        domain, token = core.resolve_credentials(creds)
        return core.GraphQLClient(domain, token)

    def _state_path(self):
        """Debounce-state file path. Patched in tests to a throwaway dir."""
        return _STATE

    # -- handler ----------------------------------------------------------- #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        try:
            cfg = self._cfg(ctx)
            client = self._build_client(cfg)
            if not getattr(client, "configured", False):
                return Reply(text=_SETUP_HINT)
            text = await self._digest(client, ctx, days=30)
            return Reply(text=text)
        except Exception as e:  # never raise out to the dispatcher
            _log.exception("commerce handler failed")
            return Reply(text=f"Sorry, the commerce digest hit a snag: {e}")

    async def _digest(self, client, ctx: Context, days: int = 30) -> str:
        """Gather the read summaries (each best-effort, off the event loop) and
        format the Ledger brief. Any single failed source degrades to a sentinel
        rather than sinking the digest."""
        run = ctx.tasks.run_sync

        async def _safe(fn, *a):
            try:
                return await run(fn, *a)
            except Exception as e:  # noqa: BLE001 — a dead source is dropped
                _log.info("commerce: %s failed: %s", getattr(fn, "__name__", fn), e)
                return core._not_configured()

        shop = await _safe(client.shop_info)
        orders = await _safe(client.orders_summary, days)
        inventory = await _safe(client.inventory_levels)
        analytics = await _safe(client.analytics_summary, days)
        return core.format_ledger_digest(shop, orders, inventory, analytics, days)

    # -- scheduler job ----------------------------------------------------- #

    def _load_state(self) -> dict:
        try:
            raw = json.loads(self._state_path().read_text())
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_state(self, state: dict) -> None:
        # Atomic write: temp file + replace, so a crash mid-write can't corrupt
        # the debounce marker (Ymir convention).
        path = self._state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(path)
        except OSError:
            _log.exception("could not persist commerce ledger state")

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        # Default OFF — the digest job never surprises the user.
        if not cfg.get("daily_ledger"):
            _log.info("commerce: daily_ledger off — ledger job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("commerce: no chat_identifier/scheduler — ledger job not registered")
            return

        async def _daily() -> None:
            # Debounce: one digest per UTC day even across restarts.
            today = time.strftime("%Y-%m-%d", time.gmtime())
            state = self._load_state()
            if state.get("last_sent_day") == today:
                _log.info("commerce: ledger already sent today — debounced")
                return
            try:
                client = self._build_client(cfg)
                if not getattr(client, "configured", False):
                    return
                text = await self._digest(client, ctx, days=30)
            except Exception:  # noqa: BLE001 — best-effort, never crash the loop
                _log.exception("commerce: ledger job failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))
                state["last_sent_day"] = today
                self._save_state(state)

        ctx.scheduler.register("commerce_ledger", _daily, at_hour=_LEDGER_HOUR)
        _log.info("commerce ledger job registered %s", log.kv(hour=_LEDGER_HOUR))
