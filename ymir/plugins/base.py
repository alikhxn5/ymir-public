"""Plugin interface and registry.

A plugin is a module in ymir/plugins/ exposing a Plugin subclass. Discovery
is automatic — drop a file in, restart, it routes. No hardcoded registry.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import pkgutil
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable

from .. import capabilities, log
from ..events import Message, Reply

if TYPE_CHECKING:
    from ..approval import Approvals
    from ..brain import Brain
    from ..config import Config
    from ..humanizer import Humanizer
    from ..kernel import Kernel
    from ..memory import Memory
    from ..scheduler import Scheduler
    from ..tasks import TaskManager

_log = log.get("plugins")


@dataclass
class Context:
    """Everything a plugin may need, injected — no module-level globals."""

    config: "Config"
    brain: "Brain"
    memory: "Memory"
    tasks: "TaskManager"
    # send a proactive message to a chat (scheduler jobs, progress updates)
    notify: Callable[[str, Reply], Awaitable[None]]
    approvals: "Approvals" = None
    scheduler: "Scheduler" = None
    humanizer: "Humanizer" = None  # rewrite outbound comms in the user's voice
    kernel: "Kernel" = None  # agentic-OS: spawn/list/kill agent processes
    extras: dict = field(default_factory=dict)  # config.extras block
    #: Every [{"intent", "description"}] entry discovery produced, i.e. the
    #: exact list the ROUTER is shown. `Dispatcher.__init__` fills it in, since
    #: that is where the catalog is assembled. It exists so a plugin can answer
    #: questions ABOUT Ymir's capabilities (the help menu, the chat plugin's
    #: capability summary) from the running system instead of from a paragraph
    #: someone has to remember to edit. Defaults to empty because Context is
    #: built in several places and in a lot of tests, and a surface with no
    #: dispatcher must keep working with no catalog rather than fail.
    catalog: list = field(default_factory=list)
    #: intent -> the intent actually advertised for the same handler. Several
    #: plugins claim synonyms off one description (assignment / coursework /
    #: homework), and the catalog advertises only the canonical one so the
    #: router is not asked to choose between identical lines. The synonyms stay
    #: ROUTABLE, so help has to be able to find them or they become invisible
    #: capabilities: reachable if you already knew the word, undiscoverable
    #: otherwise. Same defaulting rule as `catalog`: a surface built without a
    #: Dispatcher keeps working with an empty map.
    intent_aliases: dict = field(default_factory=dict)


def _principal_of(cls) -> str:
    """A plugin's principal name — its module basename, the key `MANIFEST` uses."""
    return str(getattr(cls, "__module__", "")).rsplit(".", 1)[-1]


def _bind_principal(fn, cls):
    """Wrap one coroutine method so the capability gate knows who is calling.

    The manifest lives in `ymir/capabilities.py`; this is how a brain call made
    three frames deep inside a plugin gets ATTRIBUTED to that plugin. A stack
    walk alone is not enough — `asyncio.create_task` / `asyncio.wait_for` detach
    the frame chain — so the principal is bound to a ContextVar, which a Task
    copies at creation time and therefore carries into background work.

    Wrapping every coroutine the class defines (not just `handle`) covers
    scheduler jobs registered as bound methods, which run long after `handle`
    returned. Purely additive: no signature change, no behaviour change, and a
    failure inside the scope machinery degrades to "unattributed", never to an
    exception in the plugin.
    """
    principal = _principal_of(cls)

    @functools.wraps(fn)
    async def _scoped(self, *args, **kwargs):
        with capabilities.principal_scope(
            principal, getattr(self, "capabilities", None)
        ):
            return await fn(self, *args, **kwargs)

    _scoped.__ymir_principal__ = principal  # type: ignore[attr-defined]
    return _scoped


class Plugin(ABC):
    """One capability. `intents` are what the router can select."""

    name: str = ""
    intents: tuple[str, ...] = ()
    description: str = ""  # one line; shown to the routing model
    timeout: float = 300.0  # per-invocation cap enforced by the dispatcher

    #: OPTIONAL self-declaration of the capabilities this plugin needs — any of
    #: `ymir.capabilities.{PRIVATE_DATA, SEARCH, NETWORK, MAIL, MAIL_WRITE,
    #: REPLY_CHANNEL}`. It can only ever NARROW what the central `MANIFEST`
    #: grants (the two are intersected), never widen it: the authority is the
    #: table in `ymir/capabilities.py`, because a plugin file that could grant
    #: itself an outbound channel would be no boundary at all. Left as None,
    #: the manifest entry stands alone.
    capabilities: tuple[str, ...] | None = None

    def __init_subclass__(cls, **kw):
        """Bind the capability principal around every coroutine the plugin
        defines. Runs once per class at import time."""
        super().__init_subclass__(**kw)
        try:
            for attr, obj in list(vars(cls).items()):
                if attr.startswith("__"):
                    continue
                if inspect.iscoroutinefunction(obj) and not inspect.isasyncgenfunction(obj):
                    setattr(cls, attr, _bind_principal(obj, cls))
        except Exception as e:  # noqa: BLE001 — never block a plugin from loading
            _log.warning("capability binding skipped for %s: %s", cls.__name__, e)

    @abstractmethod
    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply: ...

    async def startup(self, ctx: Context) -> None:
        """Optional: called once at boot (register scheduler jobs, etc.)."""

    def catalog_entries(self) -> list[dict]:
        return [{"intent": i, "description": self.description} for i in self.intents]


def discover() -> list[Plugin]:
    """Import every module in ymir.plugins and instantiate its Plugin classes."""
    import ymir.plugins as pkg

    found: list[Plugin] = []
    for info in pkgutil.iter_modules(pkg.__path__):
        if info.name in ("base",):
            continue
        try:
            mod = importlib.import_module(f"ymir.plugins.{info.name}")
        except Exception as e:  # noqa: BLE001 — a broken plugin must not kill boot
            _log.error("plugin %s failed to import: %s", info.name, e)
            continue
        for obj in vars(mod).values():
            if (
                isinstance(obj, type)
                and issubclass(obj, Plugin)
                and obj is not Plugin
                and obj.__module__ == mod.__name__
            ):
                try:
                    found.append(obj())
                except Exception as e:  # noqa: BLE001
                    _log.error("plugin %s failed to init: %s", info.name, e)
    _log.info("discovered %d plugins: %s", len(found), [p.name for p in found])
    return found
