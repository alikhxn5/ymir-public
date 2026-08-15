"""litreview — summarize an attached research-paper PDF, grow the RQ mapping.

Intent "litreview". Flow:
  1. Take the first PDF attachment (params may carry a "path"; fall back to
     msg.attachments).
  2. Extract text with PyMuPDF (fitz) — blocking, so it runs via
     ctx.tasks.run_sync.
  3. Summarize with the reasoning model through ctx.brain (strict-JSON
     schema: title/authors/rqs/methods/datasets/findings/summary).
  4. Append one row to the RQ-mapping spreadsheet: openpyxl .xlsx when
     available, stdlib CSV fallback. Default location is data/rq_mapping.xlsx
     (csv sibling); overridable via config extras:
       "litreview": {"rq_mapping_path": "/abs/path/to/rq_mapping.xlsx"}
  5. Reply with a concise summary for iMessage.
"""

from __future__ import annotations

import csv
import json
import os
import re
from datetime import datetime
from pathlib import Path

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("litreview")

# Cap text sent to the model so a huge PDF can't blow the context / cost.
MAX_CHARS = 40_000

COLUMNS = [
    "Title",
    "Authors",
    "Research Questions",
    "Methods",
    "Datasets",
    "Key Findings",
    "Summary",
    "AddedAt",
]

_SUMMARIZE_SYSTEM = """You are a research assistant. Read the academic paper text
and return a STRICT JSON object (no prose, no code fences) with these keys:
{
  "title": str,
  "authors": [str],
  "rqs": [str],          // the paper's research questions
  "methods": str,
  "datasets": str,
  "findings": str,
  "summary": str         // a concise 3-5 sentence summary
}
If a field is unknown, use an empty string or empty list. Do not invent citations."""


# --------------------------------------------------------------------------- #
# helpers (ported from jarvis.rqmapping / jarvis.brain — no jarvis imports)
# --------------------------------------------------------------------------- #

def _extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model response. Tolerates code
    fences and surrounding prose."""
    if not text:
        raise ValueError("empty response")
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("no JSON object found")
        candidate = text[start : end + 1]
    return json.loads(candidate)


def _join(value) -> str:
    """Flatten list/None values into a single human-readable cell string."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v).strip() for v in value if str(v).strip())
    return str(value)


def _row_from_summary(summary: dict, added_at: str = "") -> list[str]:
    return [
        _join(summary.get("title", "")),
        _join(summary.get("authors", "")),
        _join(summary.get("rqs", "")),
        _join(summary.get("methods", "")),
        _join(summary.get("datasets", "")),
        _join(summary.get("findings", "")),
        _join(summary.get("summary", "")),
        added_at or "",
    ]


def _paths(extras: dict) -> tuple[Path | None, Path]:
    """(xlsx_path | None, csv_path) — honoring extras litreview.rq_mapping_path.

    An explicit non-.xlsx override means "write CSV here" (xlsx skipped);
    a .xlsx override keeps the CSV fallback as a sibling file.
    """
    override = str((extras.get("litreview") or {}).get("rq_mapping_path") or "").strip()
    if override:
        p = Path(override).expanduser()
        if p.suffix.lower() == ".xlsx":
            return p, p.with_suffix(".csv")
        return None, p
    return DATA / "rq_mapping.xlsx", DATA / "rq_mapping.csv"


def _append_csv(csv_path: Path, row: list[str]) -> str:
    exists = csv_path.exists() and csv_path.stat().st_size > 0
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not exists:
            writer.writerow(COLUMNS)
        writer.writerow(row)
    return str(csv_path)


def _append_xlsx(xlsx_path: Path, row: list[str]) -> str:
    import openpyxl  # type: ignore

    if xlsx_path.exists():
        wb = openpyxl.load_workbook(xlsx_path)
        ws = wb.active
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "RQ Mapping"
        ws.append(COLUMNS)
    ws.append(row)
    wb.save(xlsx_path)
    return str(xlsx_path)


def append_row(summary: dict, extras: dict, added_at: str = "") -> str:
    """Append one paper's summary as a row to the RQ-mapping spreadsheet.

    Prefers openpyxl (.xlsx); falls back to stdlib CSV. Returns the path
    written. Blocking — call via ctx.tasks.run_sync.
    """
    xlsx_path, csv_path = _paths(extras)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    row = _row_from_summary(summary, added_at)
    if xlsx_path is None:  # explicit CSV override
        return _append_csv(csv_path, row)
    try:
        import openpyxl  # type: ignore  # noqa: F401
    except Exception:
        return _append_csv(csv_path, row)
    try:
        return _append_xlsx(xlsx_path, row)
    except Exception:
        # If the xlsx write fails for any reason, never lose the data.
        return _append_csv(csv_path, row)


