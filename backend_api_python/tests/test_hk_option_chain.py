import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
import requests

from app.research import hk_option_chain as hk


_CSV = """"STOCK OPTIONS DAILY MARKET REPORT AS AT 18 DEC 2026"
"HKATS CODE","UNDERLYING STOCK",,"TOTAL","CALLS","PUTS","TOTAL","CALLS","PUTS","IV%*"
TCH,TENCENT,(00700),1,1,0,3,2,1,24
ALA,ALH (ADJ-A),(00241),1,1,0,3,2,1,29
ALH,ALI HEALTH,(00241),1,1,0,3,2,1,27
"CONTRACT",,,"OPENING PRICE#","DAILY HIGH#","DAILY LOW#","SETTLEMENT PRICE","CHANGE IN SETTLEMENT","IV%","VOLUME","OPEN INTEREST","CHANGE IN OI"
"CLASS TCH - TENCENT",,,"CLOSING PRICE HK$ 341.000"
18DEC26,340.00,C,1,2,3,1.00,-1.2,0,105,80,+2
30DEC26,340.00,C,1,2,3,6.30,+1.5,24,0,0,0
30DEC26,340.00,P,1,2,3,5.22,+0.09,23,4512,24655,+594
28JAN27,400.00,C,1,2,3,-,-,0,7,2,-
31FEB27,9.00,P,1,2,3,5,0,55,1,1,0
30DEC26,NaN,P,1,2,3,5,0,55,1,1,0
,,,,,,,"TOTAL PUT",,4512,24655,+594
"CLASS ALA - ALH (ADJ-A)",,,"CLOSING PRICE HK$   2.720"
30DEC26,2.50,C,0,0,0,0.23,0,30,12,12,0
"CLASS ALH - ALI HEALTH",,,"CLOSING PRICE HK$   2.720"
30DEC26,2.50,C,0,0,0,0.23,0,27,1,8,0
,,,"***End of Report***"
"""


def archive(text=_CSV, filename="dqe261218.csv"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(filename, text.replace("\n", "\r\r\n"))
    return buf.getvalue()


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = body
    result._content_consumed = True
    return result


@pytest.fixture
def download(monkeypatch):
    monkeypatch.setattr(hk, "utc", lambda: datetime(2026, 12, 20, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(hk, "_REPORTS", {})
    get = Mock(return_value=response(archive()))
    monkeypatch.setattr(hk, "public_get", get)
    return get


def test_hkex_chain_uses_only_unexpired_contracts_and_never_fakes_quotes(download):
    data = hk.fetch_hk_options("HK.700")
    assert (data["source"], data["spot"], data["price_basis"]) == ("hkex", 341, "settlement")
    assert data["source_url"].endswith("dqe261218.htm")
    assert data["as_of"] == "2026-12-18T16:00:00+08:00"
    assert len(data["rows"]) == 3
    assert data["rows"][0]["volume"] == 0
    assert data["rows"][1] == {"expiry": "2026-12-30", "strike": 340, "side": "put",
                               "volume": 4512, "open_interest": 24655, "iv_pct": 23, "settlement": 5.22}
    assert data["rows"][2] == {"expiry": "2027-01-28", "strike": 400, "side": "call",
                               "volume": 7, "open_interest": 2}
    assert download.call_args.args[0].endswith("dqe261218.zip")
    assert not download.call_args.kwargs["allow_redirects"]


def test_same_daily_archive_reused_across_users_and_symbols_without_merging_adjustments(download):
    symbols = ["00700.HK", "00241", "09636", "0700"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        tencent, health, missing, repeat = pool.map(hk.fetch_hk_options, symbols)
    assert not missing
    assert len(health["rows"]) == 1 and health["rows"][0]["iv_pct"] == 27
    assert tencent == repeat
    tencent["rows"].clear()
    assert len(repeat["rows"]) == 3
    download.assert_called_once()


def test_unpublished_report_can_use_previous_session_at_original_time(download, monkeypatch):
    monkeypatch.setattr(hk, "utc", lambda: datetime(2026, 12, 21, 10, tzinfo=timezone.utc))
    download.side_effect = [response(b"", 404), response(archive())]
    for code in ("00700.HK", "00241"):
        assert hk.fetch_hk_options(code)["as_of"] == "2026-12-18T16:00:00+08:00"
    assert [c.args[0][-13:] for c in download.call_args_list] == ["dqe261221.zip", "dqe261218.zip"]


@pytest.mark.parametrize("payload", [
    response(b"", 429), response(b"not archive"), response(archive(filename="dqe261217.csv")),
    response(archive(_CSV.replace("18 DEC", "17 DEC"))), response(archive(_CSV.replace("IV%", "??"))),
    response(archive(_CSV.replace("341.000", "0"))),
])
def test_invalid_data_and_rate_limits_do_not_trigger_per_user_retries(download, payload):
    download.return_value = payload
    assert hk.fetch_hk_options("00700") == hk.fetch_hk_options("00700") == {}
    download.assert_called_once()


@pytest.mark.parametrize("limit", ["_CSV_SIZE", "_ZIP_SIZE"])
def test_archive_budget(download, monkeypatch, limit):
    monkeypatch.setattr(hk, limit, 10)
    assert not hk.fetch_hk_options("00700")


def test_only_local_numeric_symbols_and_fixed_report_hosts(download):
    assert not hk.fetch_hk_options("https://example.org/700.HK")
    assert not hk.fetch_hk_options("AAPL")
    download.assert_not_called()
