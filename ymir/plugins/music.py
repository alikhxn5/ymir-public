"""Music plugin — download a SoundCloud/YouTube link to Apple Music via sc2music.

Intent: "music". Params: {"url": str}.
Music goes ONLY through the sc2music CLI (~/.local/bin/sc2music). No new sources.

Ported from jarvis/handlers/music.py:
  1. Pull the link out of params["url"] (falling back to scanning msg.text).
  2. Validate it points at a supported host (soundcloud.com / on.soundcloud.com /
     youtube.com / youtu.be / music.youtube.com).
  3. Run the sc2music CLI via subprocess (off the loop), PATH augmented so the
     bundled yt-dlp / ffmpeg resolve under launchd.
  4. Parse sc2music's •/✓/!/✗ output into a concise Reply.
"""

from __future__ import annotations

import os
import re
import subprocess
import urllib.parse
from pathlib import Path

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.music")

# Path to the sc2music CLI (symlinked into ~/.local/bin on this machine).
SC2MUSIC = str(Path.home() / ".local" / "bin" / "sc2music")

# Hosts sc2music accepts (mirrors its own detect_source()).
_SOUNDCLOUD_HOSTS = ("soundcloud.com",)  # plus *.soundcloud.com
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")  # plus *.youtube.com

# A loose URL grabber for pulling a link out of free-form message text.
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)