def _extract_text(path: str) -> str:
    """Pull text from a PDF with PyMuPDF. Blocking — run via run_sync."""
    try:
        import fitz  # PyMuPDF
    except Exception:
        return ""
    chunks: list[str] = []
    try:
        doc = fitz.open(path)
        try:
            for page in doc:
                chunks.append(page.get_text())
                if sum(len(c) for c in chunks) >= MAX_CHARS:
                    break
        finally:
            doc.close()
    except Exception:
        return ""
    return "".join(chunks)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class LitReviewPlugin(Plugin):
    name = "litreview"
    intents = ("litreview",)
    description = (
        "Summarize an attached research-paper PDF (title/RQs/methods/findings)"
        " and append it to the RQ-mapping spreadsheet."
    )
    timeout = 300.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        path = str((params or {}).get("path") or "").strip()
        if not path and msg.attachments:
            path = msg.attachments[0]
        if not path:
            return Reply(
                text="Send me a PDF of the paper and I'll summarize it "
                     "and add it to your RQ mapping."
            )
        if not os.path.exists(path):
            return Reply(text=f"I couldn't find that file: {path}")
        if not path.lower().endswith(".pdf"):
            return Reply(
                text="That doesn't look like a PDF. Send me the paper as "
                     "a .pdf and I'll review it."
            )

        text = await ctx.tasks.run_sync(_extract_text, path)
        if not text or not text.strip():
            return Reply(
                text="I couldn't read any text from that PDF (it may be "
                     "scanned images). Try a text-based PDF."
            )

        summary = await self._summarize(ctx, text[:MAX_CHARS])

        # Persist to the RQ-mapping spreadsheet; never crash the reply if
        # the write fails.
        added_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            wrote = await ctx.tasks.run_sync(append_row, summary, ctx.extras, added_at)
            _log.info("rq mapping updated %s", log.kv(path=wrote))
        except Exception:
            _log.exception("rq mapping write failed")

        reply_text = self._format_reply(summary)

        # Auto-file the summary into iCloud Research/ (best-effort; never fatal).
        try:
            from .. import icloudfiler
            if icloudfiler.enabled(ctx.extras):
                title = (summary.get("title") or "").strip() or "paper"
                await ctx.tasks.run_sync(
                    icloudfiler.file_research, reply_text, title
                )
        except Exception as e:  # noqa: BLE001 — iCloud must never sink the reply
            _log.warning("icloud file_research failed: %s", e)

        return Reply(text=reply_text)

    # ----------------------------------------------------------------- #

    @staticmethod
    async def _summarize(ctx: Context, text: str) -> dict:
        """Summarize one paper into the stable research JSON shape."""
        empty = {
            "title": "", "authors": [], "rqs": [], "methods": "",
            "datasets": "", "findings": "", "summary": "",
        }
        try:
            if getattr(ctx.brain, "cc", False):
                out = await ctx.brain.agent(
                    f"Paper text:\n\n{text}",
                    system=_SUMMARIZE_SYSTEM,
                    tools=[],
                    owner_facts=False,
                )
            else:
                data = await ctx.brain._call(
                    ctx.brain.cfg.models.reasoning,
                    [{"role": "user", "content": f"Paper text:\n\n{text}"}],
                    system=_SUMMARIZE_SYSTEM,
                    max_tokens=4096,
                )
                out = ctx.brain._text(data)
            parsed = _extract_json(out)
        except Exception as e:  # noqa: BLE001 — surface, don't crash
            empty["summary"] = f"(could not summarize: {e})"
            return empty
        return {
            "title": parsed.get("title", "") or "",
            "authors": parsed.get("authors", []) or [],
            "rqs": parsed.get("rqs", []) or [],
            "methods": parsed.get("methods", "") or "",
            "datasets": parsed.get("datasets", "") or "",
            "findings": parsed.get("findings", "") or "",
            "summary": parsed.get("summary", "") or "",
        }

    @staticmethod
    def _format_reply(summary: dict) -> str:
        title = (summary.get("title") or "").strip() or "Untitled paper"
        authors = summary.get("authors") or []
        if isinstance(authors, (list, tuple)):
            authors_str = ", ".join(str(a).strip() for a in authors if str(a).strip())
        else:
            authors_str = str(authors).strip()

        lines: list[str] = [title]
        if authors_str:
            lines.append(authors_str)

        brief = (summary.get("summary") or "").strip()
        if brief:
            lines.append("")
            lines.append(brief)

        rqs = summary.get("rqs") or []
        if rqs:
            lines.append("")
            lines.append("Research questions:")
            for rq in rqs:
                rq = str(rq).strip()
                if rq:
                    lines.append(f"- {rq}")

        def _section(label: str, key: str) -> None:
            val = summary.get(key) or ""
            if isinstance(val, (list, tuple)):
                val = "; ".join(str(v).strip() for v in val if str(v).strip())
            val = str(val).strip()
            if val:
                lines.append("")
                lines.append(f"{label}: {val}")

        _section("Methods", "methods")
        _section("Datasets", "datasets")
        _section("Key findings", "findings")

        lines.append("")
        lines.append("(Added to your RQ mapping.)")
        return "\n".join(lines)
