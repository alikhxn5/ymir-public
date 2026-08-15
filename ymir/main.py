"""Ymir entrypoint — wires everything and supervises the transports."""

from __future__ import annotations

import asyncio
import sys
import time

from . import __version__
from . import config as config_mod
from . import log
from .approval import Approvals
from .brain import Brain
from .config import ROOT
from .humanizer import Humanizer
from .kernel import Kernel
from .events import Reply
from .icloud_sync import ICloudSync
from .memory import Memory
from .plugins.base import Context, discover
from .router import Dispatcher
from .scheduler import Scheduler
from .tasks import TaskManager
from .transports.imessage import IMessageTransport
from .usage import Usage

HEARTBEAT = ROOT / ".heartbeat"


async def _heartbeat() -> None:
    while True:
        HEARTBEAT.touch()
        await asyncio.sleep(15)


def kernel_kwargs(extras: dict, logger) -> dict:
    """Kernel knobs from the optional config.json "kernel" block.

        "kernel": {"max_runtime_s": 600, "max_resumes": 2, "auto_resume": false}

    Every key is optional and a bad value falls back to the Kernel default with
    a warning — a typo here must never stop the daemon booting. `auto_resume`
    stays False unless explicitly set to a real bool: each resume is another
    ~60-90s of a finite Max quota, so the kernel does not re-spend unasked.
    """
    block = extras.get("kernel") if isinstance(extras, dict) else None
    if block is None:
        return {}
    if not isinstance(block, dict):
        logger.warning("config 'kernel' block is not an object — ignoring")
        return {}
    out: dict = {}
    for key, cast in (("max_resumes", int), ("max_runtime_s", float)):
        if key in block:
            try:
                val = cast(block[key])
            except (TypeError, ValueError):
                logger.warning("config kernel.%s is not a %s — using default",
                               key, cast.__name__)
                continue
            if val < 0:
                logger.warning("config kernel.%s is negative — using default", key)
                continue
            out[key] = val
    if "auto_resume" in block:
        if isinstance(block["auto_resume"], bool):
            out["auto_resume"] = block["auto_resume"]
        else:
            logger.warning("config kernel.auto_resume must be true/false — using default")
    return out


def owner_relay(cfg, transports: dict, notify):
    """Build the guest's destination-bound owner relay, or disable it.

    The closure is handed to the isolated guest transport instead of the
    send-anywhere ``notify`` primitive. It exists only when iMessage is
    configured, and it verifies the transport is actually present at send
    time so a missing channel cannot be reported as a successful delivery.
    """
    if not cfg.imessage.enabled:
        return None

    async def relay_to_owner(text: str) -> None:
        if transports.get("imessage") is None:
            raise RuntimeError("iMessage owner channel is unavailable")
        await notify(cfg.imessage.chat_identifier, Reply(text=text))

    return relay_to_owner


def club_handler(ctx):
    """Build the isolated group-chat handler only for an enabled clubroom."""
    from .plugins.clubroom import club_config, group_hooks

    return group_hooks(ctx) if club_config(ctx) else None


