"""Voice input/output — pure, blocking helpers run off the event loop.

All functions here are synchronous and are meant to be called via
``tasks.run_sync(...)`` from a transport, never directly on the loop.

Transcription prefers the ``mlx_whisper`` CLI (Apple-Silicon-native), then
falls back to the plain ``whisper`` CLI or a whisper.cpp binary. Synthesis
uses stock macOS ``say`` + ``afconvert`` — no third-party dependency.

If no whisper tool is installed, ``transcribe`` returns "" and logs a clear
warning rather than crashing, so the text flow is never broken.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import log
from .config import WORK

_log = log.get("voice")

AUDIO_EXTS = {".caf", ".m4a", ".mp3", ".wav", ".aiff", ".aif", ".amr"}


def is_audio(path: str) -> bool:
    """True if ``path`` looks like an audio file we can transcribe."""
    if not path:
        return False
    return Path(path).suffix.lower() in AUDIO_EXTS


# ------------------------------------------------------------------ conversion


def _to_wav16k(path: str) -> str:
    """Convert any audio file to mono 16 kHz 16-bit LE WAV via afconvert.

    Returns the path to the produced .wav (in a temp dir). Raises on failure.
    """
    src = Path(path)
    out = Path(tempfile.gettempdir()) / f"ymir-voice-{uuid.uuid4().hex[:8]}.wav"
    proc = subprocess.run(
        ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
         str(src), str(out)],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError(f"afconvert failed: {proc.stderr.strip()}")
    return str(out)


# ---------------------------------------------------------------- transcription


def _run_capture(cmd: list[str], timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _transcribe_mlx(wav: str, cfg) -> str | None:
    """mlx_whisper CLI -> transcript, or None if unavailable/failed."""
    if not shutil.which("mlx_whisper"):
        return None
    outdir = Path(tempfile.mkdtemp(prefix="ymir-mlx-"))
    cmd = [
        "mlx_whisper", wav,
        "--model", cfg.model,
        "--output-format", "txt",
        "--output-dir", str(outdir),
    ]
    proc = _run_capture(cmd)
    if proc.returncode != 0:
        _log.warning("mlx_whisper failed: %s", proc.stderr.strip()[:400])
        return None
    txts = list(outdir.glob("*.txt"))
    if not txts:
        _log.warning("mlx_whisper produced no .txt output")
        return None
    return txts[0].read_text(errors="replace").strip()


def _transcribe_whisper(wav: str, cfg) -> str | None:
    """Plain openai-whisper CLI -> transcript, or None if unavailable/failed."""
    if not shutil.which("whisper"):
        return None
    outdir = Path(tempfile.mkdtemp(prefix="ymir-whisper-"))
    cmd = [
        "whisper", wav,
        "--model", "base",
        "--output_format", "txt",
        "--output_dir", str(outdir),
    ]
    proc = _run_capture(cmd)
    if proc.returncode != 0:
        _log.warning("whisper failed: %s", proc.stderr.strip()[:400])
        return None
    txts = list(outdir.glob("*.txt"))
    if not txts:
        return None
    return txts[0].read_text(errors="replace").strip()


def _transcribe_cpp(wav: str, cfg) -> str | None:
    """whisper.cpp binary (path from cfg.whisper_cpp_bin) -> transcript."""
    binpath = (cfg.whisper_cpp_bin or "").strip()
    if not binpath or not Path(binpath).expanduser().exists():
        return None
    # whisper.cpp writes <wav>.txt next to the input with --output-txt.
    cmd = [str(Path(binpath).expanduser()), "-f", wav, "-otxt", "-nt"]
    proc = _run_capture(cmd)
    if proc.returncode != 0:
        _log.warning("whisper.cpp failed: %s", proc.stderr.strip()[:400])
        # whisper.cpp also prints the transcript on stdout with -nt
        return (proc.stdout or "").strip() or None
    txt = Path(wav + ".txt")
    if txt.exists():
        return txt.read_text(errors="replace").strip()
    return (proc.stdout or "").strip() or None


def transcribe(path: str, cfg) -> str:
    """Transcribe an audio file to text. Never raises.

    Converts to 16 kHz WAV, then tries mlx_whisper, whisper, whisper.cpp in
    order per cfg.engine preference. Returns "" if nothing is available.
    """
    try:
        wav = _to_wav16k(path)
    except Exception as e:  # noqa: BLE001
        _log.warning("could not convert %s to wav: %s", path, e)
        return ""

    # Ordering: honour cfg.engine first, then fall back through the rest.
    order = {
        "mlx-whisper": (_transcribe_mlx, _transcribe_whisper, _transcribe_cpp),
        "whisper": (_transcribe_whisper, _transcribe_mlx, _transcribe_cpp),
        "whisper.cpp": (_transcribe_cpp, _transcribe_mlx, _transcribe_whisper),
    }.get(cfg.engine, (_transcribe_mlx, _transcribe_whisper, _transcribe_cpp))

    try:
        for fn in order:
            text = fn(wav, cfg)
            if text:
                _log.info("transcribed %s", log.kv(chars=len(text), via=fn.__name__))
                return text
    except Exception as e:  # noqa: BLE001
        _log.warning("transcription error: %s", e)
        return ""
    finally:
        try:
            Path(wav).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    _log.warning(
        "no whisper tool available — install one to enable voice input "
        "(pip install mlx-whisper into ~/ymir/.venv)"
    )
    return ""


# ----------------------------------------------------------------- synthesis

# ⚡ and the other reply glyphs the transport prepends, plus markdown noise.
_REPLY_GLYPHS = "⚡🤖🎬▶📺💵🔎⚠✅❌⏳⏹"
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF"
    "️"
    "]+",
    flags=re.UNICODE,
)
_MD_RE = re.compile(r"[*_`#>~]|\[|\]|\(https?://[^)]+\)")


def _clean_for_speech(text: str) -> str:
    t = text.lstrip()
    # drop a leading reply glyph the transport may have prepended
    while t and t[0] in _REPLY_GLYPHS:
        t = t[1:].lstrip()
    t = _EMOJI_RE.sub("", t)
    t = _MD_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def synthesize(text: str, cfg) -> str:
    """Speak ``text`` with macOS ``say``; return path to the audio file.

    Produces an .aiff, and if cfg.out_format == "m4a" transcodes to AAC .m4a.
    Text is stripped of markdown/emoji/reply-glyph and capped at cfg.max_chars.
    Returns "" if there is nothing to say or synthesis fails.
    """
    speech = _clean_for_speech(text or "")
    if not speech:
        return ""
    cap = int(cfg.max_chars or 600)
    if len(speech) > cap:
        speech = speech[:cap].rsplit(" ", 1)[0] + "…"

    WORK.mkdir(exist_ok=True)
    stem = WORK / f"voice-{uuid.uuid4().hex[:8]}"
    aiff = f"{stem}.aiff"
    cmd = ["say", "-v", cfg.say_voice, "-r", str(int(cfg.say_rate)),
           "-o", aiff, speech]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not Path(aiff).exists():
        _log.warning("say failed: %s", proc.stderr.strip()[:400])
        return ""

    if (cfg.out_format or "m4a").lower() == "m4a":
        m4a = f"{stem}.m4a"
        conv = subprocess.run(
            ["afconvert", "-f", "m4af", "-d", "aac", aiff, m4a],
            capture_output=True, text=True, timeout=120,
        )
        Path(aiff).unlink(missing_ok=True)
        if conv.returncode != 0 or not Path(m4a).exists():
            _log.warning("afconvert to m4a failed: %s", conv.stderr.strip()[:400])
            return ""
        return m4a
    return aiff
