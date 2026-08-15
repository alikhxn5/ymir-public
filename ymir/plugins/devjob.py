"""devjob — Ymir-as-coder. Ymir makes changes to your own real repos.

Text something like "ymir, add dark mode to free-movie-finder". The repo is
resolved from a config allowlist (never from the message text), an isolated
`claude -p` coding session runs headlessly inside that repo with write tools,
the repo's configured test command runs, and Ymir replies with a summary plus
a real `git diff --stat` — computed in Python, not trusted from the model's
self-report — attaching the full diff as a downloadable file.

Safety is the whole point (see the module docstring in the config allowlist
and the guardrails below): the repo path comes only from an allowlist keyed by
name, every session runs on a fresh branch, and pushing is a separate,
fail-closed approval step. The session's system prompt forbids destructive git
and shell operations.

Runs only on the claude-code (Max-plan) backend — a headless coding tool loop
has no meaning on the API backend, which has no tool loop.
"""

from __future__ import annotations

import datetime as _dt
import difflib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .. import log
from ..config import WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("devjob")

DEVJOB_WORK = WORK / "devjob"

# Default allowlist — merged under whatever the operator puts in config so the
# plugin is useful out of the box but the operator can override any entry.
_DEFAULT_REPOS: dict[str, dict] = {
    "free-movie-finder": {
        "path": "~/free-movie-finder",
        "aliases": ["movies", "fmf"],
        "test": "npm test",
        "notes": "Next.js open-source movie web app.",
    },
    "sc2music": {
        "path": "~/sc2music",
        "aliases": [],
        "test": "pytest -q",
        "notes": "SoundCloud -> Apple Music CLI.",
    },
    "jarvis": {
        "path": "~/jarvis",
        "aliases": [],
        "test": "pytest -q",
        "notes": "Unified iMessage assistant.",
    },
    "soundcloud-converter": {
        "path": "~/soundcloud-converter",
        "aliases": ["surfs", "scdl"],
        "test": "pytest -q",
        "notes": "SURFS research: AI-agent replication of scdl.",
    },
}

# The session runs with write tools but a hard behavioral fence. Ymir is never
# to push, reset, or nuke anything — those are gated outside the model.
_SYSTEM = (
    "You are Ymir working as a senior software engineer inside one of the"
    " user's own git repositories. Make the requested change cleanly and"
    " minimally: follow the repo's existing conventions, keep the diff tight,"
    " and don't reformat unrelated code. Read before you edit. If the change"
    " needs tests, add or update them.\n\n"
    "HARD RULES — never violate these:\n"
    "- NEVER run `git push`, `git reset --hard`, `git rebase`, `git clean`,"
    " force-push, or anything that rewrites history or contacts a remote.\n"
    "- NEVER run `rm -rf`, `sudo`, or any destructive shell command outside the"
    " repo working tree.\n"
    "- Stay inside this repository. Do not touch files elsewhere on the"
    " machine.\n"
    "- You may `git add`/`git commit` your work on the current branch, but"
    " never push it.\n\n"
    "When done, write a tight 3-5 line summary of what you changed and why,"
    " and note anything the user should review."
)

# Belt-and-suspenders: even though these tools aren't in --allowedTools, the
# system prompt forbids them and we also disallow the network tools explicitly.
# Never bypassPermissions. Pinned by tests/test_subprocess_perms.py.
_ALLOWED_TOOLS = "Read,Edit,Write,Bash,Glob,Grep"
_DISALLOWED_TOOLS = "WebFetch,WebSearch"
_PERM_MODE_EXEC = "acceptEdits"  # auto-approve edits; the deny list still wins
_PERM_MODE_PLAN = "plan"         # read-only planning mode


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:32] or "job"


