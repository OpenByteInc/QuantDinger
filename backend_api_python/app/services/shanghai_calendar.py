"""Published Shanghai holidays shared by live execution, research and scheduling."""

from __future__ import annotations

import logging
import re
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import lru_cache
from threading import Lock

import pandas as pd
from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar

logger = logging.getLogger(__name__)
SSE_URL = "https://www.sse.com.cn/disclosure/dealinstruc/closed/"
# https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
_BUNDLED = {
    2027: (
        "2027-01-01", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10",
        "2027-02-11", "2027-02-12", "2027-04-05", "2027-05-03", "2027-05-04",
        "2027-05-05", "2027-06-09", "2027-09-15", "2027-10-01", "2027-10-04",
        "2027-10-05", "2027-10-06", "2027-10-07",
    ),
}
_HOLIDAY_MONTHS = {
    "元旦": (1,), "春节": (1, 2), "清明节": (4,), "劳动节": (4, 5),
    "端午节": (5, 6), "中秋节": (9, 10), "国庆节": (9, 10),
}
_DATE = re.compile(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日[（(]星期([一二三四五六日天])[）)]")


def _parse_date(value: str, year: int) -> date:
    match = _DATE.fullmatch(value)
    if not match:
        raise ValueError("Unexpected SSE date format")
    explicit_year, month, day, weekday = match.groups()
    parsed = date(int(explicit_year or year), int(month), int(day))
    if parsed.year != year or "一二三四五六日"[parsed.weekday()] != weekday.replace("天", "日"):
        raise ValueError("Inconsistent SSE date")
    return parsed


def _validate_holidays(year: int, holidays: tuple[date, ...]) -> None:
    fixed = (date(year, 1, 1), date(year, 5, 1), date(year, 10, 1))
    if (
        not 10 <= len(holidays) <= 30
        or tuple(sorted(set(holidays))) != holidays
        or any(day.year != year or day.weekday() >= 5 for day in holidays)
        or any(day.weekday() < 5 and day not in holidays for day in fixed)
    ):
        raise ValueError("Invalid SSE holiday set")


def parse_sse_holidays(html: str) -> tuple[int, tuple[date, ...]]:
    from bs4 import BeautifulSoup

    doc = BeautifulSoup(html, "html.parser")
    heading = doc.find("strong", string=re.compile(r"^\s*\d{4}年休市安排\s*$"))
    if heading is None:
        raise ValueError("Missing annual SSE heading")
    table = heading.find_next("table")
    if table is None:
        raise ValueError("Missing annual SSE schedule")
    year = int(heading.get_text(strip=True)[:4])
    seen = set()
    holidays = []
    for row in table.find_all("tr"):
        name, text = (re.sub(r"\s+", "", td.get_text()) for td in row.find_all("td"))
        names = re.split("[、和]", name.rstrip("：:"))
        closed, reopened = text.split("休市，", 1)
        starts, _, ends = closed.partition("至")
        start = _parse_date(starts, year)
        end = _parse_date(ends, year) if ends else start
        resume, marker, _ = reopened.partition("起照常开市")
        opening = _parse_date(resume, year)
        expected = end + timedelta(days=1)
        while expected.weekday() >= 5:
            expected += timedelta(days=1)
        if not marker or opening != expected or not 0 <= (end - start).days <= 14:
            raise ValueError("Inconsistent SSE closure interval")
        for name in names:
            if name in seen or start.month not in _HOLIDAY_MONTHS.get(name, ()):
                raise ValueError("Unexpected SSE holiday")
            seen.add(name)
        holidays.extend(day.date() for day in pd.bdate_range(start, end))
    if seen != _HOLIDAY_MONTHS.keys():
        raise ValueError("Incomplete annual SSE schedule")
    result = tuple(holidays)
    _validate_holidays(year, result)
    return year, result


def _target_year() -> int:
    today = datetime.now(XSHGExchangeCalendar.tz).date()
    return today.year + int(today.month == 12)


def refresh_sse_holidays() -> dict:
    """Fetch only in the maintenance worker, without holding a DB connection."""
    import requests

    from app.utils.db import get_db_transaction

    target = _target_year()
    last = shanghai_calendar().last_session.year
    if last >= target:
        return {"skipped": True}
    response = requests.get(SSE_URL, timeout=(5, 10), allow_redirects=False)
    response.raise_for_status()
    year, holidays = parse_sse_holidays(response.content.decode("utf-8"))
    if year != last + 1:
        logger.info("SSE published year %s, awaiting %s", year, last + 1)
        return {"skipped": True, "year": year}
    with get_db_transaction() as db, closing(db.cursor()) as cursor:
        cursor.execute(
            """INSERT INTO qd_market_holidays (exchange_code, calendar_year, holidays)
               VALUES ('XSHG', %s, %s) ON CONFLICT DO NOTHING RETURNING calendar_year""",
            (year, list(holidays)),
        )
    return {"year": year, "holidays": len(holidays)}


def _published_years(after: int):
    from app.utils.db import get_db_connection

    with get_db_connection() as db, closing(db.cursor()) as cursor:
        cursor.execute(
            """SELECT calendar_year, holidays FROM qd_market_holidays
               WHERE exchange_code = 'XSHG' AND calendar_year > %s ORDER BY calendar_year""",
            (after,),
        )
        return cursor.fetchall()


@lru_cache(maxsize=2)
def _build_calendar(extra: tuple[date, ...]):
    holidays = XSHGExchangeCalendar.precomputed_holidays()
    for year, dates in _BUNDLED.items():
        if year == holidays.max().year + 1:
            holidays = holidays.union(pd.to_datetime(dates))
    if extra:
        holidays = holidays.union(pd.to_datetime(extra))

    class PublishedShanghaiCalendar(XSHGExchangeCalendar):
        @classmethod
        def precomputed_holidays(cls):
            return holidays

    return PublishedShanghaiCalendar(end=PublishedShanghaiCalendar.bound_max())


_lock = Lock()
_refresh_after = 0.0
_extra: tuple[date, ...] = ()


def shanghai_calendar():
    """Extend only through consecutive verified years. Never infer missing holidays."""
    global _refresh_after, _extra
    current = _build_calendar(_extra)
    if current.last_session.year >= _target_year() or time.monotonic() < _refresh_after:
        return current
    with _lock:
        if time.monotonic() >= _refresh_after:
            try:
                last = _build_calendar(_extra).last_session.year
                for row in _published_years(last):
                    if row["calendar_year"] != last + 1:
                        raise ValueError("Missing intermediate SSE calendar year")
                    dates = tuple(row["holidays"])
                    _validate_holidays(last + 1, dates)
                    _extra += dates
                    last += 1
            except Exception:
                logger.warning("Could not extend the Shanghai calendar", exc_info=True)
            # Recheck more often when the current year itself is missing.
            covered = _build_calendar(_extra).last_session.year >= datetime.now(XSHGExchangeCalendar.tz).year
            _refresh_after = time.monotonic() + (900 if covered else 60)
        return _build_calendar(_extra)
