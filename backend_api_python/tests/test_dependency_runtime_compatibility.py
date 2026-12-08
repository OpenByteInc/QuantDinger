"""Exercise installed dependency behavior at the application's integration points."""
from contextlib import nullcontext
from datetime import datetime, timezone
import io
import subprocess
import sys
from types import SimpleNamespace

import pytest


def _acquire_in_another_process(path):
    return subprocess.run(
        [sys.executable, "-c", """
import sys
from filelock import FileLock, Timeout
try:
    with FileLock(sys.argv[1], timeout=0.2):
        print('acquired')
except Timeout:
    print('blocked')
""", str(path)], capture_output=True, text=True, timeout=10, check=True,
    ).stdout.strip()


def test_filelock_excludes_another_process_and_releases_after_exception(tmp_path):
    from filelock import FileLock

    path = tmp_path / "shared.lock"
    with pytest.raises(RuntimeError, match="work failed"):
        with FileLock(path):
            assert _acquire_in_another_process(path) == "blocked"
            raise RuntimeError("work failed")
    assert _acquire_in_another_process(path) == "acquired"


def test_async_filelock_is_released_when_finished_task_is_collected(tmp_path):
    import asyncio
    import gc
    import weakref
    from filelock import AsyncFileLock

    path = tmp_path / "async.lock"
    lock = AsyncFileLock(path)
    asyncio.run(lock.acquire())
    assert _acquire_in_another_process(path) == "blocked"
    reference = weakref.ref(lock)
    del lock
    gc.collect()
    assert reference() is None
    assert _acquire_in_another_process(path) == "acquired"


def _disclosure_http(content):
    response = SimpleNamespace(
        status_code=200, raise_for_status=lambda: None,
        iter_content=lambda size: (content[i:i + size] for i in range(0, len(content), size)),
    )
    return SimpleNamespace(get=lambda *args, **kwargs: nullcontext(response))


def test_disclosure_extracts_real_pdf_and_keeps_six_page_limit():
    from reportlab.pdfgen import canvas
    from app.data_providers.asset_events import read_disclosure

    buffer = io.BytesIO()
    report = canvas.Canvas(buffer)
    for page in range(7):
        report.drawString(20, 700, f"PAGE_{page} Revenue increased with audited earnings and cash flows.")
        report.showPage()
    report.save()
    result = read_disclosure(
        {"url": "https://static.cninfo.com.cn/finalpage/2026-11-18/123.PDF"},
        http=_disclosure_http(buffer.getvalue()),
    )
    assert result["document_pages"] == 7
    assert result["excerpt_pages"] == 6
    assert result["evidence_depth"] == "document_excerpt"
    assert "PAGE_0" in result["summary"] and "PAGE_5" in result["summary"]
    assert "PAGE_6" not in result["summary"]


def test_disclosure_malformed_pdf_raises_instead_of_returning_an_excerpt():
    from pypdf.errors import PdfReadError
    from app.data_providers.asset_events import read_disclosure

    with pytest.raises(PdfReadError):
        read_disclosure(
            {"url": "https://static.cninfo.com.cn/finalpage/2026-11-18/123.PDF"},
            http=_disclosure_http(b"%PDF-1.7\nnot a valid document\n%%EOF\n"),
        )


@pytest.mark.parametrize("interval", ["1d", "1m"])
def test_yfinance_real_parser_preserves_adjusted_prices_and_dst(monkeypatch, interval):
    import yfinance as yf
    from yfinance.scrapers.history import PriceHistory
    from app.data_sources.us_stock import USStockDataSource

    dates = [datetime(2026, 10, 30, 13, 30, tzinfo=timezone.utc),
             datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)]
    payload = {"chart": {"error": None, "result": [{
        "meta": {"symbol": "AAPL", "exchangeTimezoneName": "America/New_York",
                 "instrumentType": "EQUITY", "currency": "USD", "priceHint": 2,
                 "validRanges": ["1mo"], "dataGranularity": interval,
                 "tradingPeriods": [[{"start": int(date.timestamp()),
                                      "end": int(date.timestamp()) + 23400,
                                      "timezone": "EDT" if index == 0 else "EST",
                                      "gmtoffset": -14400 if index == 0 else -18000}]
                                    for index, date in enumerate(dates)]},
        "timestamp": [int(date.timestamp()) for date in dates],
        "indicators": {
            "quote": [{"open": [98.0, 101.0], "high": [102.0, 104.0],
                       "low": [96.0, 100.0], "close": [100.0, 102.0], "volume": [1000, 2000]}],
            "adjclose": [{"adjclose": [50.0, 102.0]}],
        },
        "events": {},
    }]}}
    calls = []

    def get(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text="", json=lambda: payload)

    ticker = yf.Ticker("AAPL")
    ticker._price_history = PriceHistory(
        SimpleNamespace(get=get, cache_get=get), "AAPL", "America/New_York",
    )
    monkeypatch.setattr(yf, "Ticker", lambda symbol: ticker)
    frame = USStockDataSource.__new__(USStockDataSource)._fetch_yfinance(
        "AAPL", interval, datetime(2026, 10, 30, tzinfo=timezone.utc),
        datetime(2026, 11, 3, tzinfo=timezone.utc),
    )
    assert frame is not None and len(frame) == 2
    assert frame["Close"].tolist() == [50.0, 102.0]
    assert frame["Open"].tolist() == [49.0, 101.0]
    assert frame["Volume"].tolist() == [1000, 2000]
    assert str(frame.index.tz) == "America/New_York"
    assert [date.utcoffset().total_seconds() for date in frame.index] == [-14400, -18000]
    assert calls[0]["params"]["interval"] == interval
