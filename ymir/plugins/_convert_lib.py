"""_convert_lib — document / image / audio conversion helpers for convert.py.

Not a plugin (no Plugin subclass): discovery imports it and finds nothing to
register. All functions here are BLOCKING and must run via ctx.tasks.run_sync.

Ported from jarvis/handlers/convert_files.py + convert_audio.py.

ENVIRONMENT (verified on this machine):
  - System tools LibreOffice / ImageMagick / poppler / ghostscript / qpdf are
    NOT installed. We rely on pip libraries and never crash on a missing
    optional tool.
  - PyMuPDF (fitz): PDF text extraction + render PDF pages, PDF re-save
    (best-effort compress).
  - pypdf: PDF merge / split.
  - pdf2docx: PDF -> Word (.docx).
  - Pillow (+ pillow_heif): image convert / resize / compress, HEIC -> JPG.
  - ffmpeg: audio/video conversion (Homebrew).
  - Word (.docx) -> PDF: best-effort via 'soffice'/'libreoffice' on PATH, else
    a friendly error telling the user to 'brew install --cask libreoffice'.

Output files are written under ymir.config.WORK.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile

from ..config import WORK

# ---------------------------------------------------------------------------
# Constants / capability detection
# ---------------------------------------------------------------------------

_IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "heic", "heif"}
_DOC_EXTS = {"pdf", "docx", "doc"}
_AUDIO_EXTS = {"mp3", "wav", "m4a", "aac", "flac", "ogg", "opus", "aiff", "aif", "wma"}
_VIDEO_EXTS = {"mp4", "mov", "mkv", "avi", "webm", "m4v", "wmv", "flv"}
# Audio targets we can produce (mirrors the audio section below).
_AUDIO_TARGETS = {"mp3", "m4a", "wav", "aac", "wave", "pcm", "mpeg3"}

# Map of friendly target -> (Pillow format, default extension)
_PIL_FORMATS = {
    "png": ("PNG", "png"),
    "jpg": ("JPEG", "jpg"),
    "jpeg": ("JPEG", "jpg"),
    "webp": ("WEBP", "webp"),
    "gif": ("GIF", "gif"),
    "bmp": ("BMP", "bmp"),
    "tif": ("TIFF", "tif"),
    "tiff": ("TIFF", "tif"),
}


def _ext(path: str) -> str:
    return os.path.splitext(path)[1].lower().lstrip(".")


def _tmp_path(suffix: str) -> str:
    """Allocate (and immediately close) a unique output path under WORK."""
    WORK.mkdir(exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="ymir_convert_", suffix=suffix, dir=str(WORK))
    os.close(fd)
    return path


def norm_target(target) -> str:
    return (target or "").strip().lower().lstrip(".") if isinstance(target, str) else ""


def norm_ops(ops) -> list[str]:
    if not ops:
        return []
    if isinstance(ops, str):
        ops = [ops]
    return [str(o).strip().lower() for o in ops]


def kind_of(path: str) -> str:
    """Classify a source path as 'audio', 'image', 'document', or 'unknown'."""
    e = _ext(path)
    if e in _AUDIO_EXTS or e in _VIDEO_EXTS:
        return "audio"
    if e in _IMAGE_EXTS:
        return "image"
    if e in _DOC_EXTS:
        return "document"
    return "unknown"


def ext_of(path: str) -> str:
    return _ext(path)


def _find_soffice() -> str | None:
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    bundled = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    if os.path.exists(bundled):
        return bundled
    return None


# ---------------------------------------------------------------------------
# Lazy imports (heavy deps live in the venv)
# ---------------------------------------------------------------------------

def _import_fitz():
    import fitz  # PyMuPDF

    return fitz


def _register_heif() -> bool:
    """Register pillow_heif so Pillow can open HEIC/HEIF. Returns success."""
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Document conversions
# ---------------------------------------------------------------------------

def convert_document(src: str, target: str, ops=None) -> str:
    """Convert/operate on a document (PDF or Word). Returns an output path."""
    target = norm_target(target)
    ops = norm_ops(ops)
    if not os.path.exists(src):
        raise ValueError(f"Source file not found: {src}")

    src_ext = _ext(src)

    if src_ext == "pdf":
        if "merge" in ops:
            raise ValueError(
                "Merge needs multiple PDFs; call merge_pdfs([...]) directly."
            )
        if "split" in ops:
            return split_pdf(src)
        if "compress" in ops or (target in ("pdf", "") and ops):
            return compress_pdf(src)

        if target == "docx":
            return pdf_to_docx(src)
        if target in _PIL_FORMATS:
            return pdf_to_images(src, target)
        if target == "pdf":
            return compress_pdf(src)
        raise ValueError(
            f"Don't know how to convert a PDF to '{target}'. "
            "Try: png, jpg, webp, docx, or compress/split."
        )

    if src_ext in ("docx", "doc"):
        if target == "pdf":
            return docx_to_pdf(src)
        raise ValueError(
            f"Word files can currently only be converted to PDF (got '{target}')."
        )

    raise ValueError(f"Unsupported document type: .{src_ext}")


def pdf_to_images(src: str, target: str = "png", dpi: int = 150) -> str:
    """Render every page of a PDF to images. Single page -> the image path;
    multiple pages -> a .zip of page_001.png, page_002.png, ..."""
    fitz = _import_fitz()
    pil_fmt, out_ext = _PIL_FORMATS.get(target, ("PNG", "png"))

    doc = fitz.open(src)
    try:
        if doc.page_count == 0:
            raise ValueError("PDF has no pages to render.")
        zoom = dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)

        page_paths: list[str] = []
        for i in range(doc.page_count):
            page = doc.load_page(i)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            page_img = _tmp_path(f"_p{i + 1:03d}.{out_ext}")
            if pil_fmt == "PNG":
                pix.save(page_img)
            else:
                from PIL import Image

                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                save_kwargs = {}
                if pil_fmt == "JPEG":
                    save_kwargs = {"quality": 90}
                img.save(page_img, pil_fmt, **save_kwargs)
            page_paths.append(page_img)
    finally:
        doc.close()

    if len(page_paths) == 1:
        return page_paths[0]
    return _zip_files(page_paths, base="pdf_pages", arc_ext=out_ext)


def pdf_to_docx(src: str) -> str:
    """Convert a PDF to Word (.docx) using pdf2docx."""
    from pdf2docx import Converter

    out = _tmp_path(".docx")
    cv = Converter(src)
    try:
        cv.convert(out)  # all pages
    finally:
        cv.close()
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("PDF -> DOCX produced an empty file.")
    return out


def compress_pdf(src: str) -> str:
    """Best-effort PDF compression via PyMuPDF re-save with deflate + garbage
    collection. We never enlarge: if the re-save is bigger, keep the original."""
    fitz = _import_fitz()
    out = _tmp_path(".pdf")
    doc = fitz.open(src)
    try:
        doc.save(
            out,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            clean=True,
        )
    finally:
        doc.close()

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("PDF compression produced an empty file.")
    if os.path.getsize(out) >= os.path.getsize(src):
        shutil.copyfile(src, out)
    return out


def split_pdf(src: str) -> str:
    """Split a PDF into one PDF per page; returns a .zip of the parts."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(src)
    n = len(reader.pages)
    if n == 0:
        raise ValueError("PDF has no pages to split.")
    if n == 1:
        out = _tmp_path(".pdf")
        shutil.copyfile(src, out)
        return out

    part_paths: list[str] = []
    for i in range(n):
        writer = PdfWriter()
        writer.add_page(reader.pages[i])
        part = _tmp_path(f"_page_{i + 1:03d}.pdf")
        with open(part, "wb") as fh:
            writer.write(fh)
        part_paths.append(part)
    return _zip_files(part_paths, base="pdf_split", arc_ext="pdf")


