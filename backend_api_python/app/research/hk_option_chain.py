"""End-of-day equity option chains from the HKEX stock options daily market report."""

import csv
import io
import re
import zipfile
import zlib
from datetime import date
from functools import lru_cache
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import requests

from app.utils.market_http import public_get

from .equity_context import canonical, utc
from .fundamentals import finite_number

_BASE = "https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/"
_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
_ZIP_SIZE, _CSV_SIZE = 3_000_000, 16_000_000
_REPORTS = {}
_LOCK = Lock()


def _index(body, day):
    """Keep the CSV blocks, not a Python object for every contract on the exchange."""
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        info = archive.getinfo(f"dqe{day:%y%m%d}.csv")
        if (len(archive.infolist()) != 1 or info.file_size > _CSV_SIZE
                or info.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)):
            raise ValueError("Unexpected HKEX archive")
        text = archive.read(info).decode("latin-1")
    header, *sections = text.split('"CLASS ')
    stamp = f"{day.day:02d} {_MONTHS[day.month - 1]} {day.year}"
    if (f'"STOCK OPTIONS DAILY MARKET REPORT AS AT {stamp}"' not in header
            or '"SETTLEMENT PRICE","CHANGE IN SETTLEMENT","IV%","VOLUME","OPEN INTEREST"' not in header
            or '"***End of Report***"' not in text):
        raise ValueError("Unexpected HKEX report")
    classes = {}
    for row in csv.reader(header.splitlines()):
        if (len(row) == 10 and re.fullmatch(r"[A-Z0-9]{3}", row[0])
                and re.fullmatch(r"\([0-9]{5}\)", row[2]) and "(ADJ" not in row[1].upper()):
            classes[row[0]] = row[2][1:-1]
    index = {}
    for block in sections:
        code = classes.get(block.split(" - ", 1)[0])
        if code:
            # Never combine a stock's standard class with an ambiguous adjusted series.
            index[code] = block if code not in index else None
    if not index:
        raise ValueError("Missing HKEX stock option classes")
    return index


def _download(day, deadline):
    out = bytearray()
    url = f"{_BASE}dqe{day:%y%m%d}.zip"
    with public_get(url, stream=True, timeout=max(0.1, deadline - monotonic()), allow_redirects=False) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected HKEX response")
        for chunk in response.iter_content(65536):
            if monotonic() > deadline or len(out) + len(chunk) > _ZIP_SIZE:
                raise ValueError("HKEX download exceeded budget")
            out.extend(chunk)
    return _index(out, day)


def _report(day, deadline):
    # One archive covers every underlying. Serialize concurrent first reads across symbols.
    if not _LOCK.acquire(timeout=max(0, deadline - monotonic())):
        return {}
    try:
        expiry, report = _REPORTS.get(day, (0, None))
        if expiry > monotonic():
            return report
        if monotonic() >= deadline:
            return {}
        try:
            report = _download(day, deadline)
            ttl = 21600 if report else 900
        except requests.HTTPError as exc:
            report = {}
            ttl = 3600 if getattr(exc.response, "status_code", None) in (403, 429) else 300
        except (OSError, zipfile.BadZipFile, zlib.error, ValueError, KeyError, csv.Error, RuntimeError):
            report, ttl = {}, 300
        _REPORTS[day] = monotonic() + ttl, report
        if len(_REPORTS) > 2:
            del _REPORTS[min(_REPORTS)]
        return report
    finally:
        _LOCK.release()


@lru_cache(maxsize=128)
def _expiry(value):
    if re.fullmatch(r"[0-9]{2}[A-Z]{3}[0-9]{2}", value):
        try:
            return date(2000 + int(value[-2:]), _MONTHS.index(value[2:5]) + 1, int(value[:2]))
        except ValueError:
            return None
    return None


def _chain(block, close):
    day = close.date()
    lines = block.splitlines()
    price = re.search(r'"CLOSING PRICE HK\$\s+([0-9.]+)"', lines[0])
    spot = finite_number(price[1]) if price else None
    if not spot or spot <= 0:
        return {}
    rows = []
    for cells in csv.reader(lines[1:]):
        if len(cells) != 12 or cells[2] not in ("C", "P"):
            continue
        expiry = _expiry(cells[0])
        strike = finite_number(cells[1])
        if not expiry or expiry <= day or not strike or strike <= 0:
            continue
        row = {"expiry": expiry.isoformat(), "strike": strike, "side": "call" if cells[2] == "C" else "put"}
        for field, i in (("volume", 9), ("open_interest", 10)):
            if re.fullmatch(r"[0-9]{1,12}", cells[i]):
                row[field] = int(cells[i])
        for field, i in (("settlement", 6), ("iv_pct", 8)):
            value = finite_number(cells[i])
            if value and value > 0:
                row[field] = value
        if row.keys() & {"open_interest", "volume", "iv_pct", "settlement"}:
            rows.append(row)
    if not rows:
        return {}
    return {"source": "hkex", "source_url": f"{_BASE}dqe{day:%y%m%d}.htm",
            "as_of": close.isoformat(), "price_basis": "settlement", "spot": spot, "rows": rows}


def fetch_hk_options(symbol, *, timeout=5):
    """Return standard HKD contracts. The closing time and spot belong to the same session."""
    from app.services.market_schedule import _calendar, latest_completed_session

    deadline = monotonic() + timeout
    try:
        code = canonical("HKStock", symbol)[:5]
        day = latest_completed_session("HKStock", utc()).date()
        calendar = _calendar("HKStock")
        report = _report(day, deadline)
        if report is None:  # The latest session's file has not been published yet.
            day = calendar.previous_session(day).date()
            report = _report(day, deadline)
        block = (report or {}).get(code)
        if block:
            close = calendar.session_close(day).to_pydatetime().astimezone(ZoneInfo("Asia/Hong_Kong"))
            return _chain(block, close)
    except (ValueError, KeyError, RuntimeError, csv.Error):
        pass
    return {}
