"""_recency — the dated-source contract shared by the research briefs.

Why this exists, concretely. A brief section that is COMPULSORY and
place-shaped ("local news for each region, label each") has to be filled on
every run. When the search turns up nothing current for that place, the
cheapest way to satisfy the template is that place's strongest news-shaped
association in the model's weights, written in the present tense. That is how
"the World Cup is underway at Levi's Stadium" reached a real brief on
2026-07-30 under a Springfield heading, eleven days after the tournament
ended and while a prose recency rule was already in the prompt.

The date was never missing. Every brief injects today's date. What was missing
is any place for the contradiction to SURFACE: the rule was graded by the same
generation that wrote the text, and the output contract required no source and
no date per item, so an undated present-tense sentence violated nothing and
nothing downstream could tell.

So this module does the two things prose alone cannot:

  * `rules(today)` / `date_rule(today)` move the date out of a self-graded
    instruction and INTO the output contract. Every item ends with its source
    and publication date; an item that cannot be dated must not be written;
    and an empty section becomes legal to leave empty, which removes the
    pressure that makes filler the cheapest answer.
  * `strip_stale()` is the layer that holds when the model does it anyway,
    in the same spirit as `kinbrief._strip_meta`: these briefs go to a
    third party's phone with nobody reviewing them in between, so the boundary
    cannot be a sentence in a prompt. An undated claim, or one dated outside
    the window, does not survive to the reader.

Pure stdlib. No model call, no state, no network, no config.

Note on what is NOT possible here: the research runs inside `claude -p`, so no
search result, URL or publication date ever enters this process (brain.py
`_cc`). There is no code path in which Ymir could check a date against the
source itself. The strongest available check is the one below: the model must
STATE the date, and a stated date is then checked deterministically.
"""

from __future__ import annotations

import re
import time
from datetime import datetime

#: How old a dated item may be before it stops counting as current. The prompts
#: ask for the last 24 hours, but a date carries no time of day, so an item
#: dated "Jul 29" and read at any hour on Jul 30 is somewhere in 0-48h. 48 is
#: the smallest window that never drops a genuinely compliant item.
WINDOW_HOURS = 48.0

#: A publication date cannot be meaningfully in the future. A little slack
#: absorbs time zones and editions dated tomorrow; past that, the date is
#: wrong or invented, and either way the item goes.
FUTURE_SLACK_HOURS = 30.0


# --------------------------------------------------------------------------- #
# prompt text — the output contract
# --------------------------------------------------------------------------- #

#: The tense half, for briefs that must not restate a finished event as live.
#: Deliberately names the SHAPE of the events that fail this way rather than
#: any one of them, because the guard that named the World Cup did not hold.
TENSE_RULE = (
    "TENSE: before writing anything in the present tense, compare its date to "
    "today's date. A scheduled or bounded event (a tournament, a summit, an "
    "election, a trial, a storm, a launch) that has finished is over, however "
    "recently it finished and however strongly you associate it with the place "
    "or topic you are writing about. Write what happened and when, never that "
    "it is still happening."
)

#: The section half. An empty section has to be a legal answer, or the model
#: fills it from memory to satisfy the format.
SECTION_RULE = (
    "SECTIONS: start each section with a short label ending in a colon. If a "
    "section has nothing current from the last 24 hours, write its label and "
    "then \"nothing current today.\" and move on. Never fill a section to "
    "satisfy the format, and never reach back to something you already know in "
    "order to fill one. An empty section is a correct answer."
)

#: Appended wherever a persona good-news line is folded into an existing call.
GOOD_NEWS_DATING = (
    "That line is held to the same dating rule as everything else: end it with "
    "its source and publication date in parentheses, like (Nature, Jul 29). If "
    "you cannot date it, skip the line."
)


def date_rule(today: str) -> str:
    """The dating half of the contract, carrying the date it is graded against.

    `today` is the same human date string the caller already puts in the user
    prompt. It is repeated here on purpose: the rule and the date must not be
    separable, because a date that sits alone in another paragraph is exactly
    what the model already ignored."""
    return (
        f"DATING (today is {today}): end every news item with its source and "
        "the date THAT ITEM was published, in parentheses, like this: "
        "(Reuters, Jul 29). Use the publication date, never today's date, and "
        "never a date you did not see. An item you cannot date does not go in."
    )