def _strip_repo_name(text: str, names: list[str], aliases: dict[str, str]) -> str:
    """Best-effort: remove a matched repo name/alias token from the task text
    so the change description handed to the session isn't muddied by it."""
    low = text.lower()
    for tok in sorted(list(names) + list(aliases), key=len, reverse=True):
        low_tok = tok.lower()
        idx = low.find(low_tok)
        if idx != -1:
            return (text[:idx] + text[idx + len(tok):]).strip(" ,.-")
    return text.strip()


class DevJobPlugin(Plugin):
    name = "devjob"
    intents = ("devjob",)
    description = (
        "Make a code change in one of the user's own allowlisted git repos —"
        " e.g. 'add dark mode to free-movie-finder', 'fix the failing test in"
        " sc2music'. Runs an isolated coding session on a fresh branch, runs"
        " the repo's tests, and reports a real git diff. Never pushes without"
        " approval."
    )
    timeout = 1200.0

    # ---------------------------------------------------------------- config

    def _repos(self, ctx: Context) -> dict[str, dict]:
        cfg = (ctx.extras or {}).get("devjob", {}) or {}
        repos = dict(_DEFAULT_REPOS)
        for name, entry in (cfg.get("repos") or {}).items():
            if isinstance(entry, dict):
                repos[name] = entry
        return repos

    def _settings(self, ctx: Context) -> dict:
        return (ctx.extras or {}).get("devjob", {}) or {}

    # ------------------------------------------------------------- resolving

    def _resolve(self, text: str, repos: dict[str, dict]) -> tuple[str | None, list[str]]:
        """Return (repo_key, candidates). Selection is by KEY only — never by a
        path in the message. Order: exact name, exact alias, fuzzy name/alias."""
        low = text.lower()
        names = list(repos)

        # alias -> canonical key
        alias_map: dict[str, str] = {}
        for key, entry in repos.items():
            for a in entry.get("aliases") or []:
                alias_map[str(a).lower()] = key

        # 1. exact name as a whole-word token
        for key in names:
            if re.search(rf"\b{re.escape(key.lower())}\b", low):
                return key, []
        # 2. exact alias as a whole-word token
        for alias, key in alias_map.items():
            if re.search(rf"\b{re.escape(alias)}\b", low):
                return key, []
        # 3. fuzzy over tokens in the message against names + aliases
        tokens = re.findall(r"[a-z0-9][a-z0-9._-]{2,}", low)
        vocab = names + list(alias_map)
        hits: list[tuple[float, str]] = []
        for tok in tokens:
            for cand in difflib.get_close_matches(tok, vocab, n=2, cutoff=0.72):
                key = alias_map.get(cand, cand)
                ratio = difflib.SequenceMatcher(None, tok, cand).ratio()
                hits.append((ratio, key))
        if hits:
            hits.sort(reverse=True)
            best = hits[0][1]
            # collect distinct keys within a small margin of the best score
            near = sorted({k for r, k in hits if hits[0][0] - r <= 0.08})
            if len(near) == 1:
                return best, []
            return None, near
        return None, []

    @staticmethod
    def _verify_path(entry: dict) -> Path | None:
        """Resolve the configured path and verify it's a real git repo with no
        symlink escape: the realpath must be a directory containing .git and
        must equal the realpath of the configured path."""
        raw = entry.get("path")
        if not raw:
            return None
        p = Path(os.path.expanduser(str(raw)))
        try:
            real = p.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        # Reject symlink escape: the realpath of the *config* path must match
        # what we resolved (i.e. no component silently redirected elsewhere).
        if os.path.realpath(str(p)) != str(real):
            return None
        if not real.is_dir():
            return None
        if not (real / ".git").exists():
            return None
        return real

    # ------------------------------------------------------------- git utils

    @staticmethod
    def _git(repo: Path, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    # --------------------------------------------------------------- handler

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        # Backend gate: a headless coding tool loop only exists on claude-code.
        if not ctx.brain.cc:
            return Reply(
                text=(
                    "devjob needs the claude-code (Max-plan) backend — it runs a"
                    " headless coding session with write tools, which the API"
                    " backend can't serve. Nothing was changed."
                )
            )

        repos = self._repos(ctx)
        if not repos:
            return Reply(text="No repos are allowlisted for devjob. Add a"
                              " devjob.repos block to config.json.")

        settings = self._settings(ctx)

        # Resolve the target repo from the allowlist by KEY only.
        key, candidates = self._resolve(msg.text, repos)
        if not key:
            names = ", ".join(sorted(repos))
            if candidates:
                return Reply(text=(
                    "Which repo? I couldn't tell between: "
                    + ", ".join(candidates)
                    + f".\nAllowlisted: {names}."
                ))
            return Reply(text=(
                "Which repo should I work in? I only touch allowlisted repos: "
                + names + ".\nSay e.g. 'add dark mode to free-movie-finder'."
            ))

        entry = repos[key]
        repo = self._verify_path(entry)
        if repo is None:
            return Reply(text=(
                f"Repo '{key}' is configured but its path isn't a valid git"
                " checkout on this machine (missing, not a dir, no .git, or a"
                " symlink escape). Not running anything."
            ))

        # Warn on a dirty working tree if config requires a clean tree.
        require_clean = settings.get("require_clean_tree", True)
        st = self._git(repo, "status", "--porcelain")
        dirty = st.returncode == 0 and bool(st.stdout.strip())
        if dirty and require_clean:
            ok = await ctx.approvals.ask(
                msg.chat_id,
                (f"{key} has uncommitted changes. Running a devjob will branch"
                 " off the current (dirty) state and may build on top of them."
                 " Proceed anyway?"),
                ctx.notify,
            )
            if not ok:
                return Reply(text=f"Cancelled — {key} has a dirty working tree.")

        # The change description handed to the session, minus the repo token.
        aliases_flat = {a for e in repos.values() for a in (e.get("aliases") or [])}
        task_text = _strip_repo_name(msg.text, list(repos), {a: a for a in aliases_flat})
        task_text = re.sub(r"^\s*ymir[,:]?\s*", "", task_text, flags=re.I).strip()
        if not task_text:
            task_text = msg.text.strip()

        job_id = uuid.uuid4().hex[:8]
        date = _dt.date.today().isoformat()
        prefix = settings.get("branch_prefix", "ymir/")
        branch = None

        # Create an isolated branch so main is never touched directly.
        if prefix:
            branch = f"{prefix}{_slug(task_text)}-{date}"
            cb = self._git(repo, "checkout", "-b", branch)
            if cb.returncode != 0:
                # branch may already exist; try a unique suffix
                branch = f"{branch}-{job_id}"
                cb = self._git(repo, "checkout", "-b", branch)
                if cb.returncode != 0:
                    return Reply(text=(
                        f"Couldn't create a work branch in {key}: "
                        + (cb.stderr or cb.stdout).strip()[-200:]
                    ))

        timeout_s = float(settings.get("session_timeout_s", 1000))
        plan_only = bool(settings.get("plan_only", False))
        perm_mode = _PERM_MODE_PLAN if plan_only else _PERM_MODE_EXEC

        # Capture the tree state before the session so the diff is real.
        self._git(repo, "add", "-A")
        pre = self._git(repo, "rev-parse", "HEAD")
        pre_head = pre.stdout.strip() if pre.returncode == 0 else None

        def _run_session() -> str:
            exe = shutil.which("claude")
            if not exe:
                raise RuntimeError("claude CLI not found for the devjob backend.")
            # Strip API creds so the session runs on the Max subscription only —
            # a stale key can never override it (mirrors Brain._cc / webdev).
            env = {k: v for k, v in os.environ.items()
                   if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
            r = subprocess.run(
                [exe, "-p", f"Task: {task_text}",
                 "--append-system-prompt", _SYSTEM,
                 "--allowedTools", _ALLOWED_TOOLS,
                 "--disallowedTools", _DISALLOWED_TOOLS,
                 "--permission-mode", perm_mode,
                 "--output-format", "json"],
                cwd=str(repo), env=env, capture_output=True, text=True,
                timeout=timeout_s,
            )
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout)[-400:])
            try:
                data = json.loads(r.stdout)
            except json.JSONDecodeError:
                return r.stdout[-800:]
            if data.get("is_error"):
                raise RuntimeError(str(data.get("result"))[-400:])
            return (data.get("result") or "").strip()

        try:
            summary = await ctx.tasks.run_sync(_run_session)
        except Exception as e:  # noqa: BLE001 — report failure, don't crash dispatcher
            _log.warning("devjob session failed %s", log.kv(repo=key, err=str(e)[:120]))
            summary = f"(session errored: {str(e)[-300:]})"

        # Run the repo's configured test command.
        test_cmd = entry.get("test")
        test_report = "(no test command configured)"
        if test_cmd:
            try:
                env = {k: v for k, v in os.environ.items()
                       if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
                tr = await ctx.tasks.run_sync(
                    lambda: subprocess.run(
                        test_cmd, cwd=str(repo), env=env, shell=True,
                        capture_output=True, text=True, timeout=600,
                    )
                )
                tail = (tr.stdout or "")[-500:] + (tr.stderr or "")[-300:]
                status = "PASS" if tr.returncode == 0 else f"FAIL (exit {tr.returncode})"
                test_report = f"{status}\n{tail.strip()[-600:]}"
            except Exception as e:  # noqa: BLE001
                test_report = f"(tests errored: {str(e)[-200:]})"

        # Compute the REAL diff in Python — don't trust the model's self-report.
        # Include both committed work (vs the pre-session HEAD) and anything
        # still unstaged in the tree.
        diff_full = ""
        stat = ""
        if pre_head:
            self._git(repo, "add", "-A")
            df = self._git(repo, "diff", f"{pre_head}", "--", ":!.git")
            # committed-since-pre plus working-tree changes:
            dcommit = self._git(repo, "diff", pre_head, "HEAD")
            dwork = self._git(repo, "diff", pre_head)
            diff_full = (dwork.stdout or df.stdout or dcommit.stdout or "")
            stat_r = self._git(repo, "diff", "--stat", pre_head)
            stat = stat_r.stdout.strip()
        else:
            df = self._git(repo, "diff")
            diff_full = df.stdout or ""
            stat = self._git(repo, "diff", "--stat").stdout.strip()

        if not stat:
            stat = "(no changes to the working tree)"

        # Write the full diff as an attachable artifact.
        DEVJOB_WORK.mkdir(parents=True, exist_ok=True)
        diff_path = DEVJOB_WORK / f"{job_id}.diff"
        diff_path.write_text(diff_full or "(empty diff)\n")

        branch_line = f"branch {branch}" if branch else "current branch (no branch_prefix set)"
        body = (
            f"🛠 devjob on {key} ({branch_line})\n\n"
            f"{summary}\n\n"
            f"Tests: {test_report}\n\n"
            f"git diff --stat:\n{stat}\n\n"
            f"Full diff attached ({diff_path.name}). NOT pushed — reply to push."
        )

        files = [str(diff_path)] if diff_full.strip() else []

        # Offer a fail-closed push, gated by explicit approval. Only if there's
        # a branch, real changes, and the operator allows pushing at all.
        allow_push = settings.get("allow_push", True)
        if allow_push and branch and diff_full.strip():
            pushed = await ctx.approvals.ask(
                msg.chat_id,
                (f"Push branch '{branch}' of {key} to its remote (origin)? "
                 "This is the only step that touches a remote."),
                ctx.notify,
            )
            if pushed:
                pr = self._git(repo, "push", "-u", "origin", branch, timeout=120)
                if pr.returncode == 0:
                    body += f"\n\n✅ Pushed {branch} to origin."
                else:
                    body += ("\n\n⚠ Push failed: "
                             + (pr.stderr or pr.stdout).strip()[-200:])
            else:
                body += "\n\nLeft on the local branch (not pushed)."

        return Reply(text=body, files=files)
