"""dealerdata — read a used-car dealer's Excel workbook without knowing its shape.

WHY THIS IS A MODULE AND NOT A FEW LINES IN THE PLUGIN
------------------------------------------------------
The workbook belongs to a family business, not to this program. Nobody is
going to restructure it to suit a parser, and the next version of it will have
a column somebody added by hand on a Tuesday. So the loader INFERS structure
instead of asserting it:

  * the header row is FOUND (scored over the first `HEADER_SCAN_ROWS` rows),
    because real sheets start with a title, a logo row and a blank line;
  * columns are matched by FUZZY NAME against a table of the spellings dealers
    actually use ("Stk #", "Milage", "Date In", "Sold For"), longest alias
    first, then by difflib for typos;
  * every value is coerced defensively: "$12,500.00", "(1,200)", "45,120 mi",
    "3/5/26", a real datetime, an Excel date serial, "" and "n/a" all land in
    the same shape;
  * merged cells are filled from their top-left value, blank rows are skipped,
    and a `TOTAL` row at the bottom is recognised and left out of the numbers
    rather than counted as a car with no VIN;
  * columns it cannot place are REPORTED by name, never silently dropped, and
    their values ride along on each row so nothing the owner typed is lost.

NOTHING HERE RAISES INTO A CALLER. A malformed sheet produces an `Inventory`
with zero vehicles and a `ParseReport` that says what went wrong; that is the
difference between "the spreadsheet is odd this week" and "the assistant is
down". The one thing this module will not do is guess: a metric whose column
is missing is refused by name (see `ParseReport.missing`), never estimated.

CACHE
-----
Parsing is the expensive part and the workbook changes a few times a day, so
the parsed result is cached in DATA/ keyed on (path, sheet, mtime_ns, size)
and written with the house temp+replace pattern. Touch the workbook and the
next read reparses; nothing else invalidates, and a corrupt cache file is
simply ignored.

Stdlib + openpyxl. No network, no brain calls, no subprocess.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import log
from .config import DATA
from .util import write_json_atomic

_log = log.get("dealerdata")

try:  # openpyxl is a hard requirement of the feature, not of the daemon.
    import openpyxl  # type: ignore
except Exception:  # noqa: BLE001 — a missing reader is a report, not a crash
    openpyxl = None  # type: ignore

#: Where the parsed workbook is cached. Module-level so tests redirect it.
#:
#: One level DOWN from the DATA root on purpose. `icloud_sync` sweeps
#: `data/*.json` into Apple's cloud with a non-recursive glob, and this file is
#: the family's whole inventory with costs and margins in it. It is also pure
#: derived state — delete it and the next question reparses in under a second —
#: so there is nothing here worth backing up and a real reason not to.
CACHE_PATH = DATA / "dealership" / "cache.json"
#: Bumped when the parsed shape changes, so an old cache is ignored, not read.
CACHE_VERSION = 1

#: Ceilings. A dealer sheet is hundreds of rows; these exist so a pathological
#: file (or a phantom `max_row` of 1,048,576) cannot pin a worker thread.
MAX_BYTES = 64 * 1024 * 1024
MAX_ROWS = 20000
MAX_COLS = 120
#: Consecutive empty rows that end the scan — past this we are in the tail.
BLANK_RUN_STOP = 250
#: How far down we look for a header row.
HEADER_SCAN_ROWS = 30
#: Distinct fields a row must map before it is believed to be the header.
HEADER_MIN_FIELDS = 3
HEADER_WEAK_FIELDS = 2
#: difflib ratio at which a header is treated as a misspelling of an alias.
FUZZY_RATIO = 0.86

# --------------------------------------------------------------------------- #
# the vocabulary of a dealer spreadsheet
# --------------------------------------------------------------------------- #

#: Canonical fields, in the order a human would read them.
FIELDS = ("stock", "vin", "year", "make", "model", "mileage", "cost", "price",
          "acquired", "sold", "sale_price", "status")

FIELD_LABELS = {
    "stock": "stock number",
    "vin": "VIN",
    "year": "year",
    "make": "make",
    "model": "model",
    "mileage": "mileage",
    "cost": "cost",
    "price": "asking price",
    "acquired": "date acquired",
    "sold": "date sold",
    "sale_price": "sale price",
    "status": "status",
}

#: Header spellings, already normalized (lowercase, punctuation stripped).
#: Every alias belongs to exactly ONE field — `tests/test_dealership.py` pins
#: that, because an alias in two fields makes the mapping order-dependent.
ALIASES: dict[str, tuple[str, ...]] = {
    "stock": ("stock", "stock no", "stock number", "stk", "stk no",
              "stocknum", "unit", "unit no", "unit number", "inventory no",
              "inv no", "lot no", "lot number", "car no", "vehicle no"),
    "vin": ("vin", "vin no", "vin number", "serial", "serial no",
            "serial number", "vehicle identification number", "vehicle id",
            "chassis", "chassis no"),
    "year": ("year", "yr", "model year"),
    "make": ("make", "manufacturer", "brand", "marque"),
    "model": ("model", "model name", "vehicle model", "series", "trim"),
    "mileage": ("mileage", "miles", "odometer", "odo", "odometer reading",
                "miles driven", "km", "kms", "kilometers", "kilometres"),
    "cost": ("cost", "purchase price", "purchase cost", "cost basis",
             "buy price", "bought for", "acquisition cost", "acquired for",
             "amount paid", "paid", "total cost", "wholesale",
             "wholesale cost", "our cost", "invoice cost", "book cost",
             "cost of vehicle", "vehicle cost"),
    "price": ("asking price", "asking", "ask", "list price", "listing price",
              "price", "retail", "retail price", "sticker", "sticker price",
              "advertised price", "msrp", "internet price"),
    "sale_price": ("sale price", "sold price", "sold for", "selling price",
                   "sales price", "final price", "final sale price",
                   "sold amount", "sale amount", "sold at", "deal price",
                   "gross sale", "out the door"),
    "acquired": ("date acquired", "acquired", "acquired date",
                 "purchase date", "date purchased", "date in", "in date",
                 "date bought", "bought date", "date received", "received",
                 "date stocked", "stocked", "stock date", "dt in"),
    "sold": ("date sold", "sold date", "sold", "date out", "out date",
             "sale date", "date of sale", "delivered", "delivery date",
             "closed date", "dt out"),
    "status": ("status", "stage", "disposition", "availability",
               "sold status", "current status", "inventory status"),
}

#: Ties in the longest-alias rule break in this order (specific before
#: general), so "sold price" is a sale price and "date sold" is a date.
_MATCH_ORDER = ("sale_price", "acquired", "sold", "cost", "price", "mileage",
                "stock", "vin", "year", "make", "model", "status")

#: Status text that means the car has left the lot.
SOLD_WORDS = frozenset({"sold", "delivered", "closed", "funded", "gone",
                        "retailed", "wholesaled", "invoiced"})
#: Status text that means it is still ours but not sellable today. Counted as
#: on-lot (it is still capital sitting on the ground) and named separately.
PENDING_WORDS = frozenset({"pending", "deposit", "hold", "holding", "transit",
                           "recon", "reconditioning", "shop", "service",
                           "detail", "prepping", "inspection"})
PENDING_PHRASES = ("sale pending", "on hold", "in transit", "in shop",
                   "not ready", "in recon")

#: A totals / subtotal / average row at the bottom of a real sheet.
_TOTALS_RE = re.compile(
    r"^\s*(grand\s+)?(total|totals|subtotal|sub total|sum|avg|average|averages"
    r"|ytd|mtd|count|summary)\b", re.I)

#: Text that means "no value here", whatever column it appears in. Deliberately
#: does NOT contain "pending": that is a real status, not an empty cell.
_NULLISH = frozenset({"", "-", "--", "---", "n/a", "na", "n a", "none", "null",
                      "tbd", "tba", "?", "unknown", "."})

#: Status vocabulary. Matched on WHOLE WORDS, never as substrings: "delivered"
#: contains "live" and "unsold" contains "sold", so substring matching reads a
#: sold car as available and an available one as sold. Phrases are matched as
#: phrases.
AVAILABLE_WORDS = frozenset({"available", "active", "live", "ready", "unsold",
                             "open", "instock", "unsold", "lot"})
AVAILABLE_PHRASES = ("in stock", "on lot", "on the lot", "for sale",
                     "in inventory", "not sold", "still here")

_MONEY_RE = re.compile(r"-?\d[\d,]*\.?\d*")
_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.I)

#: Date formats seen in the wild, tried in order. `%y` handles "3/5/26".
_DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y",
    "%d/%m/%Y", "%m.%d.%Y", "%m.%d.%y", "%b %d %Y", "%B %d %Y", "%d %b %Y",
    "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%Y%m%d",
)
#: Excel's day-zero on the 1900 system (its 1900 leap-year bug included).
_EXCEL_EPOCH = datetime(1899, 12, 30)
#: Serial numbers we accept as dates: roughly 1980-01-01 .. 2079-12-31.
_SERIAL_MIN, _SERIAL_MAX = 29000, 65800


# --------------------------------------------------------------------------- #
# value coercion — every one of these is total
# --------------------------------------------------------------------------- #


def _text(value: Any) -> str:
    """Any cell to trimmed text. Never raises."""
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _nullish(value: Any) -> bool:
    return _text(value).strip().lower() in _NULLISH


def normalize_header(value: Any) -> str:
    """Header text reduced to comparable tokens: "Stock #" -> "stock"."""
    raw = _text(value).lower()
    raw = re.sub(r"[^a-z0-9]+", " ", raw)
    return " ".join(raw.split())


def parse_money(value: Any) -> float | None:
    """A price/cost cell to a float. "$12,500.00", "(1,200)", "12k", 12500.0."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    raw = _text(value)
    if not raw or raw.lower() in _NULLISH:
        return None
    negative = raw.startswith("(") and raw.endswith(")")
    multiplier = 1000.0 if re.search(r"\d\s*k\b", raw, re.I) else 1.0
    hit = _MONEY_RE.search(raw.replace(" ", ""))
    if not hit:
        return None
    try:
        out = float(hit.group(0).replace(",", "")) * multiplier
    except ValueError:
        return None
    if negative or raw.lstrip().startswith("-"):
        out = -abs(out)
    return out