def _normalize_host(url: str) -> str | None:
    """Return the bare hostname of *url* (no creds, no port, no leading www.),
    or None if the string does not parse as an http(s) URL."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except (ValueError, TypeError):
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    host = parts.netloc.lower()
    host = host.rpartition("@")[2].partition(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host or None


def supported_host(url: str) -> bool:
    """True if *url* is a SoundCloud or YouTube link sc2music will accept."""
    host = _normalize_host(url)
    if host is None:
        return False
    if host in _SOUNDCLOUD_HOSTS or host.endswith(".soundcloud.com"):
        return True
    if host in _YOUTUBE_HOSTS or host.endswith(".youtube.com"):
        return True
    return False


def _extract_url(params: dict, text: str) -> str | None:
    """Find the link to hand off: prefer params['url'], else scan the text."""
    candidate = (params or {}).get("url")
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    for match in _URL_RE.findall(text or ""):
        if supported_host(match):
            return match
    # Fall back to the first URL-looking token even if unsupported, so the
    # caller can produce a precise "unsupported host" message.
    found = _URL_RE.findall(text or "")
    return found[0] if found else None


# --- output parsing ---------------------------------------------------------
#
# sc2music prints (ANSI suppressed when stdout is not a tty):
#   • <msg>                                    info
#   ✓ saved: <path>                            archived to ~/Music/<src>/
#   ✓ added to Music: <name> — <artist>        added to Music.app
#   ✓ filed into playlist: <name>              routed into a playlist
#   ✓ copied to iCloud Drive: Music/<src>/...  iCloud copy
#   ! <msg>                                    non-fatal warning
#   ✗ <msg>  (to stderr)                       fatal, exit 1
#   done — N track(s) processed                final tally
_RE_ADDED = re.compile(r"^[✓✔]\s*added to Music:\s*(.+)$")
_RE_PLAYLIST = re.compile(r"^[✓✔]\s*filed into playlist:\s*(.+)$")
_RE_DONE = re.compile(r"done\s*[—-]+\s*(\d+)\s*track")
_PREFIX_WARN = ("!", "⚠")
_PREFIX_ERR = ("✗", "✖", "✘", "❌")


def parse_output(stdout: str, stderr: str, returncode: int) -> dict:
    """Distil sc2music output into structured fields."""
    tracks: list[str] = []
    playlists: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    count = 0

    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _RE_ADDED.match(line)
        if m:
            tracks.append(m.group(1).strip())
            continue
        m = _RE_PLAYLIST.match(line)
        if m:
            name = m.group(1).strip()
            if name not in playlists:
                playlists.append(name)
            continue
        m = _RE_DONE.search(line)
        if m:
            try:
                count = int(m.group(1))
            except ValueError:
                pass
            continue
        if line[0] in _PREFIX_WARN:
            warnings.append(line[1:].strip())
        elif line[0] in _PREFIX_ERR:
            errors.append(line[1:].strip())

    # Fatal errors are emitted to stderr (die()).
    for raw in (stderr or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        msg = line[1:].strip() if line[0] in _PREFIX_ERR else line
        if msg and msg not in errors:
            errors.append(msg)

    if count == 0:
        count = len(tracks)

    ok = returncode == 0 and (bool(tracks) or count > 0)
    return {
        "tracks": tracks,
        "playlists": playlists,
        "count": count,
        "warnings": warnings,
        "errors": errors,
        "ok": ok,
    }


def _summarize(parsed: dict) -> str:
    """Build the user-facing Reply text from parsed output."""
    tracks = parsed["tracks"]
    playlists = parsed["playlists"]
    count = parsed["count"]
    warnings = parsed["warnings"]
    errors = parsed["errors"]

    if parsed["ok"]:
        if count == 1 and tracks:
            head = f"Added to Apple Music: {tracks[0]}"
        elif tracks:
            preview = "\n".join(f"  • {t}" for t in tracks[:8])
            more = f"\n  …and {len(tracks) - 8} more" if len(tracks) > 8 else ""
            head = f"Added {count} track(s) to Apple Music:\n{preview}{more}"
        else:
            head = f"Added {count} track(s) to Apple Music."
        if playlists:
            head += "\nPlaylist: " + ", ".join(playlists)
        head += "\nThey'll sync to your iPhone if Sync Library is on."
        soft = [w for w in warnings if "already downloaded" not in w.lower()]
        if soft:
            head += "\nNote: " + "; ".join(soft[:3])
        return head

    if any("already downloaded" in w.lower() for w in warnings):
        return ("That track was already downloaded before — it's already in "
                "your Apple Music library. (Ask me to re-download if you want "
                "a fresh copy.)")
    if any("unsupported url" in w.lower() for w in warnings):
        return ("That link isn't a SoundCloud or YouTube URL I can download. "
                "Send me a soundcloud.com or youtube.com link.")
    substantive_warnings = [
        w for w in warnings if "nothing was downloaded" not in w.lower()
    ]
    if substantive_warnings:
        return "Couldn't add to Apple Music: " + "; ".join(substantive_warnings[:3])
    if errors:
        return "Couldn't add to Apple Music: " + "; ".join(errors[:3])
    return "Couldn't add anything to Apple Music — sc2music returned nothing."


def _run_sc2music(url: str) -> Reply:
    """Blocking: run the sc2music CLI and summarize its output."""
    # Augment PATH so sc2music's deps (yt-dlp/ffmpeg from Homebrew) resolve.
    env = dict(os.environ)
    path = env.get("PATH", "")
    for extra in ("/opt/homebrew/bin", str(Path.home() / ".local" / "bin"),
                  "/usr/local/bin"):
        if extra not in path.split(os.pathsep):
            path = extra + os.pathsep + path
    env["PATH"] = path

    try:
        proc = subprocess.run(
            [SC2MUSIC, url],
            capture_output=True,
            text=True,
            env=env,
            timeout=870,  # downloads + conversion can be slow
        )
    except FileNotFoundError:
        return Reply(text=(
            "Couldn't launch the music downloader (sc2music). It may not "
            "be executable or its Python is missing."
        ))
    except subprocess.TimeoutExpired:
        return Reply(text=(
            "The download took too long and timed out. The link may be a "
            "very large playlist — try a single track."
        ))

    parsed = parse_output(proc.stdout, proc.stderr, proc.returncode)
    return Reply(text=_summarize(parsed))


class MusicPlugin(Plugin):
    name = "music"
    intents = ("music",)
    description = (
        "Save a SoundCloud/YouTube link into the Apple Music library via "
        "sc2music (adds to Music.app; does NOT send a file back)."
    )
    timeout = 900.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        url = _extract_url(params, msg.text)
        if not url:
            return Reply(text=(
                "Send me a SoundCloud or YouTube link and I'll add it to your "
                "Apple Music library."
            ))
        if not supported_host(url):
            return Reply(text=(
                "I can only download from SoundCloud or YouTube "
                "(soundcloud.com, youtu.be, youtube.com, music.youtube.com). "
                f"That link ({url}) isn't supported."
            ))
        if not os.path.exists(SC2MUSIC):
            return Reply(text=(
                "The music downloader (sc2music) isn't installed at "
                f"{SC2MUSIC}. I can't add tracks to Apple Music right now."
            ))

        _log.info("sc2music %s", log.kv(url=url[:80]))
        return await ctx.tasks.run_sync(_run_sc2music, url)