def rules(today: str) -> str:
    """The whole contract: dating, tense, and permission to leave a section
    empty. For briefs whose sections are labelled slots (the city briefs)."""
    return "\n".join((date_rule(today), TENSE_RULE, SECTION_RULE))


# --------------------------------------------------------------------------- #
# reading a stated date (pure)
# --------------------------------------------------------------------------- #

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

#: Only the LAST parenthetical on a line is read as the item's source stamp,
#: so a parenthetical in the middle of a sentence cannot date an item by
#: accident.
_TAIL = re.compile(r"\(([^()]{1,160})\)\s*[.!?]?\s*$")

_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_MDY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
                  r"(?:,?\s*(\d{4}))?\b")
_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?"
                  r"(?:,?\s*(\d{4}))?\b")


def _month(name: str) -> int | None:
    return _MONTHS.get(str(name or "")[:3].lower())


def _epoch(year: int, month: int, day: int) -> float | None:
    try:
        return datetime(year, month, day).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _pick_year(month: int, day: int, now: float) -> float | None:
    """A bare "Jul 29" means the most recent Jul 29 that is not in the future,
    so a December item read in January dates to last year, not next year."""
    ref = datetime.fromtimestamp(now)
    for year in (ref.year, ref.year - 1):
        ts = _epoch(year, month, day)
        if ts is not None and ts <= now + FUTURE_SLACK_HOURS * 3600:
            return ts
    return None