async def amain() -> None:
    # Set logging up FIRST so a ConfigError from load() lands in the app log
    # instead of vanishing — otherwise launchd's KeepAlive hot-loops a crashing
    # daemon with no trace of why.
    log.setup()
    _log = log.get("main")
    try:
        cfg = config_mod.load()
    except Exception:
        _log.exception("config load failed — cannot start")
        raise
    _log.info("ymir starting %s", log.kv(
        imessage=cfg.imessage.enabled, web=cfg.web.enabled,
        key="set" if cfg.anthropic_api_key else "MISSING",
    ))

    usage = Usage(cfg.limits.daily_token_cap)
    memory = Memory()
    brain = Brain(cfg, usage, memory)
    tasks = TaskManager(default_timeout=cfg.limits.handler_timeout_s)
    scheduler = Scheduler()

    # iCloud brain-backup: mirror memory.db (consistent snapshot) + JSON state
    # into iCloud Drive on a schedule. A failure here must never block boot.
    try:
        syncer = ICloudSync(cfg, memory)
        syncer.schedule(scheduler)
    except Exception:  # noqa: BLE001
        _log.exception("icloud_sync setup failed (continuing without backup)")

    approvals = Approvals()
    humanizer = Humanizer(cfg, brain)

    transports: dict[str, object] = {}

    async def notify(chat_id: str, reply: Reply) -> None:
        """Proactive send to any chat, routed to the owning transport."""
        if chat_id.startswith("web:"):
            web = transports.get("web")
            if web is not None:
                await web.push(chat_id, reply)  # type: ignore[attr-defined]
            return
        im = transports.get("imessage")
        if im is not None:
            await im.make_send(chat_id)(reply)  # type: ignore[attr-defined]

    # Agentic-OS kernel: spawns/supervises agent processes. Its default owner
    # is the user's self-chat; agents report only to that owner.
    # Optional config.json block (all keys optional):
    #   "kernel": {"max_resumes": 2, "auto_resume": false, "max_runtime_s": 600}
    # auto_resume defaults FALSE on purpose: every dispatch is ~60-90s of a
    # finite Max quota, so the kernel never re-spends without being asked.
    _kern_kw = kernel_kwargs(cfg.extras, _log)
    kernel = Kernel(
        brain, notify,
        default_owner=cfg.imessage.chat_identifier,
        memory=memory,   # persist agent results so a dropped web socket can't lose them
        **_kern_kw,
    )

    ctx = Context(
        config=cfg,
        brain=brain,
        memory=memory,
        tasks=tasks,
        notify=notify,
        approvals=approvals,
        scheduler=scheduler,
        humanizer=humanizer,
        kernel=kernel,
        extras=cfg.extras,
    )
    plugins = discover()
    dispatcher = Dispatcher(ctx, plugins)
    for p in plugins:
        try:
            await p.startup(ctx)
        except Exception:  # noqa: BLE001
            _log.exception("plugin %s startup failed", p.name)

    runners: list = [_heartbeat(), scheduler.run()]
    if cfg.imessage.enabled:
        try:
            club = club_handler(ctx)
        except Exception:  # noqa: BLE001
            _log.exception("clubroom handler unavailable")
            club = None
        im = IMessageTransport(cfg, dispatcher, tasks, club_handler=club)
        transports["imessage"] = im
        runners.append(im.run())
    if cfg.web.enabled:
        try:
            from .transports.web import WebTransport

            web = WebTransport(cfg, dispatcher, ctx)
            transports["web"] = web
            runners.append(web.run())
        except ImportError as e:
            _log.error("web transport unavailable (pip install fastapi uvicorn): %s", e)
    # Guest chatbox — a SEPARATE loopback app on its own port (see
    # transports/guestweb.py). Deliberately handed ONLY (cfg, brain, tasks):
    # no dispatcher, no ctx, no notify, no memory — a guest message must never
    # be able to reach the router or the owner's memory.db. The one thing it
    # does get is a single pre-bound send-to-owner closure (below), which is a
    # text-only, destination-fixed, one-way door and not the notify plumbing.
    # Best-effort: a missing/malformed "guests" block logs and skips; it can
    # never block boot. This is the boot gate only — `guests.enabled` is ALSO
    # re-read per request inside the transport, so flipping it to false revokes
    # every live link without a restart.
    gblock = cfg.extras.get("guests")
    if isinstance(gblock, dict) and gblock.get("enabled") is True:
        try:
            from .transports.guestweb import GuestWebTransport

            # Brief hooks: the ONE deliberate, narrow exception to "guests get
            # only (cfg, brain, tasks)". Each hooks object exposes exactly
            # build/prefs_text/set_pref, all returning text, built here because
            # guestweb must not import plugins. The transport consults it only
            # for a guest whose roster entry ALSO sets "brief": true, so the
            # feature revokes live from config like everything else.
            briefs: dict = {}
            try:
                from .plugins.kinbrief import guest_hooks

                # Which roster id gets the hand-built brief is config, not
                # source: the recipient is a real person and their id does
                # not belong in code.
                kin_gid = str(
                    (cfg.extras.get("kinbrief") or {}).get("guest_id") or "")
                if kin_gid:
                    briefs[kin_gid] = guest_hooks(ctx)
            except Exception:  # noqa: BLE001 — no hooks, no brief commands
                _log.exception("kinbrief guest hooks unavailable")
            # Everyone else with "brief": true gets the general brief, which
            # they configure themselves from the chatbox. The kinbrief
            # recipient keeps their own hand-built one, so that id is skipped
            # here rather than overwritten.
            try:
                from .plugins.guestbrief import guest_hooks as generic_hooks

                for person in (gblock.get("people") or []):
                    if not isinstance(person, dict):
                        continue
                    pid = str(person.get("id") or "")
                    if not pid or pid in briefs or person.get("brief") is not True:
                        continue
                    briefs[pid] = generic_hooks(
                        ctx, pid, str(person.get("name") or pid))
            except Exception:  # noqa: BLE001
                _log.exception("generic guest brief hooks unavailable")
            # The guest -> owner relay, and the ONLY outbound capability the
            # guest app is given. NOT `notify` itself: that takes any chat_id
            # and a whole Reply (files, voice), i.e. a send-anywhere primitive.
            # This closure is pre-bound to the owner's own chat identifier and
            # takes one string, so nothing a guest types can pick a recipient
            # or attach anything, and nothing comes back through it. The
            # transport builds the "who sent this" line itself from the roster
            # entry the invite cookie resolved to.
            relay_to_owner = owner_relay(cfg, transports, notify)

            # The dealership desk, for the guests whose roster entry sets
            # "business": true. Same shape as briefs: one object per guest,
            # holding no brain and no memory, so a business guest reaches the
            # lot numbers and nothing else. Missing wiring denies, never grants.
            desks: dict = {}
            try:
                from .plugins.dealership import guest_desks

                desks = guest_desks(ctx, gblock) or {}
            except Exception:  # noqa: BLE001 — no desk, no business answers
                _log.exception("dealership guest desks unavailable")

            # Public build-proof counters for /gapi/status (ilovemcars.com).
            # `plugins` (discovered above, len 61 at last boot) and process
            # start time are both in scope here.
            _proc_started = time.time()

            def _status_snapshot() -> dict:
                return {"ok": True, "version": __version__,
                        "uptime_s": int(time.time() - _proc_started),
                        "plugins": len(plugins),
                        "ts": int(time.time())}

            guest = GuestWebTransport(cfg, brain, tasks, briefs=briefs,
                                      desks=desks,
                                      send_to_owner=relay_to_owner,
                                      status_snapshot=_status_snapshot)
            transports["guestweb"] = guest
            runners.append(guest.run())
        except Exception:  # noqa: BLE001 — guest chat must never stop the daemon
            _log.exception("guest web transport failed to start — continuing without it")

    try:
        await asyncio.gather(*runners)
    finally:
        await kernel.shutdown()
        await tasks.shutdown()
        await brain.close()
        memory.close()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
