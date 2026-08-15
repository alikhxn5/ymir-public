"""SoundCloud likes watcher — like a song, Ymir ports it.

Polls the user's SoundCloud likes feed (yt-dlp flat extraction). Every new
like is run through the sc2music CLI, which converts to Apple-ready M4A,
adds it to Music.app (iCloud Music Library syncs it), files it into the
"PortedByYmir" playlist, and copies it to iCloud Drive → Music. Ymir then
texts you what landed.

Also watches artist accounts for new UPLOADS, so a release lands without
anyone having to notice it and press like.

config.json extras block:
    "soundcloud": {
        "user": "your-soundcloud-username",   // soundcloud.com/<user>
        "artists": ["fakemink-archive"],       // soundcloud.com/<name>/tracks
        "poll_minutes": 10,
        "playlist": "PortedByYmir",
        "scan_depth": 25,                      // recent items checked per feed
        "sc2music": "~/sc2music/sc2music"      // path to the sc2music CLI
    }

Failure semantics:
  * Missing sc2music binary → porting pauses (no per-track failure spam, no
    burned retries): one log warning + at most ONE owner text, debounced via
    an atomic JSON state file in DATA/. Resumes by itself once the binary
    reappears.
  * A track that fails MAX_TRIES times is "parked": added to `seen` so it is
    never re-attempted every poll, with its last error persisted in the
    failed-state file. Parked tracks get exactly one automatic retry after
    the sc2music binary recovers.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin
# Same host allowlist rip.py/music.py enforce before handing a URL to
# sc2music/yt-dlp — scraped URLs must clear the exact same bar.
from .music import supported_host

_log = log.get("soundcloud")

SC2MUSIC = Path.home() / "sc2music" / "sc2music"
STATE = DATA / "soundcloud_seen.json"          # ["url", ...] ported or parked
FEEDS = DATA / "soundcloud_feeds.json"         # ["feed-key", ...] already baselined
FAILED = DATA / "soundcloud_failed.json"       # {url: {...}} — see _failed()
BINSTATE = DATA / "soundcloud_sc2music.json"   # {"available": bool, "missing_notified": bool}

# A track whose port keeps failing (e.g. sc2music "already downloaded") is
# retried silently up to this many times, then parked (added to `seen`, last
# error kept in FAILED) so it can never loop. Only the park sends a single
# text — never one per poll. Parked tracks get one retry after sc2music
# recovers from a missing-binary episode.
MAX_TRIES = 3


def _ytdlp() -> str:
    exe = shutil.which("yt-dlp")
    if not exe:
        raise RuntimeError("yt-dlp not found on PATH — brew install yt-dlp")
    return exe


def _fetch_feed(user: str, kind: str, depth: int) -> list[dict]:
    """Newest-first [{url, title}] from soundcloud.com/<user>/<kind>.

    `kind` is "likes" (what the owner liked) or "tracks" (what an artist
    uploaded). Both feeds are flat-extracted the same way and every URL is
    re-validated below, because these are scraped from a remote page.
    """
    proc = subprocess.run(
        [
            _ytdlp(), "--flat-playlist", "--playlist-end", str(depth),
            "--print", "%(webpage_url)s\t%(title)s",
            f"https://soundcloud.com/{user}/{kind}",
        ],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{user}/{kind} fetch failed: {proc.stderr.strip()[-300:]}")
    out = []
    for line in proc.stdout.strip().splitlines():
        url, _, title = line.partition("\t")
        url = url.strip()
        # These URLs are scraped from a REMOTE page (the likes feed) — treat
        # them as untrusted and re-validate against the same SoundCloud/
        # YouTube host allowlist rip.py/music.py enforce, BEFORE they can
        # ever reach sc2music's argv.
        if url.startswith("http") and supported_host(url):
            out.append({"url": url, "title": title.strip() or url})
        elif url:
            _log.warning("skipping non-allowlisted scraped URL host: %r", url[:120])
    return out


def _port_track(url: str, playlist: str, sc2music: Path) -> tuple[bool, str]:
    """Run sc2music on one track. Returns (ok, tail-of-output)."""
    # Defense in depth: URLs also re-enter this path from the persisted
    # FAILED/retry state, so the allowlist is re-checked at the last moment
    # before the URL lands on sc2music's argv.
    if not supported_host(url):
        return False, "refused: URL host is not on the SoundCloud/YouTube allowlist"
    if not sc2music.exists():
        return False, f"sc2music not found at {sc2music}"
    proc = subprocess.run(
        [str(sc2music), url, "--playlist", playlist],
        capture_output=True, text=True, timeout=600,
    )
    tail = (proc.stdout + proc.stderr).strip()[-400:]
    return proc.returncode == 0, tail


def _write_json(path: Path, obj) -> None:
    """Atomic temp+replace state write, owner-only (0600) at creation time
    (delegates to util.write_json_atomic — the old write_text temp file
    landed world-readable 0644)."""
    write_json_atomic(path, obj)


class SoundCloudWatchPlugin(Plugin):
    name = "soundcloud_watch"
    intents = ("soundcloud_sync",)
    description = (
        "SoundCloud likes watcher — sync newly liked songs into Apple Music/"
        "iCloud and the PortedByYmir playlist; also reports watcher status."
    )
    timeout = 900.0

    def _cfg(self, ctx: Context) -> dict:
        c = ctx.extras.get("soundcloud", {})
        artists = c.get("artists") or []
        return {
            "user": c.get("user", ""),
            # Artist accounts whose uploads are watched. Anything that is not
            # a plain handle is dropped rather than pasted into a URL.
            "artists": [
                a.strip().strip("/") for a in artists
                if isinstance(a, str) and a.strip().strip("/")
                and "/" not in a.strip().strip("/")
            ],
            "poll_minutes": float(c.get("poll_minutes", 10)),
            "playlist": c.get("playlist", "PortedByYmir"),
            "scan_depth": int(c.get("scan_depth", 25)),
            "sc2music": Path(str(c.get("sc2music") or SC2MUSIC)).expanduser(),
        }

    @staticmethod
    def _baselined() -> set[str]:
        """Feeds already snapshotted.

        A newly watched artist must not port their whole back catalogue: the
        first poll records what is already there and only later uploads count
        as new. Tracked per feed, so adding a second artist never re-baselines
        (or floods from) the first.
        """
        if FEEDS.exists():
            try:
                return set(json.loads(FEEDS.read_text()))
            except json.JSONDecodeError:
                pass
        return set()

    @staticmethod
    def _save_baselined(keys: set[str]) -> None:
        _write_json(FEEDS, sorted(keys))

    @staticmethod
    def _seen() -> set[str]:
        if STATE.exists():
            try:
                return set(json.loads(STATE.read_text()))
            except json.JSONDecodeError:
                pass
        return set()

    @staticmethod
    def _save_seen(seen: set[str]) -> None:
        _write_json(STATE, sorted(seen))

    @staticmethod
    def _failed() -> dict[str, dict]:
        """{url: {"tries", "error", "title", "parked", "retry_pending"}}.

        Backward-compatible with the legacy {url: attempt_count} format the
        live daemon wrote before parking existed.
        """
        raw = {}
        if FAILED.exists():
            try:
                d = json.loads(FAILED.read_text())
                if isinstance(d, dict):
                    raw = d
            except json.JSONDecodeError:
                pass
        out: dict[str, dict] = {}
        for url, rec in raw.items():
            if isinstance(rec, dict):
                out[str(url)] = {
                    "tries": int(rec.get("tries", 0)),
                    "error": str(rec.get("error", "")),
                    "title": str(rec.get("title", "")),
                    "parked": bool(rec.get("parked", False)),
                    "retry_pending": bool(rec.get("retry_pending", False)),
                }
            else:
                try:
                    tries = int(rec)
                except (TypeError, ValueError):
                    continue
                out[str(url)] = {"tries": tries, "error": "", "title": "",
                                 "parked": False, "retry_pending": False}
        return out

    @staticmethod
    def _save_failed(failed: dict[str, dict]) -> None:
        _write_json(FAILED, failed)

    @staticmethod
    def _binstate() -> dict:
        if BINSTATE.exists():
            try:
                d = json.loads(BINSTATE.read_text())
                if isinstance(d, dict):
                    return d
            except json.JSONDecodeError:
                pass
        return {}

    async def _reconcile_binary(self, ctx: Context, sc2music: Path,
                                notify_chat: str = "",
                                announce: bool = False) -> bool:
        """Track sc2music availability across polls and restarts.

        Missing → warn once per transition (or per startup, via `announce` —
        never per poll) and text the owner at most ONCE, debounced via
        BINSTATE (atomic temp+replace, survives restarts). Recovery → unpark
        every parked track for exactly one automatic retry. Returns whether
        the binary is available now.
        """
        st = self._binstate()
        prev = st.get("available")
        now = sc2music.exists()

        if now:
            if prev is False:
                failed = self._failed()
                seen = self._seen()
                unparked = 0
                for url, rec in failed.items():
                    if rec["parked"]:
                        rec["parked"] = False
                        rec["retry_pending"] = True
                        rec["tries"] = MAX_TRIES - 1  # exactly one more chance
                        seen.discard(url)
                        unparked += 1
                if unparked:
                    self._save_seen(seen)
                    self._save_failed(failed)
                _log.info("sc2music available again at %s %s",
                          sc2music, log.kv(unparked=unparked))
            if prev is not True:
                _write_json(BINSTATE, {"available": True,
                                       "missing_notified": False})
            return True

        if prev is not False or announce:
            _log.warning(
                "sc2music not found at %s — porting paused until it appears "
                "(install it or set soundcloud.sc2music in config.json)",
                sc2music,
            )
        if prev is not False:
            st = {"available": False,
                  "missing_notified": bool(st.get("missing_notified"))}
            _write_json(BINSTATE, st)
        if notify_chat and not st.get("missing_notified"):
            st["missing_notified"] = True
            _write_json(BINSTATE, st)
            await ctx.notify(notify_chat, Reply(text=(
                f"⚠️ SoundCloud watcher: the sc2music CLI is missing at "
                f"{sc2music}. Liked tracks won't be ported until it's back — "
                "I'll resume and retry parked tracks automatically once it is."
            )))
        return False

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not cfg["user"] and not cfg["artists"]:
            _log.warning("no soundcloud.user or .artists configured — watcher idle")
            return

        # Missing-binary detection at startup: one clear log line + one-time
        # (debounced) owner text. The poll job is registered either way so
        # the watcher resumes on its own once the binary appears.
        await self._reconcile_binary(
            ctx, cfg["sc2music"], ctx.config.imessage.chat_identifier,
            announce=True,
        )

        async def job():
            await self._sync(ctx, notify_chat=ctx.config.imessage.chat_identifier)

        ctx.scheduler.register(
            "soundcloud_likes", job, every_hours=cfg["poll_minutes"] / 60.0
        )

    async def _sync(self, ctx: Context, notify_chat: str = "", announce_none=False):
        cfg = self._cfg(ctx)
        if not await self._reconcile_binary(ctx, cfg["sc2music"], notify_chat):
            # No binary → no port attempts, no burned per-track retries, no
            # likes polling. New likes stay unseen and port after recovery.
            return []

        # Every watched feed: the owner's likes plus each artist's uploads.
        feeds: list[tuple[str, str]] = []
        if cfg["user"]:
            feeds.append((cfg["user"], "likes"))
        feeds += [(a, "tracks") for a in cfg["artists"]]

        seen = self._seen()
        baselined = self._baselined()

        # Migration: the likes feed predates per-feed baselining. If anything
        # has ever been seen, that feed is already running and must not be
        # re-baselined (which would silently skip a cycle of real likes).
        if seen and cfg["user"]:
            baselined.add(f"{cfg['user']}/likes")

        candidates: list[dict] = []
        fresh_feeds: list[str] = []

        for user, kind in feeds:
            key = f"{user}/{kind}"
            try:
                items = await ctx.tasks.run_sync(
                    _fetch_feed, user, kind, cfg["scan_depth"]
                )
            except Exception as e:  # noqa: BLE001 — one dead feed must not stop the rest
                _log.warning("feed %s unavailable: %s", key, str(e)[:200])
                continue

            # A feed seen for the first time is recorded, never ported. This is
            # what stops a newly watched artist's whole catalogue from flooding
            # Apple Music on the first poll.
            if key not in baselined:
                seen |= {t["url"] for t in items}
                baselined.add(key)
                fresh_feeds.append(f"{key} ({len(items)})")
                _log.info("feed baselined %s", log.kv(feed=key, items=len(items)))
                continue

            candidates += items

        if fresh_feeds:
            self._save_seen(seen)
            self._save_baselined(baselined)
            if notify_chat:
                await ctx.notify(notify_chat, Reply(
                    text="🎧 Now watching: " + ", ".join(fresh_feeds)
                    + ". Existing tracks were baselined; new ones port automatically."
                ))

        failed = self._failed()
        # Feeds overlap: a liked track is usually also on the artist's own
        # page. Without this, one URL lands in `new` twice and ports twice.
        new, queued = [], set()
        for t in candidates:
            if t["url"] in seen or t["url"] in queued:
                continue
            queued.add(t["url"])
            new.append(t)
        # Unparked tracks owed their one post-recovery retry may have fallen
        # out of the recent-likes window — queue them regardless.
        in_new = {t["url"] for t in new}
        for url, rec in failed.items():
            if rec["retry_pending"] and url not in in_new and url not in seen:
                new.append({"url": url, "title": rec["title"] or url})

        ported, gave_up = [], []
        for t in new:
            url = t["url"]
            ok, tail = await ctx.tasks.run_sync(
                _port_track, url, cfg["playlist"], cfg["sc2music"]
            )
            if ok:
                seen.add(url)
                failed.pop(url, None)
                ported.append(t["title"])
            else:
                # Retry silently, but CAP it: after MAX_TRIES park the track —
                # mark it seen so it can never re-detect + re-notify forever
                # (the "text loop"), keeping the error on file so it gets one
                # automatic retry after sc2music recovers. Only the park
                # sends one message.
                rec = failed.get(url) or {"tries": 0, "error": "", "title": "",
                                          "parked": False, "retry_pending": False}
                rec["tries"] += 1
                rec["error"] = tail
                rec["title"] = t["title"]
                rec["retry_pending"] = False
                failed[url] = rec
                _log.error("port failed (try %d/%d) %s: %s",
                           rec["tries"], MAX_TRIES, url, tail)
                if rec["tries"] >= MAX_TRIES:
                    rec["parked"] = True
                    seen.add(url)
                    gave_up.append(t["title"])
            self._save_seen(seen)
            self._save_failed(failed)

        if notify_chat and (ported or gave_up):
            lines = []
            if ported:
                lines.append("🎧 Ported to Apple Music → PortedByYmir:")
                lines += [f"  • {t}" for t in ported]
            if gave_up:
                lines.append(
                    f"✗ Couldn't port after {MAX_TRIES} tries (skipping): "
                    + ", ".join(gave_up)
                )
            await ctx.notify(notify_chat, Reply(text="\n".join(lines)))
        return ported

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = self._cfg(ctx)
        if not cfg["user"]:
            return Reply(text=(
                "SoundCloud watcher isn't configured — add your username to"
                ' config.json: "soundcloud": {"user": "<name>"} (soundcloud.com/<name>).'
            ))
        ported = await self._sync(ctx, notify_chat="")
        if not cfg["sc2music"].exists():
            return Reply(text=(
                f"🎧 Likes watcher: paused — the sc2music CLI is missing at"
                f" {cfg['sc2music']}. Install it (or point soundcloud.sc2music"
                " at it) and porting resumes automatically, including one"
                " retry of any parked tracks."
            ))
        seen = len(self._seen())
        if ported:
            return Reply(text="🎧 Synced now:\n" + "\n".join(f"  • {t}" for t in ported))
        return Reply(text=(
            f"🎧 Likes watcher: up to date. Tracking soundcloud.com/{cfg['user']},"
            f" {seen} likes seen, polling every {cfg['poll_minutes']:.0f} min,"
            f" playlist “{cfg['playlist']}”."
        ))