def merge_pdfs(srcs: list[str]) -> str:
    """Merge multiple PDFs (in order) into a single PDF."""
    from pypdf import PdfWriter

    srcs = [s for s in (srcs or []) if s]
    if len(srcs) < 2:
        raise ValueError("Merge needs at least two PDF files.")
    writer = PdfWriter()
    try:
        for s in srcs:
            if _ext(s) != "pdf":
                raise ValueError(f"Merge only accepts PDFs; got: {s}")
            writer.append(s)
        out = _tmp_path(".pdf")
        with open(out, "wb") as fh:
            writer.write(fh)
    finally:
        writer.close()
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("PDF merge produced an empty file.")
    return out


def docx_to_pdf(src: str) -> str:
    """Convert Word -> PDF via LibreOffice headless if available, else raise a
    friendly, actionable error (never crash on a missing optional tool)."""
    soffice = _find_soffice()
    if not soffice:
        raise ValueError(
            "Word -> PDF needs LibreOffice, which isn't installed. "
            "Install it with: brew install --cask libreoffice"
        )
    WORK.mkdir(exist_ok=True)
    outdir = tempfile.mkdtemp(prefix="ymir_docx2pdf_", dir=str(WORK))
    try:
        proc = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", outdir, src],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except Exception as e:  # pragma: no cover - defensive
        raise ValueError(f"LibreOffice failed to run: {e}")
    base = os.path.splitext(os.path.basename(src))[0]
    produced = os.path.join(outdir, base + ".pdf")
    if not os.path.exists(produced):
        raise ValueError(
            "LibreOffice ran but produced no PDF.\n"
            f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
        )
    out = _tmp_path(".pdf")
    shutil.move(produced, out)
    return out


