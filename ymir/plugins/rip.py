"""Rip plugin — download a SoundCloud/YouTube link and return an MP3 FILE.

Intent: "rip". Params: {"url": str}.

Distinct from the "music" intent (which adds tracks to Apple Music via the
sc2music CLI). "rip" hands the user an actual .mp3 attachment back so they can
keep / forward the file.

Ported from jarvis/handlers/rip.py. Pipeline (no shell — argv lists only):
  1. Pull the link out of params["url"], falling back to scanning msg.text.
  2. Validate the host (soundcloud / youtube / youtu.be / music.youtube).
  3. Pre-flight: yt-dlp metadata JSON (no download) for duration/title; reject
     anything over the configured cap so we never blast a giant file.
  4. Download bestaudio into a work dir; yt-dlp's FFmpegExtractAudio +
     metadata + thumbnail postprocessors produce a tagged .mp3 at the bitrate
     from the "mp3_bitrate" preference.
  5. Reply(text="🎵 <title>", files=[mp3path]).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

from .. import log
from ..config import DATA, WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.rip")

# --- host validation --------------------------------------------------------

_SOUNDCLOUD_HOSTS = ("soundcloud.com",)  # plus *.soundcloud.com
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")  # plus *.youtube.com

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

# Default maximum track length (seconds) before we refuse, to keep texts sane.
DEFAULT_MAX_SECONDS = 20 * 60


def _normalize_host(url: str) -> str | None:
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
    host = _normalize_host(url)
    if host is None:
        return False
    if host in _SOUNDCLOUD_HOSTS or host.endswith(".soundcloud.com"):
        return True
    if host in _YOUTUBE_HOSTS or host.endswith(".youtube.com"):
        return True
    return False


def _extract_url(params: dict, text: str) -> str | None:
    candidate = (params or {}).get("url")
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    for match in _URL_RE.findall(text or ""):
        if supported_host(match):
            return match
    found = _URL_RE.findall(text or "")
    return found[0] if found else None


# --- preferences (read-only view of data/prefs.json, owned by meta.py) ------

_BITRATE_RE = re.compile(r"^\d{2,4}k?$", re.IGNORECASE)


def _pref(key: str, default):
    """Read one key from the shared prefs store; never raises."""
    try:
        raw = json.loads((DATA / "prefs.json").read_text())
        if isinstance(raw, dict) and key in raw:
            return raw[key]
    except (OSError, ValueError):
        pass
    return default


def _bitrate() -> str:
    """Resolve the configured MP3 bitrate, validated. Falls back to 192k."""
    raw = str(_pref("mp3_bitrate", "192k") or "").strip().lower()
    if not _BITRATE_RE.match(raw):
        return "192k"
    if not raw.endswith("k"):
        raw += "k"
    return raw


def _max_seconds() -> int:
    """Resolve the max track length (seconds) before we refuse."""
    try:
        return int(_pref("rip_max_seconds", DEFAULT_MAX_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_MAX_SECONDS


# --- tool discovery ---------------------------------------------------------

_EXTRA_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
)


def _augmented_path() -> str:
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep)
    for extra in _EXTRA_PATH_DIRS:
        if extra not in parts:
            parts.insert(0, extra)
    return os.pathsep.join(parts)


def _which(name: str) -> str | None:
    return shutil.which(name, path=_augmented_path())


# --- command construction ---------------------------------------------------


def build_metadata_cmd(yt_dlp_bin: str, url: str) -> list[str]:
    """yt-dlp argv that dumps a single track's metadata as JSON, no download."""
    return [
        yt_dlp_bin,
        "--no-playlist",
        "--skip-download",
        "--no-warnings",
        "--dump-single-json",
        "--",
        url,
    ]


def build_download_cmd(
    yt_dlp_bin: str,
    url: str,
    out_template: str,
    bitrate: str,
    ffmpeg_location: str | None = None,
) -> list[str]:
    """yt-dlp argv that downloads bestaudio and post-processes to tagged MP3.

    All values flow in as discrete list elements — no shell, no interpolation,
    and the trailing '--' guarantees the URL is treated as a positional.
    """
    cmd = [
        yt_dlp_bin,
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", bitrate,
        "--embed-metadata",
        "--embed-thumbnail",
        "--add-metadata",
        "-o", out_template,
    ]
    if ffmpeg_location:
        cmd += ["--ffmpeg-location", ffmpeg_location]
    cmd += ["--", url]
    return cmd


# --- error classification ---------------------------------------------------


def _classify_error(stderr: str, stdout: str = "") -> str:
    """Map a yt-dlp failure blob to a friendly, specific message."""
    blob = ((stderr or "") + "\n" + (stdout or "")).lower()
    if "age" in blob and ("restrict" in blob or "confirm" in blob or "sign in" in blob):
        return ("That track is age-restricted, so I can't download it without "
                "signing in. Try a different link.")
    if "sign in to confirm" in blob or "not a bot" in blob:
        return ("YouTube is asking me to sign in to confirm I'm not a bot for "
                "that one — I can't rip it right now.")
    if "private video" in blob or "this video is private" in blob:
        return "That video is private, so I can't download it."
    if "video unavailable" in blob or "no longer available" in blob or "removed" in blob:
        return "That track is unavailable or has been removed."
    if "members-only" in blob or "members only" in blob:
        return "That's a members-only video — I can't download it."
    if "unable to extract" in blob or "unsupported url" in blob:
        return ("I couldn't read that link — it may not be a downloadable "
                "track, or the site changed. Try a direct track URL.")
    if "http error 4" in blob or "404" in blob:
        return "That link 404'd — double-check it points at a real track."
    if "geo" in blob and "restrict" in blob:
        return "That track is geo-restricted and isn't available here."
    return ("The download failed. The link may be unsupported, private, or "
            "temporarily unavailable — try again or send a different one.")


