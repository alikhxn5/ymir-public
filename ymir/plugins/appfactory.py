"""appfactory — recreate / renovate any software into a new iCloud-native app.

Give Ymir a target ("recreate a habit tracker like Streaks", "build a Notes
competitor") and it:
  1. RESEARCHES + writes a concrete BUILD SPEC — an improved version, with a
     SwiftUI + SwiftData + CloudKit (iCloud sync) architecture, data model,
     screens, and App Store notes — saved to ~/AppFactory/<name>/SPEC.md.
  2. SCAFFOLDS the project directory.
  3. On "build <name>", runs a coding agent (Write/Edit/Bash in that dir, on the
     Max plan) to generate the actual app, then reports what it built.

The first flagship build, HabitFlow (a Streaks-style tracker), was authored +
verified this way — its streak engine passes `swift run HabitKitVerify`. The
generated app opens in Xcode; you set your signing team and submit (Ymir never
touches your Apple ID / App Store credentials).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("appfactory")

APP_ROOT = Path.home() / "AppFactory"
_TOOLS = ["WebSearch", "WebFetch"]

_SPEC_SYSTEM = (
    "You are a senior iOS product engineer + designer. The user wants to"
    " recreate and IMPROVE an existing piece of software as a native Apple app"
    " they can ship on the App Store, with full iCloud sync. Produce a concrete,"
    " buildable BUILD SPEC — not marketing fluff. Cover, in tight plain text (no"
    " markdown tables):\n"
    "1. APP NAME (invent a clean, App-Store-friendly name) + one-line pitch.\n"
    "2. KEY FEATURES, and specifically how each IMPROVES on the original.\n"
    "3. TECH STACK: SwiftUI + SwiftData (or Core Data) + CloudKit for iCloud"
    " sync; note any Apple frameworks (WidgetKit, HealthKit, Notifications).\n"
    "4. DATA MODEL: the @Model types + fields (CloudKit-safe: defaults, optional"
    " relationships, no unique constraints).\n"
    "5. SCREENS/VIEWS and the main user flows.\n"
    "6. ICLOUD/CLOUDKIT plan (private database, entitlements).\n"
    "7. APP STORE notes (privacy, what needs a paid dev account, review gotchas).\n"
    "8. A short ordered BUILD TASK LIST an engineer/agent can follow.\n"
    "Research the original briefly with your web tools so the feature list is"
    " accurate and current."
)

# Coding-agent locks (mirror devjob): let it write code, deny network exfil.
# Never bypassPermissions. Pinned by tests/test_subprocess_perms.py.
_CODE_ALLOWED = "Read,Write,Edit,MultiEdit,Glob,Grep,Bash"
_CODE_DISALLOWED = "WebFetch,WebSearch"
_CODE_PERMISSION_MODE = "acceptEdits"

_CODE_SYSTEM = (
    "You are a senior iOS engineer. Build a COMPLETE, well-structured, buildable"
    " SwiftUI + SwiftData + CloudKit iOS app in THIS directory, following the"
    " SPEC.md here. Put the bug-prone pure logic in a separate Swift package with"
    " a runnable verifier (an executable target) and Swift Testing tests, and"
    " `swift build` it to confirm it compiles. Generate the Xcode project with a"
    " project.yml for XcodeGen (run `xcodegen generate`). Add an entitlements"
    " file for iCloud/CloudKit and a README with exact Xcode signing + App Store"
    " steps. Do NOT invent Apple Developer credentials or signing teams — leave"
    " those for the user. Keep code idiomatic and current (iOS 17+)."
)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:40] or "app")


def _strip_target(text: str) -> str:
    return re.sub(
        r"^\s*(recreate|rebuild|renovate|build|make|create|clone|remake)\s+"
        r"(me\s+)?(an?\s+)?(app\s+)?(that\s+is\s+|like\s+|similar\s+to\s+)?",
        "", text or "", flags=re.I,
    ).strip()


def _write_scaffold(name: str, spec: str) -> str:
    proj = APP_ROOT / name
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "SPEC.md").write_text(spec)
    readme = proj / "README.md"
    if not readme.exists():
        readme.write_text(
            f"# {name}\n\nScaffolded by Ymir's app-factory. See SPEC.md for the"
            " build spec.\nSay “build " + name + "” to have Ymir generate the"
            " code, or open it and build in Xcode.\n"
        )
    return str(proj)


def _run_coding_agent(project_dir: str, task: str, timeout: int) -> str:
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not found for the coding backend.")
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    r = subprocess.run(
        [exe, "-p", task,
         "--append-system-prompt", _CODE_SYSTEM,
         "--allowedTools", _CODE_ALLOWED,
         "--disallowedTools", _CODE_DISALLOWED,
         "--permission-mode", _CODE_PERMISSION_MODE,
         "--output-format", "json"],
        cwd=project_dir, env=env, capture_output=True, text=True, timeout=timeout,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-400:])
    try:
        return str(json.loads(r.stdout).get("result", ""))[:1200]
    except json.JSONDecodeError:
        return r.stdout[-800:]


class AppFactoryPlugin(Plugin):
    name = "appfactory"
    intents = ("appfactory", "buildapp", "makeapp", "recreate")
    description = (
        "Recreate/improve any software as a native iCloud-synced Apple app for"
        " the App Store. Describe the target (e.g. 'recreate a habit tracker like"
        " Streaks') → Ymir writes a build spec + scaffolds it; say 'build <name>'"
        " to generate the code. First flagship: HabitFlow."
    )
    timeout = 900.0  # coding runs are long

    def catalog_entries(self) -> list[dict]:
        # Two lines, not four. Speccing and building are genuinely different
        # asks (one writes SPEC.md, the other spends a long coding run against
        # a spec that must already exist), and handle() splits them on the same
        # wording the router sees. `makeapp` and `recreate` said nothing that
        # `appfactory` does not, so they are no longer advertised; both stay in
        # `intents` and stay dispatchable.
        return [
            {"intent": "appfactory", "description":
                "SPEC a native Apple app that recreates or improves some "
                "software ('recreate a habit tracker like Streaks'): Ymir "
                "writes the build spec and scaffolds the project. No code yet."},
            {"intent": "buildapp", "description":
                "GENERATE the code for an app Ymir has already specced, by "
                "name ('build habitflow'). Long coding run, needs an existing "
                "spec."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = msg.text or ""
        low = text.lower()

        # Build mode: "build <name>" against an existing scaffold.
        build_m = re.search(r"\b(?:build|generate|code)\s+([a-z0-9][a-z0-9\- ]{1,40})", low)
        if build_m and any(w in low for w in ("build", "generate", "code it", "write the code")):
            name = _slug(build_m.group(1))
            proj = APP_ROOT / name
            if not (proj / "SPEC.md").exists():
                return Reply(text=f"No spec for “{name}” yet. First tell me what to recreate and I'll spec it.")
            if not ctx.brain.cc:
                return Reply(text="Code generation needs the Max-plan backend.")
            try:
                out = await ctx.tasks.run_sync(
                    _run_coding_agent, str(proj),
                    "Build the app described in SPEC.md in this directory, end to end.",
                    850,
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("appfactory build failed: %s", e)
                # The class name told him nothing. The spec surviving is the
                # part that matters, because a retry starts from it.
                return Reply(text="The build didn't finish. Your spec is safe"
                                  f" at {proj}/SPEC.md, so nothing is lost."
                                  " Want me to retry?")
            return Reply(text=f"🏭 Built {name} in {proj}.\n\n{out}\n\nOpen it in Xcode, set your signing team, and run.")

        # Spec mode (default).
        target = _strip_target(text)
        if not target or len(target) < 3:
            return Reply(text=(
                "What should I recreate? e.g. “recreate a habit tracker like"
                " Streaks” or “build a Notes competitor with iCloud sync.” I'll"
                " write a build spec + scaffold it, then generate the app."
            ))

        if ctx.brain.cc:
            try:
                spec = await ctx.brain.agent(
                    f"Recreate and improve: {target}. Write the build spec.",
                    system=_SPEC_SYSTEM, tools=_TOOLS, chat_id=msg.chat_id or None,
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("appfactory spec failed: %s", e)
                spec = ""
        else:
            spec = await ctx.brain.chat(f"Recreate and improve: {target}. Write the build spec.",
                                        system=_SPEC_SYSTEM, max_tokens=2048)
        spec = (spec or "").strip()
        if not spec:
            return Reply(text="Couldn't draft the spec right now — try again in a moment.")

        # Name from the spec's "APP NAME:" line if present, else the target slug.
        m = re.search(r"app name[:\s]+([A-Za-z0-9][\w &'-]{1,40})", spec, re.I)
        name = _slug(m.group(1)) if m else _slug(target)
        try:
            path = await ctx.tasks.run_sync(_write_scaffold, name, spec)
        except Exception as e:  # noqa: BLE001
            _log.warning("scaffold write failed: %s", e)
            path = str(APP_ROOT / name)

        head = spec if len(spec) <= 1400 else spec[:1400] + "…"
        return Reply(text=(
            f"🏭 Spec ready for “{name}” → saved to {path}/SPEC.md\n\n{head}\n\n"
            f"Say “build {name}” and I'll generate the code (SwiftUI + iCloud)."
        ))
