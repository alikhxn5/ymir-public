"""_uscal - US civil and NYSE trading calendar math (pure functions, no IO).

Shared by the almanac plugin (holiday awareness) and markets (open-anchored
brief, market-closed notices). Everything here is deterministic date math;
no network, no LLM, no state. All "local" times use the machine's zone via
zoneinfo conversion from America/New_York, so an exchange that opens 9:30
Eastern reads as 8:30 in Nashville without hardcoding an offset.

NYSE observation rules implemented:
  * Holiday on Saturday: observed the Friday before, EXCEPT New Year's Day
    (when Jan 1 is a Saturday the exchange takes no substitute day).
  * Holiday on Sunday: observed the Monday after.
  * Good Friday: always closed (Gregorian computus below).
Early closes (13:00 Eastern): July 3 when it is a weekday and July 4 is not
a Saturday; the day after Thanksgiving; Christmas Eve when it is a weekday.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

NYSE_OPEN_ET = time(9, 30)
NYSE_CLOSE_ET = time(16, 0)
NYSE_EARLY_CLOSE_ET = time(13, 0)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th (1-based) given weekday (Mon=0) of a month."""
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous computus)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def federal_holidays(year: int) -> dict[date, str]:
    """All 11 US federal holidays for a year, on their ACTUAL dates."""
    return {
        date(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 1, 0, 3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, 0, 3): "Washington's Birthday (Presidents Day)",
        _last_weekday(year, 5, 0): "Memorial Day",
        date(year, 6, 19): "Juneteenth",
        date(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 10, 0, 2): "Columbus Day",
        date(year, 11, 11): "Veterans Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving",
        date(year, 12, 25): "Christmas Day",
    }


def _observed(d: date, new_years: bool = False) -> date | None:
    """NYSE observed date for a fixed-date holiday; None when unobserved."""
    if d.weekday() == 5:
        return None if new_years else d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> dict[date, str]:
    """NYSE full-closure days for a year, on their OBSERVED dates."""
    out: dict[date, str] = {}

    def put(d: date | None, name: str) -> None:
        if d is not None:
            out[d] = name

    put(_observed(date(year, 1, 1), new_years=True), "New Year's Day")
    put(_nth_weekday(year, 1, 0, 3), "Martin Luther King Jr. Day")
    put(_nth_weekday(year, 2, 0, 3), "Washington's Birthday")
    put(easter(year) - timedelta(days=2), "Good Friday")
    put(_last_weekday(year, 5, 0), "Memorial Day")
    put(_observed(date(year, 6, 19)), "Juneteenth")
    put(_observed(date(year, 7, 4)), "Independence Day")
    put(_nth_weekday(year, 9, 0, 1), "Labor Day")
    put(_nth_weekday(year, 11, 3, 4), "Thanksgiving")
    put(_observed(date(year, 12, 25)), "Christmas Day")
    return out


def nyse_early_closes(year: int) -> dict[date, str]:
    """Half days (13:00 Eastern close), on their actual dates."""
    out: dict[date, str] = {}
    jul3 = date(year, 7, 3)
    if jul3.weekday() < 5 and date(year, 7, 4).weekday() != 5:
        out[jul3] = "day before Independence Day"
    out[_nth_weekday(year, 11, 3, 4) + timedelta(days=1)] = "day after Thanksgiving"
    dec24 = date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in nyse_holidays(year):
        out[dec24] = "Christmas Eve"
    return out


def nyse_holiday_name(d: date) -> str | None:
    """The holiday closing the NYSE on this date, or None."""
    return nyse_holidays(d.year).get(d)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def next_trading_day(d: date) -> date:
    n = d + timedelta(days=1)
    while not is_trading_day(n):
        n += timedelta(days=1)
    return n


def market_open_local(d: date) -> datetime:
    """NYSE open for date ``d`` expressed in the machine's local timezone."""
    return datetime.combine(d, NYSE_OPEN_ET, tzinfo=ET).astimezone().replace(tzinfo=None)


def market_close_local(d: date) -> datetime:
    close = NYSE_EARLY_CLOSE_ET if d in nyse_early_closes(d.year) else NYSE_CLOSE_ET
    return datetime.combine(d, close, tzinfo=ET).astimezone().replace(tzinfo=None)


def federal_holiday_name(d: date) -> str | None:
    return federal_holidays(d.year).get(d)
