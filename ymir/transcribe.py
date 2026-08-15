"""On-device speech-to-text for inbound audio attachments.

Offline by design: audio never leaves this machine. Best-effort, and every
path fails soft. A missing dependency, an unreadable file, a decode error, or
a timeout all return None (or leave the text unchanged), so the message
pipeline keeps its prior behavior and the daemon never breaks on a voice note.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
from pathlib import Path

from . import log

_log = log.get(__name__)

#: Extensions the web mic and phone attachments can produce. MediaRecorder
#: emits webm/opus on some browsers, m4a on others.
AUDIO_EXT = {
    ".mp3", ".m4a", ".wav", ".aac", ".aiff", ".aif",
    ".ogg", ".flac", ".caf", ".webm", ".opus",
}

#: mlx-whisper repo used when config names none. Turbo is fast on Apple
#: Silicon and accurate enough for spoken messages.
DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"

#: Glossary fed to whisper as an initial prompt so it spells the proper nouns
#: it would otherwise guess phonetically ("Ymir" heard as "Emer", "Alikhan" as
#: "Alighhan"). Config `transcribe.prompt` overrides it; add names here as
#: needed. An empty value disables the bias.
DEFAULT_PROMPT = "Ymir, Alikhan, adeptti."

#: One dedicated worker thread for whisper. `wait_for` cancels the future on
#: timeout while the underlying thread keeps running, so a hung call must not
#: sit on the shared default executor, where it would starve every other
#: `run_in_executor` in the daemon. Here it can strand at most this one thread.
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="transcribe")


def is_audio(path: str) -> bool:
    try:
        return Path(path).suffix.lower() in AUDIO_EXT
    except Exception:
        return False


def _enabled(val) -> bool:
    """Read a config `enabled` value. Missing (None) means on, because the
    owner wants voice on by default. Explicit off shapes turn it off: bool
    False, 0, and the strings "false", "0", "no", "off" in any case."""
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip().lower() not in {"false", "0", "no", "off"}
    return bool(val)


def _ensure_ffmpeg_on_path() -> None:
    # mlx-whisper decodes audio by shelling out to ffmpeg. The launchd daemon
    # runs with a minimal PATH that omits Homebrew, so add the usual ffmpeg
    # locations when the binary is not already resolvable.
    import shutil

    if shutil.which("ffmpeg"):
        return
    current = os.environ.get("PATH", "")
    entries = current.split(os.pathsep)
    extra = [p for p in ("/opt/homebrew/bin", "/usr/local/bin")
             if os.path.isdir(p) and p not in entries]
    if extra:
        os.environ["PATH"] = os.pathsep.join(extra + [current])


def _transcribe_blocking(path: str, model: str, prompt: str) -> str:
    # Imported here, not at module load, so an absent dependency can never
    # break importing this module or booting the daemon.
    import mlx_whisper

    _ensure_ffmpeg_on_path()
    # initial_prompt biases the decoder toward the glossary spellings; pass it
    # only when non-empty so an empty prompt leaves whisper's own behavior.
    opts = {"initial_prompt": prompt} if prompt else {}
    result = mlx_whisper.transcribe(path, path_or_hf_repo=model, **opts)
    return (result.get("text") or "").strip()


async def transcribe(
    path: str, model: str = DEFAULT_MODEL, timeout: float = 60.0,
    prompt: str = DEFAULT_PROMPT,
) -> str | None:
    """Transcribe one audio file, or return None on any failure."""
    if not is_audio(path) or not os.path.exists(path):
        return None
    try:
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(
            _EXECUTOR, _transcribe_blocking, path, model, prompt)
        text = await asyncio.wait_for(fut, timeout)
        return text or None
    except Exception as e:  # noqa: BLE001 (transcription is best-effort)
        _log.warning("transcribe failed %s", log.kv(err=type(e).__name__))
        return None


async def merge_transcripts(
    text: str,
    attachments: list[str],
    model: str = DEFAULT_MODEL,
    enabled: bool | str | int | None = True,
    max_files: int = 3,
    prompt: str = DEFAULT_PROMPT,
) -> str:
    """Return `text` with the transcripts of any audio attachments folded in.

    Returns `text` unchanged when disabled, when there is no audio, or when
    every transcription fails. `enabled` takes the raw config value and
    `_enabled` reads it, so string shapes like "false" turn it off. The audio
    attachments themselves are left in the attachment list so the UI still
    shows the voice bubble.
    """
    if not _enabled(enabled) or not attachments:
        return text
    audio = [a for a in attachments if is_audio(a)][:max_files]
    if not audio:
        return text
    parts: list[str] = []
    for path in audio:
        spoken = await transcribe(path, model=model, prompt=prompt)
        if spoken:
            parts.append(spoken)
    if not parts:
        return text
    joined = " ".join(parts)
    return (text + "\n\n" if text else "") + "[voice transcript: " + joined + "]"
