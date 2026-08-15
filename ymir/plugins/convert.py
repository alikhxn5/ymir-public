"""Convert plugin — convert / compress attached files.

Intent: "convert". Params: {"target": str, "ops": [..], "bitrate": str?}.
  target e.g. "mp3","m4a","wav","pdf","docx","jpg","png","webp"
  ops    e.g. ["compress"], ["merge"], ["split"], ["resize:800x600"]

Ported from jarvis/handlers/convert.py + convert_files.py + convert_audio.py.
The heavy lifting (PyMuPDF / pypdf / pdf2docx / Pillow / ffmpeg) lives in
_convert_lib and runs off the loop via ctx.tasks.run_sync.
"""

from __future__ import annotations

import json
import re

from .. import log
from ..config import DATA
from ..events import Message, Reply
from . import _convert_lib as lib
from .base import Context, Plugin

_log = log.get("plugins.convert")

_HELP_TEXT = (
    "Send me a file and tell me what to do. I can:\n"
    "- Audio/video -> mp3 / m4a / wav (ffmpeg)\n"
    "- PDF -> images (png/jpg/webp), images -> PDF\n"
    "- PDF -> Word (.docx)\n"
    "- Compress / split / merge PDFs\n"
    "- Convert images (png/jpg/webp/heic), resize, compress\n"
    "- Word -> PDF (needs LibreOffice installed)"
)


def _pref(key: str, default=None):
    """Read one key from the shared prefs store (data/prefs.json); never raises."""
    try:
        raw = json.loads((DATA / "prefs.json").read_text())
        if isinstance(raw, dict) and key in raw:
            return raw[key]
    except (OSError, ValueError):
        pass
    return default


def _audio_bitrate(params: dict):
    """Resolve the audio bitrate for a conversion.

    Precedence: an explicit bitrate in the request params -> the user's
    `mp3_bitrate` preference -> None (let the codec keep its default).
    """
    for key in ("bitrate", "mp3_bitrate", "audio_bitrate"):
        val = (params or {}).get(key)
        if val:
            return str(val)
    pref = _pref("mp3_bitrate")
    return str(pref) if pref else None


# Light fallback parsing when the router extracted no params from the text.
_TARGET_RE = re.compile(
    r"\b(?:to|into|as an?|an?)\s+\.?(mp3|m4a|wav|aac|pdf|docx|png|jpe?g|webp|gif|bmp|tiff?|heic)\b",
    re.IGNORECASE,
)
_OP_WORDS = ("compress", "merge", "split")
_RESIZE_RE = re.compile(r"\bresize\s*(?:to\s*)?(\d+%|\d+(?:x\d+)?\b)", re.IGNORECASE)


def _params_from_text(text: str) -> tuple[str, list[str]]:
    """Best-effort target/ops extraction from free-form text."""
    text = text or ""
    target = ""
    m = _TARGET_RE.search(text)
    if m:
        target = m.group(1).lower()
    low = text.lower()
    ops = [w for w in _OP_WORDS if w in low]
    rm = _RESIZE_RE.search(text)
    if rm:
        ops.append(f"resize:{rm.group(1)}")
    return target, ops


def _do_convert(attachments: list[str], target: str, ops: list[str], bitrate) -> Reply:
    """Blocking: run the whole conversion in a worker thread."""
    try:
        # Multi-file operations.
        if "merge" in ops:
            pdfs = [a for a in attachments if lib.ext_of(a) == "pdf"]
            imgs = [a for a in attachments if lib.kind_of(a) == "image"]
            if len(pdfs) >= 2:
                out = lib.merge_pdfs(pdfs)
                return Reply(text="Merged your PDFs.", files=[out])
            if len(imgs) >= 1 and (target == "pdf" or not pdfs):
                out = lib.images_to_pdf(imgs)
                return Reply(text="Combined your images into one PDF.", files=[out])
            return Reply(text="Merge needs at least two PDFs (or images -> PDF).")

        if len(attachments) > 1 and target == "pdf" and all(
            lib.kind_of(a) == "image" for a in attachments
        ):
            out = lib.images_to_pdf(attachments)
            return Reply(text="Combined your images into one PDF.", files=[out])

        # Single-file path (process the first attachment).
        src = attachments[0]
        out = lib.convert_path(src, target, ops, bitrate=bitrate)
        out_ext = lib.ext_of(out)
        if out.endswith(".zip"):
            note = "Done — multiple files, zipped together."
        elif ops and not target:
            note = f"Done ({', '.join(ops)})."
        else:
            note = f"Done — here's your .{out_ext}."
        return Reply(text=note, files=[out])

    except (ValueError, FileNotFoundError) as e:
        return Reply(text=str(e))
    except Exception as e:  # noqa: BLE001 — last-resort guard
        _log.exception("conversion failed")
        return Reply(text=f"Sorry, that conversion failed: {e}")


class ConvertPlugin(Plugin):
    name = "convert"
    intents = ("convert",)
    description = (
        "Convert or compress an ATTACHED file: audio/video->mp3/m4a/wav, "
        "PDF<->images/Word, merge/split/compress PDFs, image formats/resize/HEIC."
    )
    timeout = 600.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        target = lib.norm_target(params.get("target"))
        ops = lib.norm_ops(params.get("ops"))
        if not target and not ops:
            # Router gave us nothing — fall back to parsing the message text.
            target, ops = _params_from_text(msg.text)
        bitrate = _audio_bitrate(params)
        attachments = [a for a in (msg.attachments or []) if a]

        if not attachments:
            return Reply(
                text="Attach a file (audio, video, PDF, image, or Word doc) "
                "and tell me the target format. " + _HELP_TEXT
            )

        _log.info("convert %s", log.kv(
            n=len(attachments), target=target or "-", ops=",".join(ops) or "-"
        ))
        return await ctx.tasks.run_sync(_do_convert, attachments, target, ops, bitrate)