def parse_date(text: str, now: float | None = None) -> float | None:
    """Epoch seconds for the first date in `text`, or None if there isn't one.

    Understands 2026-07-29, "Jul 29", "July 29, 2026" and "29 July". A relative
    phrase ("yesterday", "2 hours ago") is deliberately NOT understood: the
    contract asks for a date, and an item that cannot show one is treated the
    same as an item with no stamp at all."""
    now = time.time() if now is None else now
    iso = _ISO.search(text or "")
    if iso:
        return _epoch(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    for pattern, month_first in ((_MDY, True), (_DMY, False)):
        hit = pattern.search(text or "")
        if not hit:
            continue
        if month_first:
            month, day, year = _month(hit.group(1)), hit.group(2), hit.group(3)
        else:
            month, day, year = _month(hit.group(2)), hit.group(1), hit.group(3)
        if month is None:
            continue
        day = int(day)
        if not 1 <= day <= 31:
            continue
        if year:
            return _epoch(int(year), month, day)
        return _pick_year(month, day, now)
    return None


def item_date(line: str, now: float | None = None) -> float | None:
    """The publication date this line STATES in its trailing (source, date)
    stamp, or None when it states none."""
    match = _TAIL.search(line or "")
    if not match:
        return None
    return parse_date(match.group(1), now)


def without_stamp(line: str) -> str:
    """The line with its trailing "(source, date)" removed, when it has one.

    For callers that key off the TEXT of a line rather than read it: a dedupe
    key must not change just because the same story got attributed to a
    different outlet or crossed a month boundary."""
    text = (line or "").rstrip()
    match = _TAIL.search(text)
    if not match or parse_date(match.group(1)) is None:
        return text
    return text[:match.start()].rstrip()


def is_current(line: str, *, now: float | None = None,
               window_hours: float = WINDOW_HOURS,
               require_date: bool = True) -> bool:
    """True when this line may be presented as current news.

    `require_date=True`: an undated line is not current, because undated is
    the exact shape the fabricated item arrives in."""
    now = time.time() if now is None else now
    stamped = item_date(line, now)
    if stamped is None:
        return not require_date
    age = now - stamped
    return -FUTURE_SLACK_HOURS * 3600 <= age <= window_hours * 3600


# --------------------------------------------------------------------------- #
# the deterministic filter
# --------------------------------------------------------------------------- #

#: A section label: a short line that is a name and a colon and nothing else.
_LABEL = re.compile(r"^[^:]{1,60}:$")
#: The permitted empty-section line. Anything else has to be dated.
_EMPTY = re.compile(r"^(nothing|none)\b", re.I)
#: A line carrying a link is a posting or an application URL, not a news claim.
_URLISH = re.compile(r"https?://|\bwww\.", re.I)
#: Leading list furniture, so a bullet does not hide a label or an empty line.
_BULLET = re.compile(r"^(?:[-*•●]|\d{1,2}[.)])\s+")
#: The section label after which nothing is a news claim any more. A job
#: posting has an application link and no publication date; holding it to the
#: news contract would delete the jobs half of the brief.
_JOBS_LABEL = re.compile(r"^(jobs?|openings|postings|listings|roles)\b", re.I)

_BLANK, _LABELED, _KEEP, _ITEM = "blank", "label", "keep", "item"


def strip_stale(text: str, *, now: float | None = None,
                window_hours: float = WINDOW_HOURS,
                require_date: bool = True) -> str:
    """Drop news items that cannot show a current publication date.

    `require_date=True` (the city-section briefs, kinbrief/guestbrief):
    an item with no dated source is dropped. Their sections are compulsory
    slots over a shipped default city, which is precisely where filler goes,
    and their body may safely be empty because the greeting and the weather
    are assembled separately.

    `require_date=False` (worldbrief): only an item whose STATED date is
    outside the window is dropped. Its brief already required attribution and
    dating and has never produced this symptom, and it is the owner's only
    world-news surface, so a brief written in a slightly different shape must
    degrade rather than vanish.

    Left untouched in both modes: blank lines, lines carrying a URL, the
    permitted "nothing current today." line, and everything from a jobs label
    onward. A section label whose items were all dropped goes with them, so
    the reader never sees a heading with nothing under it.
    """
    now = time.time() if now is None else now
    marked: list[tuple[str, str]] = []
    in_jobs = False
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        body = _BULLET.sub("", line.strip())
        if in_jobs:
            marked.append((_KEEP, line))
            continue
        if not body:
            marked.append((_BLANK, line))
            continue
        if _LABEL.match(body):
            if _JOBS_LABEL.match(body):
                in_jobs = True
                marked.append((_KEEP, line))
            else:
                marked.append((_LABELED, line))
            continue
        if _URLISH.search(body):
            marked.append((_KEEP, line))
            continue
        # "Springfield / Bay Area, CA: nothing current today." — the label is
        # inline, and what follows it asserts nothing, so it stands.
        after = body.split(":", 1)[1].strip() if ":" in body[:60] else body
        if _EMPTY.match(body) or _EMPTY.match(after):
            marked.append((_KEEP, line))
            continue
        if is_current(body, now=now, window_hours=window_hours,
                      require_date=require_date):
            marked.append((_ITEM, line))
    return _render(marked)


def strip_marked_undated(text: str, marker: str, *, now: float | None = None,
                         window_hours: float = WINDOW_HOURS) -> str:
    """Drop a marker-prefixed line that cannot show a current dated source.

    The persona good-news line is folded into briefs that are otherwise
    grounded in local notes or already dated, and it is the one line in them
    permitted to come from a bare web search. It carries a fixed marker, which
    makes it the one line a filter can find without guessing at the shape of
    everything around it."""
    now = time.time() if now is None else now
    kept = [
        raw for raw in (text or "").splitlines()
        if not (raw.strip().startswith(marker)
                and not is_current(raw.strip(), now=now,
                                   window_hours=window_hours))
    ]
    return "\n".join(kept).strip()


def _render(marked: list[tuple[str, str]]) -> str:
    """Emit the surviving lines: orphaned labels dropped, blank runs collapsed."""
    out = [line for i, (kind, line) in enumerate(marked)
           if kind != _LABELED or _has_content(marked, i)]
    tidy: list[str] = []
    for line in out:
        if line.strip():
            tidy.append(line)
        elif tidy and tidy[-1].strip():
            tidy.append("")
    while tidy and not tidy[-1].strip():
        tidy.pop()
    return "\n".join(tidy).strip()


def _has_content(marked: list[tuple[str, str]], i: int) -> bool:
    """True when something survived under the label at index `i`."""
    for kind, _line in marked[i + 1:]:
        if kind == _BLANK:
            continue
        return kind != _LABELED
    return False