# ---------------------------------------------------------------------------
# Image conversions
# ---------------------------------------------------------------------------

def convert_image(src: str, target: str, ops=None) -> str:
    """Convert/operate on an image (format convert / -> PDF / compress / resize)."""
    target = norm_target(target)
    ops = norm_ops(ops)
    if not os.path.exists(src):
        raise ValueError(f"Source file not found: {src}")

    from PIL import Image

    src_ext = _ext(src)
    if src_ext in ("heic", "heif"):
        _register_heif()

    if target == "pdf":
        return images_to_pdf([src])

    if target and target not in _PIL_FORMATS:
        raise ValueError(
            f"Unknown image target '{target}'. "
            "Try: png, jpg, webp, gif, bmp, tiff, or pdf."
        )

    pil_fmt, out_ext = _PIL_FORMATS.get(target or src_ext, ("PNG", "png"))

    try:
        img = Image.open(src)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Could not open image '{src}': {e}")

    with img:
        for op in ops:
            if op.startswith("resize:") or op.startswith("resize="):
                img = _apply_resize(img, op.split(":", 1)[-1].split("=", 1)[-1])

        save_kwargs: dict = {}
        compress = "compress" in ops

        if pil_fmt in ("JPEG", "BMP") and img.mode in ("RGBA", "LA", "P"):
            img = _flatten_alpha(img)
        elif pil_fmt == "WEBP" and img.mode == "P":
            img = img.convert("RGBA")

        if pil_fmt == "JPEG":
            save_kwargs["quality"] = 60 if compress else 90
            save_kwargs["optimize"] = True
        elif pil_fmt == "WEBP":
            save_kwargs["quality"] = 60 if compress else 90
            save_kwargs["method"] = 6
        elif pil_fmt == "PNG":
            save_kwargs["optimize"] = True
            if compress:
                save_kwargs["compress_level"] = 9

        out = _tmp_path(f".{out_ext}")
        img.save(out, pil_fmt, **save_kwargs)

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("Image conversion produced an empty file.")
    return out