def parse_int(value: Any) -> int | None:
    """Mileage / year cells. Tolerates "45,120 mi" and "120k"."""
    out = parse_money(value)
    if out is None:
        return None
    try:
        return int(round(out))
    except (ValueError, OverflowError):
        return None


def parse_year(value: Any) -> int | None:
    """A model year, sanity-bounded so a stray price never becomes a year."""
    out = parse_int(value)
    if out is None:
        return None
    if 0 <= out <= 99:                       # "19" for 2019, "99" for 1999
        out += 2000 if out <= 40 else 1900
    return out if 1900 <= out <= date.today().year + 2 else None


def parse_date(value: Any) -> date | None:
    """A date cell, whatever the owner typed. Text, datetime or Excel serial."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        serial = float(value)
        if _SERIAL_MIN <= serial <= _SERIAL_MAX:
            try:
                return (_EXCEL_EPOCH + timedelta(days=serial)).date()
            except (OverflowError, ValueError):
                return None
        return None
    raw = _text(value)
    if not raw or raw.lower() in _NULLISH:
        return None
    raw = raw.split("T")[0].strip()
    raw = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?(\s*[AaPp][Mm])?$", "", raw).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    # A bare serial stored as text ("45231").
    if raw.isdigit() and _SERIAL_MIN <= int(raw) <= _SERIAL_MAX:
        try:
            return (_EXCEL_EPOCH + timedelta(days=int(raw))).date()
        except (OverflowError, ValueError):
            return None
    return None


def parse_status(value: Any) -> str:
    """Status text, lowercased and squeezed. "" when the cell says nothing."""
    raw = _text(value).lower()
    return "" if raw in _NULLISH else raw


# --------------------------------------------------------------------------- #
# the parsed shape
# --------------------------------------------------------------------------- #


@dataclass
class Vehicle:
    """One row of the sheet, in the shape the metrics need."""

    row: int = 0
    stock: str = ""
    vin: str = ""
    year: int | None = None
    make: str = ""
    model: str = ""
    mileage: int | None = None
    cost: float | None = None
    price: float | None = None
    acquired: date | None = None
    sold: date | None = None
    sale_price: float | None = None
    status: str = ""
    #: Columns the mapper could not place, kept verbatim: header -> text.
    extra: dict = field(default_factory=dict)

    # -- derived ----------------------------------------------------------- #

    @property
    def is_sold(self) -> bool:
        """Has this car left the lot?

        Status wins when it says something recognisable; otherwise a sale date
        or a sale price is the evidence. A sheet with none of the three has no
        way to say a car sold, and `ParseReport.missing` is what reports that.
        """
        st = self.status
        if st:
            words = set(re.findall(r"[a-z]+", st))
            if "not" in words and "sold" in words:
                return False
            if words & AVAILABLE_WORDS or any(p in st for p in AVAILABLE_PHRASES):
                return False
            if self.pending:
                return False
            if words & SOLD_WORDS:
                return True
        return self.sold is not None or self.sale_price is not None

    @property
    def pending(self) -> bool:
        st = self.status
        if not st:
            return False
        words = set(re.findall(r"[a-z]+", st))
        return bool(words & PENDING_WORDS) or any(p in st for p in PENDING_PHRASES)

    def days_on_lot(self, today: date | None = None) -> int | None:
        """Days between acquisition and sale (or today). The number a used-car
        dealer actually runs on: every day is floor-plan interest and
        depreciation. None when the sheet cannot say."""
        if self.acquired is None:
            return None
        end = self.sold or (today or date.today())
        try:
            return max(0, (end - self.acquired).days)
        except TypeError:
            return None

    @property
    def gross(self) -> float | None:
        """Sale price minus cost. None unless the sheet carries BOTH — a gross
        computed against an asking price is a wish, not a number."""
        if self.sale_price is None or self.cost is None:
            return None
        return self.sale_price - self.cost

    @property
    def spread(self) -> float | None:
        """Asking price minus cost, for a car still on the lot."""
        if self.price is None or self.cost is None:
            return None
        return self.price - self.cost

    def label(self) -> str:
        """"2019 Toyota Camry (#A1042)" — whatever parts exist."""
        parts = [str(self.year) if self.year else "", self.make, self.model]
        head = " ".join(p for p in parts if p).strip()
        if not head:
            head = self.stock or self.vin[-6:] or f"row {self.row}"
        elif self.stock:
            head += f" (#{self.stock})"
        return head

    # -- cache round-trip ---------------------------------------------------- #

    def to_json(self) -> dict:
        out = asdict(self)
        out["acquired"] = self.acquired.isoformat() if self.acquired else None
        out["sold"] = self.sold.isoformat() if self.sold else None
        return out

    @classmethod
    def from_json(cls, raw: dict) -> "Vehicle":
        data = {k: raw.get(k) for k in
                ("row", "stock", "vin", "year", "make", "model", "mileage",
                 "cost", "price", "sale_price", "status")}
        out = cls(
            row=int(data["row"] or 0),
            stock=str(data["stock"] or ""),
            vin=str(data["vin"] or ""),
            year=int(data["year"]) if data["year"] is not None else None,
            make=str(data["make"] or ""),
            model=str(data["model"] or ""),
            mileage=int(data["mileage"]) if data["mileage"] is not None else None,
            cost=float(data["cost"]) if data["cost"] is not None else None,
            price=float(data["price"]) if data["price"] is not None else None,
            acquired=parse_date(raw.get("acquired")),
            sold=parse_date(raw.get("sold")),
            sale_price=(float(data["sale_price"])
                        if data["sale_price"] is not None else None),
            status=str(data["status"] or ""),
        )
        extra = raw.get("extra")
        out.extra = {str(k): str(v) for k, v in extra.items()} \
            if isinstance(extra, dict) else {}
        return out


@dataclass
class ParseReport:
    """What the loader found, and what it could not place.

    This is half the feature. A dealer who is told "you have 41 cars" and a
    dealer who is told "you have 41 cars, I could not find a cost column, and
    there is a column called `Floor Plan` I did not understand" are in two
    different positions, and only the second one can trust the first number.
    """

    path: str = ""
    sheet: str = ""
    sheets: tuple[str, ...] = ()
    header_row: int = 0
    #: canonical field -> the header text it was read from
    mapped: dict = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    unmapped_columns: tuple[str, ...] = ()
    rows_scanned: int = 0
    rows_used: int = 0
    #: reason -> count ("blank", "totals", "empty-row", "note")
    skipped: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    error: str = ""
    parsed_at: float = 0.0
    source_mtime: float = 0.0
    cached: bool = False

    def has(self, *fields: str) -> bool:
        return all(f in self.mapped for f in fields)

    def missing_of(self, *fields: str) -> list[str]:
        return [f for f in fields if f not in self.mapped]

    def summary(self) -> str:
        """Plain text, for "what does the sheet look like"."""
        if self.error:
            return f"Could not read the workbook: {self.error}"
        lines = [f"Sheet: {self.sheet or '?'} "
                 f"(header on row {self.header_row}, "
                 f"{self.rows_used} vehicle rows)"]
        if self.mapped:
            lines.append("Columns I understood:")
            for f in FIELDS:
                if f in self.mapped:
                    lines.append(f"  {FIELD_LABELS[f]} <- \"{self.mapped[f]}\"")
        if self.missing:
            lines.append("Columns I could not find: "
                         + ", ".join(FIELD_LABELS.get(f, f) for f in self.missing))
        if self.unmapped_columns:
            lines.append("Columns I left alone: "
                         + ", ".join(f'"{c}"' for c in self.unmapped_columns))
        if self.skipped:
            lines.append("Rows skipped: " + ", ".join(
                f"{v} {k}" for k, v in sorted(self.skipped.items())))
        for w in self.warnings[:6]:
            lines.append(f"Note: {w}")
        return "\n".join(lines)

    def to_json(self) -> dict:
        out = asdict(self)
        out["sheets"] = list(self.sheets)
        out["missing"] = list(self.missing)
        out["unmapped_columns"] = list(self.unmapped_columns)
        out["warnings"] = list(self.warnings)
        return out

    @classmethod
    def from_json(cls, raw: dict) -> "ParseReport":
        def _tup(key):
            v = raw.get(key)
            return tuple(str(x) for x in v) if isinstance(v, list) else ()
        return cls(
            path=str(raw.get("path") or ""),
            sheet=str(raw.get("sheet") or ""),
            sheets=_tup("sheets"),
            header_row=int(raw.get("header_row") or 0),
            mapped={str(k): str(v) for k, v in (raw.get("mapped") or {}).items()}
            if isinstance(raw.get("mapped"), dict) else {},
            missing=_tup("missing"),
            unmapped_columns=_tup("unmapped_columns"),
            rows_scanned=int(raw.get("rows_scanned") or 0),
            rows_used=int(raw.get("rows_used") or 0),
            skipped={str(k): int(v) for k, v in (raw.get("skipped") or {}).items()}
            if isinstance(raw.get("skipped"), dict) else {},
            warnings=_tup("warnings"),
            error=str(raw.get("error") or ""),
            parsed_at=float(raw.get("parsed_at") or 0.0),
            source_mtime=float(raw.get("source_mtime") or 0.0),
            cached=True,
        )


@dataclass
class Inventory:
    """Everything the plugin is allowed to know: rows plus how they were read."""

    vehicles: list = field(default_factory=list)
    report: ParseReport = field(default_factory=ParseReport)

    def __bool__(self) -> bool:
        return bool(self.vehicles)

    def __len__(self) -> int:
        return len(self.vehicles)


# --------------------------------------------------------------------------- #
# column mapping
# --------------------------------------------------------------------------- #


def _alias_tokens() -> list[tuple[str, str, tuple[str, ...]]]:
    """(field, alias, alias tokens) for every alias, longest alias first."""
    out = []
    for fld, aliases in ALIASES.items():
        for alias in aliases:
            out.append((fld, alias, tuple(alias.split())))
    out.sort(key=lambda t: (-len(t[2]), -len(t[1])))
    return out


_ALIAS_TOKENS = _alias_tokens()
_ALIAS_EXACT: dict[str, str] = {a: f for f, a, _t in _ALIAS_TOKENS}
#: Flat list for `difflib.get_close_matches`, which short-circuits on length
#: and quick-ratio before it computes a real ratio. The naive loop was ~110
#: full SequenceMatcher runs per column per candidate header ROW, and the
#: header scan tries 30 rows.
_ALIAS_LIST: list[str] = list(_ALIAS_EXACT)


def _contains(tokens: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    """Is `needle` a contiguous run inside `tokens`?"""
    n = len(needle)
    if not n or n > len(tokens):
        return False
    return any(tokens[i:i + n] == needle for i in range(len(tokens) - n + 1))


def map_columns(headers: list[Any]) -> tuple[dict, dict, list[str], list[str]]:
    """Header cells -> (field->col index, field->header text, unmapped, warnings).

    Four passes, strongest evidence first, and a column is only ever claimed
    once:
      1. exact normalized alias ("date sold" -> sold);
      2. a MULTI-token alias sitting inside the header ("sold price (dms)" ->
         sale_price rather than sold or price, because the 2-token alias is
         the specific one — this is what makes the mapping order-independent);
      3. difflib over the whole header, for the owner's typos ("Milage" ->
         mileage, "Purchse Price" -> cost);
      4. a single-token alias inside the header ("asking price web" -> price).

    Pass 3 sits AHEAD of pass 4 on purpose: "Purchse Price" contains the word
    "price", so a single-token pass would file a misspelled COST column under
    asking price and then reject the real asking-price column as a duplicate.
    """
    mapping: dict[str, int] = {}
    names: dict[str, str] = {}
    unmapped: list[str] = []
    warnings: list[str] = []
    norms: dict[int, str] = {}
    raw: dict[int, str] = {}

    for idx, cell in enumerate(headers):
        text = _text(cell)
        norm = normalize_header(cell)
        if not norm:
            continue
        norms[idx] = norm
        raw[idx] = text

    handled: set[int] = set()

    def _claim(idx: int, fld: str) -> bool:
        handled.add(idx)
        if fld in mapping:
            if mapping[fld] != idx:
                warnings.append(
                    f'"{raw[idx]}" also looks like the {FIELD_LABELS[fld]} '
                    f'column; using "{names[fld]}" and leaving it alone')
                unmapped.append(raw[idx])
            return False
        mapping[fld] = idx
        names[fld] = raw[idx]
        return True

    def _best_contained(norm: str, min_tokens: int) -> str:
        """The most specific alias of at least `min_tokens` words inside the
        header, ties broken by `_MATCH_ORDER`."""
        tokens = tuple(norm.split())
        best_rank: tuple[int, int] | None = None
        best_field = ""
        for fld, _alias, atoks in _ALIAS_TOKENS:
            if len(atoks) < min_tokens or not _contains(tokens, atoks):
                continue
            rank = (len(atoks), -_MATCH_ORDER.index(fld))
            if best_rank is None or rank > best_rank:
                best_rank, best_field = rank, fld
        return best_field

    # pass 1 — exact
    for idx, norm in norms.items():
        fld = _ALIAS_EXACT.get(norm)
        if fld:
            _claim(idx, fld)

    # pass 2 — a multi-word alias inside the header
    for idx, norm in norms.items():
        if idx in handled:
            continue
        fld = _best_contained(norm, 2)
        if fld:
            _claim(idx, fld)

    # pass 3 — the whole header, misspelled
    for idx, norm in norms.items():
        if idx in handled or len(norm) < 3:
            continue
        close = difflib.get_close_matches(norm, _ALIAS_LIST, n=1,
                                          cutoff=FUZZY_RATIO)
        if close:
            fld = _ALIAS_EXACT[close[0]]
            if _claim(idx, fld):
                warnings.append(
                    f'read "{raw[idx]}" as the {FIELD_LABELS[fld]} column')

    # pass 4 — a single-word alias inside the header
    for idx, norm in norms.items():
        if idx in handled:
            continue
        fld = _best_contained(norm, 1)
        if fld:
            _claim(idx, fld)

    # whatever is left is the owner's own column: named, never silently dropped
    for idx in norms:
        if idx not in handled:
            unmapped.append(raw[idx])
    return mapping, names, unmapped, warnings


def find_header(grid: list[list[Any]]) -> tuple[int, dict, dict, list[str], list[str]]:
    """Locate the header row by scoring the first rows. Returns
    (row index 0-based, mapping, names, unmapped, warnings); index -1 when no
    row looks like a header at all."""
    best: tuple[int, int, tuple] | None = None
    limit = min(len(grid), HEADER_SCAN_ROWS)
    for i in range(limit):
        row = grid[i]
        if not any(_text(c) for c in row):
            continue
        mapping, names, unmapped, warnings = map_columns(row)
        score = len(mapping)
        if best is None or score > best[1]:
            best = (i, score, (mapping, names, unmapped, warnings))
    if best is None:
        return -1, {}, {}, [], []
    idx, score, payload = best
    if score < HEADER_WEAK_FIELDS:
        return -1, {}, {}, [], []
    mapping, names, unmapped, warnings = payload
    if score < HEADER_MIN_FIELDS:
        warnings = list(warnings) + [
            f"only {score} columns on row {idx + 1} were recognisable, so the"
            " header row is a guess"]
    return idx, mapping, names, unmapped, list(warnings)


# --------------------------------------------------------------------------- #
# reading the workbook
# --------------------------------------------------------------------------- #


def _fill_merged(ws, grid: list[list[Any]]) -> int:
    """Copy each merged range's top-left value across the range.

    openpyxl returns None for every cell of a merged range except its
    top-left, so a sheet where the owner merged "Toyota" down four rows would
    otherwise parse as one Toyota and three blanks."""
    filled = 0
    try:
        ranges = list(getattr(ws, "merged_cells", None).ranges)  # type: ignore
    except Exception:  # noqa: BLE001
        return 0
    for rng in ranges:
        try:
            r0, r1 = int(rng.min_row), int(rng.max_row)
            c0, c1 = int(rng.min_col), int(rng.max_col)
        except Exception:  # noqa: BLE001
            continue
        if (r1 - r0 + 1) * (c1 - c0 + 1) > 20000:
            continue
        if r0 - 1 >= len(grid) or c0 - 1 >= len(grid[r0 - 1]):
            continue
        value = grid[r0 - 1][c0 - 1]
        if value is None:
            continue
        for r in range(r0 - 1, min(r1, len(grid))):
            row = grid[r]
            for c in range(c0 - 1, min(c1, len(row))):
                if row[c] is None:
                    row[c] = value
                    filled += 1
    return filled


def read_grid(path: str | Path, sheet: str = "") -> tuple[str, list, tuple, list[str], str]:
    """Workbook -> (sheet name, grid of values, sheet names, warnings, error).

    Total: every failure comes back as the `error` string.
    """
    warnings: list[str] = []
    p = Path(os.path.expanduser(str(path or "")))
    if not str(p).strip():
        return "", [], (), warnings, "no workbook path is configured"
    if openpyxl is None:
        return "", [], (), warnings, "openpyxl is not installed"
    try:
        st = p.stat()
    except OSError as e:
        return "", [], (), warnings, f"{p} cannot be opened ({e.__class__.__name__})"
    if st.st_size > MAX_BYTES:
        return "", [], (), warnings, f"{p.name} is too large to parse safely"
    wb = None
    try:
        wb = openpyxl.load_workbook(
            str(p), data_only=True, read_only=False, keep_links=False)
    except Exception as e:  # noqa: BLE001 — corrupt/locked/not-a-workbook
        return "", [], (), warnings, f"{p.name} is not a readable workbook ({e.__class__.__name__})"
    try:
        names = tuple(str(n) for n in wb.sheetnames)
        chosen = None
        if sheet:
            for ws in wb.worksheets:
                if str(ws.title).strip().lower() == str(sheet).strip().lower():
                    chosen = ws
                    break
            if chosen is None:
                warnings.append(
                    f'sheet "{sheet}" is not in this workbook; read'
                    f' "{wb.worksheets[0].title}" instead' if wb.worksheets
                    else f'sheet "{sheet}" is not in this workbook')
        if chosen is None:
            # The first sheet whose top rows contain a recognisable header,
            # else the active one. A dealer workbook usually has "Inventory"
            # first and "Sheet3" full of nothing.
            for ws in wb.worksheets:
                probe = _grid_of(ws, rows=HEADER_SCAN_ROWS)
                if find_header(probe)[0] >= 0:
                    chosen = ws
                    break
            if chosen is None:
                chosen = wb.active if wb.active is not None else (
                    wb.worksheets[0] if wb.worksheets else None)
        if chosen is None:
            return "", [], names, warnings, "the workbook has no sheets"
        grid = _grid_of(chosen)
        merged = _fill_merged(chosen, grid)
        if merged:
            warnings.append(f"filled {merged} merged cells from their top-left value")
        return str(chosen.title), grid, names, warnings, ""
    except Exception as e:  # noqa: BLE001
        return "", [], (), warnings, f"the workbook could not be read ({e.__class__.__name__})"
    finally:
        try:
            if wb is not None:
                wb.close()
        except Exception:  # noqa: BLE001
            pass


def _grid_of(ws, rows: int = MAX_ROWS) -> list[list[Any]]:
    """Sheet -> list of row lists, bounded and stopping past a long blank run."""
    out: list[list[Any]] = []
    blanks = 0
    try:
        for row in ws.iter_rows(min_row=1, max_row=min(int(ws.max_row or 0), rows),
                                max_col=min(int(ws.max_column or 0), MAX_COLS),
                                values_only=True):
            values = list(row)
            out.append(values)
            if any(v is not None and _text(v) for v in values):
                blanks = 0
            else:
                blanks += 1
                if blanks >= BLANK_RUN_STOP:
                    break
            if len(out) >= rows:
                break
    except Exception as e:  # noqa: BLE001
        _log.warning("dealerdata: sheet read stopped early (%s)", type(e).__name__)
    return out


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #


def _looks_like_totals(row: list[Any], mapping: dict) -> bool:
    """A `TOTAL` / `AVERAGE` row, or a bare sum with no car attached to it."""
    for cell in row[:4]:
        if _TOTALS_RE.match(_text(cell)):
            return True
    identity = [mapping.get(f) for f in ("stock", "vin", "make", "model", "year")]
    identity = [i for i in identity if i is not None]
    if identity:
        has_id = any(not _nullish(row[i]) for i in identity if i < len(row))
        money_cols = [mapping.get(f) for f in ("cost", "price", "sale_price")]
        has_money = any(
            parse_money(row[i]) is not None
            for i in money_cols if i is not None and i < len(row))
        if not has_id and has_money:
            return True
    return False


def parse_grid(grid: list[list[Any]], report: ParseReport) -> list[Vehicle]:
    """Grid -> vehicles, filling `report` as it goes. Never raises."""
    header_idx, mapping, names, unmapped, warnings = find_header(grid)
    report.warnings = tuple(list(report.warnings) + list(warnings))
    if header_idx < 0:
        report.error = ("no header row found — none of the first"
                        f" {HEADER_SCAN_ROWS} rows named columns I recognise")
        report.rows_scanned = len(grid)
        return []
    report.header_row = header_idx + 1
    report.mapped = dict(names)
    report.missing = tuple(f for f in FIELDS if f not in mapping)
    report.unmapped_columns = tuple(dict.fromkeys(unmapped))
    header_row = grid[header_idx]
    extra_cols = {i: _text(header_row[i]) for i in range(len(header_row))
                  if _text(header_row[i]) and i not in set(mapping.values())}

    vehicles: list[Vehicle] = []
    skipped: dict[str, int] = {}

    def _skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    def _cell(row: list[Any], fld: str) -> Any:
        idx = mapping.get(fld)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    for n in range(header_idx + 1, len(grid)):
        row = grid[n]
        report.rows_scanned += 1
        filled = [_text(c) for c in row if _text(c)]
        if not filled:
            _skip("blank")
            continue
        if _looks_like_totals(row, mapping):
            _skip("totals")
            continue
        # One lone cell of prose at the bottom ("Notes: floor plan due the
        # 5th") is a note the owner left himself, not a car with a very long
        # stock number.
        if len(filled) == 1 and (" " in filled[0] or len(filled[0]) > 24):
            _skip("note")
            continue
        v = Vehicle(
            row=n + 1,
            stock=_text(_cell(row, "stock")),
            vin=_text(_cell(row, "vin")).upper(),
            year=parse_year(_cell(row, "year")),
            make=_text(_cell(row, "make")),
            model=_text(_cell(row, "model")),
            mileage=parse_int(_cell(row, "mileage")),
            cost=parse_money(_cell(row, "cost")),
            price=parse_money(_cell(row, "price")),
            acquired=parse_date(_cell(row, "acquired")),
            sold=parse_date(_cell(row, "sold")),
            sale_price=parse_money(_cell(row, "sale_price")),
            status=parse_status(_cell(row, "status")),
        )
        if _nullish(v.stock):
            v.stock = ""
        if _nullish(v.vin):
            v.vin = ""
        v.extra = {name: _text(row[i]) for i, name in extra_cols.items()
                   if i < len(row) and _text(row[i])}
        # A row with no identity and no money at all is a spacer or a note.
        identifying = any((v.stock, v.vin, v.make, v.model, v.year))
        numeric = any(x is not None for x in
                      (v.cost, v.price, v.sale_price, v.mileage))
        if not identifying and not numeric:
            _skip("note")
            continue
        if not identifying:
            _skip("no-vehicle")
            continue
        vehicles.append(v)

    report.rows_used = len(vehicles)
    report.skipped = skipped

    # A mapped column that yielded nothing is worth saying out loud: it is what
    # a formula column with no cached value looks like after data_only=True.
    checks = (("cost", lambda v: v.cost), ("price", lambda v: v.price),
              ("sale_price", lambda v: v.sale_price),
              ("acquired", lambda v: v.acquired), ("sold", lambda v: v.sold),
              ("mileage", lambda v: v.mileage))
    dead = [FIELD_LABELS[f] for f, get in checks
            if f in mapping and vehicles and all(get(v) is None for v in vehicles)]
    if dead:
        report.warnings = tuple(list(report.warnings) + [
            "these columns exist but hold no readable values (formulas without"
            " a saved result, or text I could not parse): " + ", ".join(dead)])
    return vehicles


def parse_workbook(path: str | Path, sheet: str = "") -> Inventory:
    """Read and parse a workbook. Never raises; failures land in the report."""
    raw = str(path or "").strip()
    if not raw:
        return Inventory([], ParseReport(
            parsed_at=time.time(), error="no workbook path is configured"))
    p = Path(os.path.expanduser(raw))
    report = ParseReport(path=str(p), parsed_at=time.time())
    try:
        report.source_mtime = p.stat().st_mtime
    except OSError:
        report.source_mtime = 0.0
    try:
        name, grid, sheets, warnings, error = read_grid(p, sheet)
        report.sheet = name
        report.sheets = sheets
        report.warnings = tuple(warnings)
        if error:
            report.error = error
            return Inventory([], report)
        vehicles = parse_grid(grid, report)
        return Inventory(vehicles, report)
    except Exception as e:  # noqa: BLE001 — a bad sheet is never an exception
        _log.error("dealerdata: parse failed (%s)", type(e).__name__)
        report.error = f"the workbook could not be parsed ({type(e).__name__})"
        return Inventory([], report)


# --------------------------------------------------------------------------- #
# cache
# --------------------------------------------------------------------------- #


def _stamp(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _cache_read(cache: Path, key: dict) -> Inventory | None:
    try:
        raw = json.loads(cache.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
        return None
    if raw.get("key") != key:
        return None
    try:
        report = ParseReport.from_json(raw.get("report") or {})
        vehicles = [Vehicle.from_json(v) for v in raw.get("vehicles") or []
                    if isinstance(v, dict)]
    except Exception:  # noqa: BLE001 — a torn cache is simply not a cache
        return None
    report.cached = True
    return Inventory(vehicles, report)


def _cache_write(cache: Path, key: dict, inv: Inventory) -> None:
    try:
        write_json_atomic(cache, {
            "version": CACHE_VERSION,
            "key": key,
            "report": inv.report.to_json(),
            "vehicles": [v.to_json() for v in inv.vehicles],
        })
    except Exception as e:  # noqa: BLE001 — the cache is an optimization
        _log.warning("dealerdata: cache write failed (%s)", type(e).__name__)


def load(path: str | Path, sheet: str = "", *,
         cache_path: str | Path | None = None,
         force: bool = False) -> Inventory:
    """The entry point: parsed inventory, cached on the workbook's mtime+size.

    BLOCKING (stat, read, parse) — call it through `ctx.tasks.run_sync`.
    """
    p = Path(os.path.expanduser(str(path or "")))
    cache = Path(cache_path) if cache_path else CACHE_PATH
    mtime_ns, size = _stamp(p)
    key = {"path": str(p), "sheet": str(sheet or ""),
           "mtime_ns": mtime_ns, "size": size}
    if not force and mtime_ns:
        hit = _cache_read(cache, key)
        if hit is not None:
            return hit
    inv = parse_workbook(p, sheet)
    if mtime_ns and not inv.report.error:
        _cache_write(cache, key, inv)
    return inv