# --- metadata pre-flight ----------------------------------------------------


def _probe(yt_dlp_bin: str, url: str, env: dict) -> tuple[dict | None, str]:
    """Blocking: fetch track metadata JSON. Returns (info_or_None, error)."""
    try:
        proc = subprocess.run(
            build_metadata_cmd(yt_dlp_bin, url),
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return None, ("Timed out reading that link's details. The site may be "
                      "slow — try again in a moment.")
    except OSError:
        return None, ("Couldn't run the downloader (yt-dlp). It may not be "
                      "installed or executable.")
    if proc.returncode != 0:
        return None, _classify_error(proc.stderr, proc.stdout)
    try:
        info = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None, ""  # no metadata, but not necessarily fatal
    if not isinstance(info, dict):
        return None, ""
    return info, ""


def _title_for(info: dict | None, fallback: str) -> str:
    """Build a display title 'Title — Artist' from yt-dlp metadata."""
    if not isinstance(info, dict):
        return fallback
    title = (info.get("track") or info.get("title") or "").strip()
    artist = (info.get("artist") or info.get("uploader") or info.get("creator") or "").strip()
    if title and artist and artist.lower() not in title.lower():
        return f"{title} — {artist}"
    return title or fallback


def _fmt_duration(seconds: int) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{s:02d}s"


def _find_mp3(tmpdir: str) -> str | None:
    """Return the path of the produced .mp3 in *tmpdir* (newest if several)."""
    try:
        mp3s = [
            os.path.join(tmpdir, n)
            for n in os.listdir(tmpdir)
            if n.lower().endswith(".mp3")
        ]
    except OSError:
        return None
    if not mp3s:
        return None
    mp3s.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return mp3s[0]


def _cleanup(tmpdir: str) -> None:
    try:
        shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def _rip(url: str) -> Reply:
    """Blocking: the full probe + download + convert pipeline."""
    yt_dlp_bin = _which("yt-dlp")
    if not yt_dlp_bin:
        return Reply(text=(
            "The downloader (yt-dlp) isn't installed, so I can't rip that "
            "to an MP3. Install it with 'brew install yt-dlp'."
        ))
    ffmpeg_bin = _which("ffmpeg")
    if not ffmpeg_bin:
        return Reply(text=(
            "ffmpeg isn't installed, so I can't convert that to MP3. "
            "Install it with 'brew install ffmpeg'."
        ))
    ffmpeg_location = str(Path(ffmpeg_bin).parent)

    env = dict(os.environ)
    env["PATH"] = _augmented_path()

    bitrate = _bitrate()
    max_seconds = _max_seconds()

    # Pre-flight: read duration/title (and surface specific errors early).
    info, probe_err = _probe(yt_dlp_bin, url, env)
    if info is None and probe_err:
        return Reply(text=probe_err)

    duration = None
    if isinstance(info, dict):
        try:
            duration = int(info.get("duration") or 0) or None
        except (TypeError, ValueError):
            duration = None
    if duration and duration > max_seconds:
        return Reply(text=(
            f"That track is {_fmt_duration(duration)} long — over my "
            f"{_fmt_duration(max_seconds)} limit for texting files. "
            "Try a shorter track."
        ))

    # Download + convert into a work dir.
    WORK.mkdir(exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="ymir-rip-", dir=str(WORK))
    out_template = os.path.join(tmpdir, "%(title).180B.%(ext)s")
    cmd = build_download_cmd(yt_dlp_bin, url, out_template, bitrate, ffmpeg_location)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=840,
        )
    except subprocess.TimeoutExpired:
        _cleanup(tmpdir)
        return Reply(text=(
            "The download took too long and timed out. Try a shorter track."
        ))
    except OSError:
        _cleanup(tmpdir)
        return Reply(text=(
            "Couldn't run the downloader (yt-dlp). It may not be installed "
            "or executable."
        ))

    if proc.returncode != 0:
        msg = _classify_error(proc.stderr, proc.stdout)
        _cleanup(tmpdir)
        return Reply(text=msg)

    mp3 = _find_mp3(tmpdir)
    if not mp3:
        _cleanup(tmpdir)
        return Reply(text=(
            "The download finished but I couldn't find the MP3 afterward. "
            "Something went wrong with the conversion — try again."
        ))

    title = _title_for(info, Path(mp3).stem)
    # The file is intentionally left in WORK; the transport reads it after we
    # return. (A sweep can GC ymir-rip-* dirs.)
    return Reply(text=f"🎵 {title}", files=[mp3])


class RipPlugin(Plugin):
    name = "rip"
    intents = ("rip",)
    description = (
        "Rip a SoundCloud/YouTube link to an MP3 and send the audio FILE back "
        "(use when the user wants the file itself, not their Apple Music library)."
    )
    timeout = 900.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        url = _extract_url(params, msg.text)
        if not url:
            return Reply(text=(
                "Send me a SoundCloud or YouTube link and I'll rip it to an "
                "MP3 and text the file back."
            ))
        if not supported_host(url):
            return Reply(text=(
                "I can only rip from SoundCloud or YouTube (soundcloud.com, "
                "youtu.be, youtube.com, music.youtube.com). That link "
                f"({url}) isn't supported."
            ))
        _log.info("rip %s", log.kv(url=url[:80]))
        return await ctx.tasks.run_sync(_rip, url)