def images_to_pdf(srcs: list[str]) -> str:
    """Combine one or more images into a single PDF (one image per page)."""
    from PIL import Image

    srcs = [s for s in (srcs or []) if s]
    if not srcs:
        raise ValueError("No images supplied for images -> PDF.")

    if any(_ext(s) in ("heic", "heif") for s in srcs):
        _register_heif()

    pages = []
    try:
        for s in srcs:
            im = Image.open(s)
            if im.mode in ("RGBA", "LA", "P"):
                im = _flatten_alpha(im)
            elif im.mode != "RGB":
                im = im.convert("RGB")
            pages.append(im)
        out = _tmp_path(".pdf")
        first, rest = pages[0], pages[1:]
        first.save(out, "PDF", save_all=True, append_images=rest)
    finally:
        for p in pages:
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("images -> PDF produced an empty file.")
    return out


def _flatten_alpha(img):
    """Composite an alpha image onto white and return an RGB image."""
    from PIL import Image

    img = img.convert("RGBA")
    bg = Image.new("RGB", img.size, (255, 255, 255))
    bg.paste(img, mask=img.split()[-1])
    return bg


def _apply_resize(img, spec: str):
    """Resize per spec: 'WxH', 'W', or 'NN%'. Preserves aspect when only one dim."""
    spec = spec.strip().lower()
    w0, h0 = img.size
    if spec.endswith("%"):
        try:
            pct = float(spec[:-1]) / 100.0
        except ValueError:
            return img
        return img.resize((max(1, int(w0 * pct)), max(1, int(h0 * pct))))
    if "x" in spec:
        a, b = spec.split("x", 1)
        try:
            w = int(a) if a else None
            h = int(b) if b else None
        except ValueError:
            return img
        if w and h:
            return img.resize((w, h))
        if w and not h:
            return img.resize((w, max(1, int(h0 * w / w0))))
        if h and not w:
            return img.resize((max(1, int(w0 * h / h0)), h))
        return img
    try:
        w = int(spec)
        return img.resize((w, max(1, int(h0 * w / w0))))
    except ValueError:
        return img


# ---------------------------------------------------------------------------
# Audio conversion (ffmpeg)
# ---------------------------------------------------------------------------

# Targets we know how to produce, mapped to ffmpeg output args. -vn drops any
# video stream (handles video inputs like .mp4 / .mov).
_FF_TARGETS: dict[str, list[str]] = {
    # MP3: LAME VBR ~190 kbps (-q:a 2) — high quality, reasonable size.
    "mp3": ["-vn", "-c:a", "libmp3lame", "-q:a", "2"],
    # M4A: AAC at 192 kbps in an MP4/M4A container.
    "m4a": ["-vn", "-c:a", "aac", "-b:a", "192k"],
    # WAV: 16-bit signed little-endian PCM.
    "wav": ["-vn", "-c:a", "pcm_s16le"],
}

_FF_ALIASES: dict[str, str] = {
    "mpeg3": "mp3",
    "mp3a": "mp3",
    "aac": "m4a",
    "mp4a": "m4a",
    "wave": "wav",
    "pcm": "wav",
}

SUPPORTED_AUDIO_TARGETS = tuple(_FF_TARGETS.keys())

# Extra dirs so Homebrew ffmpeg resolves even under launchd's slim PATH.
_EXTRA_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    os.path.expanduser("~/.local/bin"),
)


def _augmented_path() -> str:
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep)
    for extra in _EXTRA_PATH_DIRS:
        if extra not in parts:
            parts.insert(0, extra)
    return os.pathsep.join(parts)


def _ffmpeg_bin() -> str:
    path = shutil.which("ffmpeg", path=_augmented_path())
    if not path:
        raise RuntimeError(
            "ffmpeg is not installed or not on PATH; cannot convert audio. "
            "Install it with 'brew install ffmpeg'."
        )
    return path


