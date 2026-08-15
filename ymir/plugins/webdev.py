"""Website builder — Ymir designs and scaffolds real, working sites.

Two modes:
- Advice/planning: expert web-dev answers (stack choice, hosting, SEO,
  performance, conversion) via ctx.brain.chat with a senior-engineer persona.
- Build: on the claude-code backend, Ymir shells out to `claude -p` with
  write tools enabled in a fresh project dir under work/sites/<slug>/,
  producing an actual scaffolded site the user can preview and ship. On the
  API backend it returns a complete single-file site inline instead (no
  file-writing tool loop available there).

The e-commerce experts ([[ecom_pro]]) cover store strategy; this covers the
actual building of landing pages, store frontends, and web apps.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from .. import log
from ..config import WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("webdev")

SITES = WORK / "sites"

_PERSONA = (
    "You are Ymir's web-development lead: a senior full-stack engineer and"
    " designer who ships fast, beautiful, high-converting sites. You know"
    " modern stacks cold (Next.js/React, Astro, plain HTML/Tailwind, Shopify"
    " themes/Liquid, static hosting on Vercel/Netlify/Cloudflare Pages),"
    " responsive/mobile-first design, Core Web Vitals and performance, SEO"
    " (semantic HTML, meta/OG, sitemaps, schema.org), accessibility, and"
    " conversion-rate design (clear hero, social proof, single strong CTA,"
    " trust signals). You avoid generic AI-slop aesthetics: distinctive"
    " fonts, cohesive palettes, real visual character matched to the brief —"
    " never default Inter-on-white with a purple gradient. Replies go to a"
    " phone: be concrete and tight."
)

_BUILD_SYSTEM = (
    _PERSONA
    + "\n\nYou are building a site on the user's Mac. Create a clean, complete,"
    " runnable project in the current working directory: real files, sensible"
    " structure, a README with run/deploy steps. Prefer a fast static stack"
    " (HTML + Tailwind via CDN, or Astro) unless the brief needs a framework."
    " Make it look designed, not templated. When done, summarize what you"
    " built and how to preview and deploy it in 3-4 lines."
)


# Coding-session locks (mirror devjob/appfactory): write tools auto-approved
# in the isolated project dir; web tools EXPLICITLY denied — an allowlist alone
# is only auto-approve, the deny list is what actually blocks. Never
# bypassPermissions. Pinned by tests/test_subprocess_perms.py.
_BUILD_ALLOWED = "Write,Edit,Read,Bash,Glob"
_BUILD_DISALLOWED = "WebFetch,WebSearch"
_BUILD_PERMISSION_MODE = "acceptEdits"


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:40] or "site")


class WebDevPlugin(Plugin):
    name = "webdev"
    intents = ("website",)
    description = (
        "Build or plan a website/landing page/web app — designs and scaffolds"
        " real projects (HTML/Tailwind, Astro, Next.js, Shopify themes),"
        " plus hosting, SEO, performance and conversion advice."
    )
    timeout = 600.0

    @staticmethod
    def _wants_build(text: str, params: dict) -> bool:
        if params.get("build") is True:
            return True
        low = text.lower()
        return bool(re.search(r"\b(build|make|create|scaffold|generate|code)\b", low)
                    and re.search(r"\b(site|website|landing|page|store|web app|webapp|portfolio)\b", low))

    @staticmethod
    def _wants_deploy(text: str, params: dict) -> bool:
        if params.get("deploy") is True:
            return True
        return bool(re.search(r"\b(deploy|ship|publish)\b", text.lower()))

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        history = ctx.memory.history(msg.chat_id, limit=10)

        # Planning / advice path (works on any backend).
        if not self._wants_build(msg.text, params):
            answer = await ctx.brain.chat(
                msg.text, history=history, system=_PERSONA, max_tokens=3000
            )
            return Reply(text=answer)

        # Build path.
        if not ctx.brain.cc:
            # API backend: no file-writing tool loop — deliver a complete
            # single-file site inline the user can save as index.html.
            ask = (
                "Build the site described below as a SINGLE self-contained"
                " index.html (inline CSS/JS, Tailwind via CDN allowed, no build"
                " step). Return only the HTML, nothing else.\n\nBrief: "
                + msg.text
            )
            html = await ctx.brain.chat(ask, history=history, system=_BUILD_SYSTEM,
                                        max_tokens=8000)
            SITES.mkdir(parents=True, exist_ok=True)
            out = SITES / f"{_slug(msg.text)}.html"
            out.write_text(html)
            return Reply(
                text=(f"🌐 Built a single-file site → {out.name}. Open it in a"
                      " browser to preview. (For a full multi-file project with"
                      " a framework, switch Ymir to the claude-code backend.)"),
                files=[str(out)],
            )

        # claude-code backend: real scaffold via headless claude with write tools.
        SITES.mkdir(parents=True, exist_ok=True)
        proj = SITES / _slug(msg.text)
        proj.mkdir(parents=True, exist_ok=True)

        def _build() -> str:
            import subprocess
            exe = shutil.which("claude")
            if not exe:
                raise RuntimeError("claude CLI not found for the build backend.")
            import os
            env = {k: v for k, v in os.environ.items()
                   if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
            r = subprocess.run(
                [exe, "-p", f"Build this website here: {msg.text}",
                 "--append-system-prompt", _BUILD_SYSTEM,
                 "--allowedTools", _BUILD_ALLOWED,
                 # Belt-and-suspenders, matching devjob/appfactory: the scaffold
                 # runs with acceptEdits (auto-approve writes) in an isolated
                 # project dir, but must not reach the network — deny web tools so
                 # a build step can't fetch/exfiltrate. (An allowlist alone is only
                 # auto-approve; the deny list is what actually blocks.)
                 "--disallowedTools", _BUILD_DISALLOWED,
                 "--permission-mode", _BUILD_PERMISSION_MODE,
                 "--output-format", "json"],
                cwd=str(proj), env=env, capture_output=True, text=True, timeout=540,
            )
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout)[-400:])
            import json
            try:
                return (json.loads(r.stdout).get("result") or "").strip()
            except json.JSONDecodeError:
                return r.stdout[-800:]

        summary = await ctx.tasks.run_sync(_build)
        files = [p.name for p in sorted(proj.rglob("*")) if p.is_file()][:12]
        body = (f"🌐 Built your site in work/sites/{proj.name}/\n\n{summary}\n\n"
                f"Files: {', '.join(files) or '(none written)'}")

        # Auto-file the built site into iCloud Drive (best-effort; never breaks).
        try:
            from .. import icloudfiler
            if icloudfiler.enabled(ctx.extras):
                dest = await ctx.tasks.run_sync(icloudfiler.file_site, proj)
                if dest:
                    body += f"\n\n☁ Saved to iCloud → Ymir/Sites/{dest.name}"
        except Exception as e:  # noqa: BLE001 — iCloud must never sink the reply
            _log.warning("icloud file_site failed: %s", e)

        # Optional deploy to Vercel — gated, public/outward-facing.
        webdev_cfg = ctx.extras.get("webdev", {}) if ctx.extras else {}
        if self._wants_deploy(msg.text, params) and webdev_cfg.get("deploy_enabled"):
            deploy_msg = await self._deploy(msg, proj, ctx, webdev_cfg)
            body += "\n\n" + deploy_msg
        return Reply(text=body)

    async def _deploy(self, msg: Message, proj: Path, ctx: Context,
                      cfg: dict) -> str:
        """Confirm, deploy to Vercel, optionally Lighthouse-audit. Returns a
        phone-ready status string; never raises."""
        ok = await ctx.approvals.ask(
            msg.chat_id,
            f"Deploy {proj.name} to Vercel? It'll be publicly reachable.",
            ctx.notify,
        )
        if not ok:
            return "🚫 Deploy cancelled — site stays local."

        prod = bool(cfg.get("vercel_prod"))
        token = cfg.get("vercel_token") or ""
        run_lh = cfg.get("run_lighthouse", True)

        def _run_deploy() -> dict:
            import os
            import subprocess

            # Locate the Vercel CLI: prefer a global `vercel`, else `npx vercel`.
            env = dict(os.environ)
            if token:
                env["VERCEL_TOKEN"] = token
            vercel = shutil.which("vercel")
            if vercel:
                cmd = [vercel, "deploy", "--yes"]
            elif shutil.which("npx"):
                cmd = [shutil.which("npx"), "vercel", "deploy", "--yes"]
            else:
                return {"error": (
                    "Vercel CLI not found. Install it (`npm i -g vercel`) or"
                    " make `npx` available, then try again.")}
            if prod:
                cmd.append("--prod")
            if token:
                cmd += ["--token", token]

            try:
                r = subprocess.run(
                    cmd, cwd=str(proj), env=env,
                    capture_output=True, text=True, timeout=300,
                )
            except FileNotFoundError:
                return {"error": "Vercel CLI could not be executed."}
            except subprocess.TimeoutExpired:
                return {"error": "Vercel deploy timed out after 5 minutes."}

            out = (r.stdout or "") + "\n" + (r.stderr or "")
            if r.returncode != 0:
                low = out.lower()
                if "credentials" in low or "log in" in low or "login" in low \
                        or "not authenticated" in low or "no existing credentials" in low:
                    return {"error": (
                        "Vercel isn't logged in. Run `vercel login` (or set a"
                        " vercel_token in the webdev config) and retry.")}
                return {"error": "Vercel deploy failed: " + out.strip()[-300:]}

            # Deployment URL is the last https://…vercel.app-style URL emitted.
            urls = re.findall(r"https?://[^\s]+", out)
            url = urls[-1].rstrip(".,)") if urls else ""
            if not url:
                return {"error": "Deploy ran but no URL was found in output."}
            return {"url": url}

        result = await ctx.tasks.run_sync(_run_deploy)
        if result.get("error"):
            return "⚠ " + result["error"]

        url = result["url"]
        line = f"🚀 Live at {url}"

        if run_lh:
            scores = await ctx.tasks.run_sync(self._lighthouse, url)
            if scores:
                line += ("\n📊 Lighthouse — "
                         + f"perf {scores['performance']}, "
                         + f"a11y {scores['accessibility']}, "
                         + f"best-practices {scores['best-practices']}, "
                         + f"seo {scores['seo']}")
        return line

    @staticmethod
    def _lighthouse(url: str) -> dict | None:
        """Run a Lighthouse audit on url; return category scores 0-100 or None
        if lighthouse isn't installed / the audit fails."""
        import json
        import os
        import subprocess
        import tempfile

        lh = shutil.which("lighthouse")
        if lh:
            cmd = [lh, url]
        elif shutil.which("npx"):
            cmd = [shutil.which("npx"), "lighthouse", url]
        else:
            return None  # not installed — skip gracefully

        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            cmd += ["--quiet", '--chrome-flags=--headless',
                    "--output=json", f"--output-path={path}"]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return None
            if r.returncode != 0:
                return None
            try:
                with open(path) as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                return None
            cats = data.get("categories", {})

            def _pct(key: str) -> int | None:
                c = cats.get(key)
                if not c or c.get("score") is None:
                    return None
                return round(c["score"] * 100)

            out = {}
            for key in ("performance", "accessibility", "best-practices", "seo"):
                v = _pct(key)
                if v is not None:
                    out[key] = v
            return out or None
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