def _normalize_audio_target(target: str | None) -> str:
    """Resolve a (possibly messy) target string to a supported key (mp3 default)."""
    if not target:
        return "mp3"
    t = target.strip().lower().lstrip(".")
    t = _FF_ALIASES.get(t, t)
    if t not in _FF_TARGETS:
        raise ValueError(
            f"Unsupported audio target {target!r}. "
            f"Supported targets: {', '.join(SUPPORTED_AUDIO_TARGETS)}."
        )
    return t


def _coerce_bitrate(bitrate: str | None) -> str | None:
    """Normalize a bitrate like '320', '320k', '320kbps' to ffmpeg's '320k'."""
    if not bitrate:
        return None
    b = str(bitrate).strip().lower()
    m = re.search(r"(\d{2,4})", b)
    if not m:
        return None
    return m.group(1) + "k"


def convert_audio(
    src: str,
    target: str,
    ops: list[str] | None = None,
    bitrate: str | None = None,
) -> str:
    """Convert an audio/video file at ``src`` to ``target`` using ffmpeg.

    bitrate (e.g. "192k", "320") selects a CBR encode for mp3/m4a; ignored for
    lossless WAV. None keeps each codec's built-in high-quality default.
    Returns the output path; raises on failure.
    """
    if not src:
        raise ValueError("convert_audio requires a source file path.")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"Input file does not exist: {src}")

    _ = ops  # reserved for future audio ops (e.g. trim/normalize)

    fmt = _normalize_audio_target(target)
    args = _FF_TARGETS[fmt]

    rate = _coerce_bitrate(bitrate)
    if rate and fmt == "mp3":
        args = ["-vn", "-c:a", "libmp3lame", "-b:a", rate]
    elif rate and fmt == "m4a":
        args = ["-vn", "-c:a", "aac", "-b:a", rate]

    ffmpeg = _ffmpeg_bin()

    base = os.path.splitext(os.path.basename(src))[0] or "audio"
    WORK.mkdir(exist_ok=True)
    out_dir = tempfile.mkdtemp(prefix="ymir_audio_", dir=str(WORK))
    out_path = os.path.join(out_dir, f"{base}.{fmt}")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", src,
        *args,
        out_path,
    ]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=540,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"ffmpeg failed to convert {os.path.basename(src)} to {fmt}: "
            f"{err or 'unknown error'}"
        )

    if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(
            f"Conversion to {fmt} produced no output for "
            f"{os.path.basename(src)}."
        )

    return out_path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _zip_files(paths: list[str], base: str, arc_ext: str) -> str:
    """Zip the given files into a single archive; clean up the originals."""
    import zipfile

    out = _tmp_path(".zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, p in enumerate(paths, start=1):
            arcname = f"{base}_{i:03d}.{arc_ext}"
            zf.write(p, arcname)
    for p in paths:
        try:
            os.remove(p)
        except Exception:  # noqa: BLE001
            pass
    return out


# ---------------------------------------------------------------------------
# Top-level convert entry point used by the plugin
# ---------------------------------------------------------------------------

def convert_path(src: str, target: str, ops=None, bitrate=None) -> str:
    """Dispatch a single file to the audio, document, or image pipeline.

    Routing rule (target wins over source kind for audio extraction so a
    video like clip.mov -> mp3 lands in the audio pipeline):
      - target in {mp3,m4a,wav,...} OR source is audio/video  -> convert_audio
      - source is a document (pdf/docx/doc)                   -> convert_document
      - source is an image                                    -> convert_image
    """
    tnorm = norm_target(target)
    k = kind_of(src)

    if tnorm in _AUDIO_TARGETS or k == "audio":
        # If a non-audio target was requested for an audio/video source we
        # can't honor (e.g. video -> jpg), default to mp3 rather than crash.
        audio_target = tnorm if tnorm in _AUDIO_TARGETS else "mp3"
        return convert_audio(src, audio_target, ops, bitrate=bitrate)

    if k == "document":
        return convert_document(src, target, ops)
    if k == "image":
        return convert_image(src, target, ops)
    raise ValueError(
        f"I can't convert '{os.path.basename(src)}' — unsupported file type."
    )
