"""No live requests. Exercise the research worker's issuer and excerpt boundaries."""

from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
import requests

from app.data_providers import asset_events, us_research
from app.research import equity_collector, filing_text as filings

TODAY = date(2026, 4, 1)
NOW = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)
ZONE = ZoneInfo("Asia/Hong_Kong")
ISSUER = {"cik": "0000012345"}
BASE = "https://www.sec.gov/Archives/edgar/data/12345/000099999926000010/"
SECTEXT = "The Company entered into a joint venture to manufacture components for customers in the region."
HK_PATH = "/listedco/listconews/sehk/2026/0331/2026033100028.pdf"


def _index(form="8-K", file="report.htm"):
    return {"form": form, "source": "sec_edgar", "url": BASE + file,
            "accession_number": "0000999999-26-000010", "filing_date": "2026-03-31",
            "event_id": "original-event", "revision": "v1", "evidence_depth": "filing_index"}


def _response(body, status=200):
    response = MagicMock(status_code=status)
    response.__enter__.return_value = response
    response.iter_content.return_value = [body if isinstance(body, bytes) else body.encode()]
    return response


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "sec,hkex,cninfo,cninfo_pdf")
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    monkeypatch.setattr(equity_collector, "utc", lambda: NOW)
    client = MagicMock()
    sessions = MagicMock()
    sessions.return_value.__enter__.return_value = client
    monkeypatch.setattr(requests, "Session", sessions)
    return client


def _batch(symbol="ISS"):
    return equity_collector._Batch(symbol, equity_collector.Sources())


def _http_error(status, retry=""):
    response = requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = retry
    return requests.HTTPError(response=response)


@pytest.mark.parametrize("status", [403, 404, 410, 503])
def test_archive_errors_do_not_suspend_submissions_or_companyfacts(session, status):
    batch = _batch()
    session.get.side_effect = _http_error(status)
    doc = _index()
    assert filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY) == [doc]
    assert batch.fetch("filings", "sec", lambda: "index") == "index"
    assert batch.fetch("financials", "sec", lambda: "companyfacts") == "companyfacts"
    if status in (404, 410):
        assert batch.provenance["excerpt_0"]["status"] == "empty"
        filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY)
        session.get.assert_called_once()
        assert batch.sources.read("sec", ("filing", "other"), 60, lambda: "body")[0] == "body"
    else:
        assert batch.sources.read("sec", ("filing", "other"), 60, pytest.fail)[1]["status"] == "cooldown"


@pytest.mark.parametrize("first,other", [("filing", "financials"), ("filings", "filing")])
def test_sec_budgets_are_separate_but_serialized(session, monkeypatch, first, other):
    monkeypatch.setattr(equity_collector, "monotonic", lambda: 100)
    sleep = MagicMock()
    monkeypatch.setattr(equity_collector, "sleep", sleep)
    sources = equity_collector.Sources()
    for i in range(10):
        assert sources.read("sec", (first, i), 60, lambda: "body")[0] == "body"
    assert sources.read("sec", (first, 10), 60, pytest.fail)[1]["status"] == "budget"
    assert sources.read("sec", (other, 10), 60, lambda: "ok")[0] == "ok"
    sleep.assert_called_with(0.5)
    assert list(sources._limits) == ["sec"]
    monkeypatch.setenv("RESEARCH_SOURCES", "")
    assert sources.read("sec", (first, 0), 60, pytest.fail)[1]["status"] == "disabled"


@pytest.mark.parametrize("first", ["filing", "filings"])
@pytest.mark.parametrize("retry,delay", [
    ("7200", 7200), ("Wed, 01 Apr 2026 14:00:00 GMT", 7200), ("malformed", 3600), ("10", 3600),
])
def test_sec_rate_limit_covers_both_hosts_and_preserves_cached_data(session, monkeypatch, first, retry, delay):
    now = 100
    monkeypatch.setattr(equity_collector, "monotonic", lambda: now)
    sources = equity_collector.Sources()
    keys = ("filing", "financials")
    for key in keys:
        sources.read("sec", (key, "cached"), 90, lambda: "safe")
    fail = MagicMock(side_effect=_http_error(429, retry))
    assert sources.read("sec", (first, "limited"), 60, fail)[1]["status"] == "failed"
    for key in keys:
        assert sources.read("sec", (key, "cached"), 90, pytest.fail)[0] == "safe"
    now += delay - 10
    for key in keys:
        assert sources.read("sec", (key, "other"), 60, pytest.fail)[1]["status"] == "cooldown"
    now += 11
    for key in keys:
        assert sources.read("sec", (key, "other"), 60, lambda: "ok")[0] == "ok"


@pytest.mark.parametrize("url", [
    BASE.replace("12345/", "12346/") + "report.htm", BASE + "../report.htm", BASE + "x.htm?q=1",
    BASE.replace("www.sec.gov", "www.sec.gov.invalid") + "x.htm", BASE + "%2freport.htm",
    BASE.replace("26000010", "26000011") + "x.htm", BASE + "xslF345X06/abc.htm",
])
def test_wrong_issuer_accession_and_non_archive_targets_are_never_requested(session, url):
    doc = {**_index(), "url": url}
    assert filings.enrich_filings(_batch(), "USStock", [doc], ISSUER, TODAY) == [doc]
    session.get.assert_not_called()


def test_archive_registry_keeps_latest_dozen_and_finds_material_reports(monkeypatch):
    monkeypatch.setattr(us_research, "_sec_ticker_map", lambda **kwargs: {"ISS": {"cik": 12345}})
    forms = ["4"] * 12 + ["8-K", "8-K", "10-Q", "10-K"]
    recent = {"form": forms, "filingDate": ["2026-03-01"] * 16,
              "primaryDocument": ["form4.xml"] * 12 + ["report.htm"] * 4,
              "accessionNumber": [f"0000999999-26-{i:06}" for i in range(16)]}
    raw = {"cik": "0000012345", "filings": {"recent": recent}}
    monkeypatch.setattr(us_research, "_request_json", lambda *args, **kwargs: raw)
    assert len(us_research.fetch_sec_research("ISS")["sec_filings"]) == 12
    extended = us_research.fetch_sec_research("ISS", include_reports=True)
    assert [row["form"] for row in extended["sec_filings"]] == ["4"] * 12 + ["8-K", "10-Q"]
    raw["cik"] = "999999"
    assert not us_research.fetch_sec_research("ISS", include_reports=True)


@pytest.mark.parametrize("form,section", [
    ("8-K", "Item 1.01 Material Agreement"), ("6-K", "Explanatory Note"),
    ("10-Q", "ITEM 2. MANAGEMENT'S DISCUSSION AND ANALYSIS"),
    ("10-K", "Item 7. Management’s Discussion and Analysis"),
    ("20-F", "Item 5 Operating and Financial Review"),
])
def test_issuer_excerpt_skips_hidden_facts_and_table_of_contents(session, form, section):
    content = f"""<html><head><meta charset="utf-8"></head><body>
        <ix:header>HIDDEN</ix:header><p style="display: none;">HIDDEN</p>
        <ix:nonnumeric name="dei:EntityCentralIndexKey">0000012345</ix:nonnumeric>
        <p>Item 2 Management's Discussion and Analysis 36 Item 3 Table of Contents</p>
        <p>{section}</p><script>HIDDEN</script><p>{SECTEXT}</p><p>SIGNATURES</p></body></html>"""
    session.get.return_value = _response(content)
    batch, original = _batch(), _index(form)
    result, = filings.enrich_filings(batch, "USStock", [original], ISSUER, TODAY)
    assert result["evidence_depth"] == "document_excerpt"
    assert result["event_id"] == original["event_id"] and result["revision"] != original["revision"]
    assert "summary" not in original
    assert SECTEXT in result["summary"] and "HIDDEN" not in result["summary"]
    assert "Table of Contents" not in result["summary"]
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert batch.provenance["excerpt_0"]["provider"] == "sec"


def test_form4_uses_original_xml_and_checks_issuer_and_dates(session):
    doc = _index("4", "xslF345X06/ownership.xml")
    trade = """<nonDerivativeTransaction>
         <securityTitle><value>Common Stock</value></securityTitle>
         <transactionDate><value>2026-03-30</value></transactionDate>
         <transactionCoding><transactionCode>F</transactionCode></transactionCoding>
         <transactionAmounts><transactionShares><value>30</value></transactionShares>
         <transactionPricePerShare><value>0</value></transactionPricePerShare>
         <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
         </transactionAmounts></nonDerivativeTransaction>"""
    content = f"""<ownershipDocument><documentType>4</documentType><issuer><issuerCik>12345</issuerCik></issuer>
        <nonDerivativeTable>{trade}{trade.replace('2026-03-30', '2026-04-02')}</nonDerivativeTable></ownershipDocument>"""
    session.get.return_value = _response(content)
    result, = filings.enrich_filings(_batch(), "USStock", [doc], ISSUER, TODAY)
    assert session.get.call_args.args[0] == BASE + "ownership.xml"
    assert result["transactions"] == [{"date": "2026-03-30", "code": "F", "side": "D", "shares": "30",
                                       "kind": "nonDerivative", "security": "Common Stock", "price": "0"}]
    session.get.return_value = _response(content.replace("12345", "12346"))
    assert filings.enrich_filings(_batch(), "USStock", [doc], ISSUER, TODAY) == [doc]


@pytest.mark.parametrize("failure", ["redirect", "timeout", "oversize", "wrong_cik", "contents_only"])
def test_unusable_body_keeps_index_and_does_not_disable_sec(session, monkeypatch, failure):
    doc = _index()
    text = f"<ix:nonnumeric name='dei:EntityCentralIndexKey'>12345</ix:nonnumeric>Item 1.01 {SECTEXT}"
    if failure == "wrong_cik":
        text = text.replace("12345", "54321")
    if failure == "oversize":
        monkeypatch.setattr(filings, "_MAX_BYTES", 60)
    if failure == "timeout":
        session.get.side_effect = requests.Timeout()
    if failure == "contents_only":
        doc = _index("10-Q")
        text = "Item 2 Management's Discussion and Analysis 36 Item 3 " + SECTEXT
    session.get.return_value = _response(text, 302 if failure == "redirect" else 200)
    batch = _batch()
    assert filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY) == [doc]
    assert "excerpt_0" in batch.gaps
    assert batch.sources.read("sec", "next", 60, lambda: "ok")[0] == "ok"


def test_hk_fallback_validates_counter_date_and_download_host(session, monkeypatch):
    monkeypatch.setattr(asset_events, "fetch_disclosures", lambda *_args: [])
    prefix = 'callback({"stockInfo":[{"code":"00700","stockId":71},{"code":"07000","stockId":90}]});'
    item = {"STOCK_CODE": "00700<br/>80700", "DATE_TIME": "31/03/2026 16:00", "FILE_LINK": HK_PATH,
            "TITLE": "Announcement of annual results"}
    rows = [item, {**item, "FILE_LINK": "/foreign.pdf"}, {**item, "STOCK_CODE": "07000"},
            {**item, "DATE_TIME": "03/04/2026 09:12"}]
    session.get.side_effect = [_response(prefix), _response(json.dumps({"result": json.dumps(rows)})), _response("pdf")]
    batch = _batch("00700.HK")
    documents = filings.fetch_hk_documents(batch, TODAY, ZONE)
    assert len(documents) == 1 and documents[0]["source"] == "HKEX"
    assert documents[0]["datetime"] == "2026-03-31T08:00:00Z"
    assert session.get.call_args.kwargs["params"]["stockId"] == "71"
    monkeypatch.setattr("pypdf.PdfReader", lambda _: SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: SECTEXT)]))
    enriched, = filings.enrich_filings(batch, "HKStock", documents, {}, TODAY)
    assert enriched["summary"] == SECTEXT and enriched["excerpt_pages"] == 1
    assert enriched["event_id"] == documents[0]["event_id"]
    assert session.get.call_args.args[0] == "https://www1.hkexnews.hk" + HK_PATH
    with pytest.raises(ValueError):
        asset_events.read_disclosure({"source": "HKEX", "url": "https://www1.hkexnews.hk.invalid" + HK_PATH})


def test_hk_disclosures_reuse_cninfo_and_prioritize_material_documents(session, monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "cninfo,cninfo_pdf")
    rows = [{"headline": title, "url": f"https://static.cninfo.com.cn/finalpage/2026-03-31/{i}.PDF",
             "datetime": "2026-03-31T08:00:00Z", "source": "CNINFO"}
            for i, title in enumerate(["Monthly Return", "Meeting", "Annual results"])]
    monkeypatch.setattr(asset_events, "fetch_disclosures", lambda *_args: rows)
    batch = _batch("00700.HK")
    documents = filings.fetch_hk_documents(batch, TODAY, ZONE)
    session.get.assert_not_called()
    session.get.side_effect = requests.Timeout()
    assert filings.enrich_filings(batch, "HKStock", documents, {}, TODAY) == documents
    assert session.get.call_count == 2
    assert session.get.call_args_list[0].args[0] == rows[2]["url"]


def test_hk_merges_mirror_with_material_announcements_and_one_prior_result(session, monkeypatch):
    mirror = [{"headline": "翌日披露报表", "source": "CNINFO", "datetime": "2026-03-31T08:17:00Z",
               "url": "https://static.cninfo.com.cn/finalpage/2026-03-31/1.PDF"},
              {"headline": "Company Update", "source": "CNINFO", "datetime": "2026-03-25T08:00:00Z",
               "url": "https://static.cninfo.com.cn/finalpage/2026-03-25/2.PDF"}]
    monkeypatch.setattr(asset_events, "fetch_disclosures", lambda *_args: mirror)
    prefix = 'callback({"stockInfo":[{"code":"00700","stockId":71}]});'

    def notice(i, day, title):
        return {"STOCK_CODE": "00700", "DATE_TIME": day + " 16:00", "TITLE": title,
                "FILE_LINK": HK_PATH.replace("0028.pdf", f"{i:04}.pdf")}

    rows = [notice(i, f"{31-i}/03/2026", "Next Day Disclosure Return") for i in range(12)]
    rows += [notice(15, "18/03/2026", "CONNECTED TRANSACTIONS - FINANCIAL ASSISTANCE"),
             notice(16, "17/03/2026", "INSIDE INFORMATION - DISCLOSEABLE TRANSACTION")]
    releases = [notice(18, "16/03/2026", "POLL RESULTS OF THE ANNUAL GENERAL MEETING"),
                notice(19, "14/03/2026", "Notice of board meeting on annual results"),
                notice(20, "20/01/2026", "Interim results announcement"),
                notice(21, "02/01/2026", "Annual results"),
                notice(22, "02/05/2026", "Annual results")]
    session.get.side_effect = [
        _response(prefix), _response(json.dumps({"result": rows})), _response(json.dumps({"result": releases})),
    ]
    batch = _batch("00700.HK")
    documents = filings.fetch_hk_documents(batch, TODAY, ZONE)
    assert session.get.call_args.kwargs["params"]["title"] == "RESULTS"
    assert len(documents) == 8
    assert [row["headline"] for row in documents[:4]] == [
        rows[-1]["TITLE"], releases[2]["TITLE"], rows[-2]["TITLE"], "Company Update",
    ]
    assert sum(row["datetime"][:10] == "2026-03-31" for row in documents) == 1
    assert all(row["event_id"] and row["revision"] for row in documents)
    assert filings.fetch_hk_documents(batch, TODAY, ZONE) == documents
    assert session.get.call_count == 3
    session.get.side_effect = requests.Timeout()
    assert filings.enrich_filings(batch, "HKStock", documents, {}, TODAY) == documents
    latest_return = next(d for d in documents if d["headline"] == "Next Day Disclosure Return")
    assert [call.args[0] for call in session.get.call_args_list[3:]] == [
        row["url"] for row in [*documents[:2], latest_return]
    ]


def test_hk_mirror_matching_keeps_distinct_same_day_transactions_and_combined_results():
    official = {"source": "HKEX", "datetime": "2026-03-31T08:00:00Z"}
    mirror = {"source": "CNINFO", "datetime": "2026-03-31T08:17:00Z"}
    rows = [
        {**mirror, "headline": "公告 - 董事会"},
        {**official, "headline": "Announcement - Board Meeting"},
        {**mirror, "headline": "内幕消息：成功竞投目标公司35.4331%的股权"},
        {**official, "headline": "INSIDE INFORMATION - SUCCESSFUL BID FOR 35.4331% EQUITY INTEREST"},
        {**mirror, "headline": "内幕消息：成功竞投目标公司35.4332%的股权"},
        {**mirror, "headline": "出售目标公司35.4331%的股权"},
        {**official, "headline": "ANNOUNCEMENT OF THE RESULTS FOR THE THREE AND NINE MONTHS ENDED 30 SEPTEMBER"},
        {**official, "headline": "CONNECTED TRANSACTIONS - FINANCIAL ASSISTANCE TO CONNECTED PERSONS"},
        {**mirror, "headline": "关连交易 - 向关连人士提供财务资助"},
    ]
    assert filings._select_notices(rows, ZONE) == [rows[i] for i in (3, 6, 4, 5, 7, 1)]


def test_hkex_failure_preserves_existing_disclosures(session, monkeypatch):
    row = {"headline": "中期業績公告", "source": "CNINFO", "datetime": "2026-03-31T08:17:00Z",
           "url": "https://static.cninfo.com.cn/finalpage/2026-03-31/1.PDF"}
    monkeypatch.setattr(asset_events, "fetch_disclosures", lambda *_args: [row])
    session.get.side_effect = requests.Timeout()
    batch = _batch("00700.HK")
    result, = filings.fetch_hk_documents(batch, TODAY, ZONE)
    assert result["url"] == row["url"]
    assert batch.provenance["disclosures"]["status"] == "available"


def test_disclosure_web_reads_reuse_exact_host_filters_and_byte_cap():
    assert asset_events.is_disclosure_url("https://www1.hkexnews.hk" + HK_PATH)
    assert asset_events.is_disclosure_url("https://static.cninfo.com.cn/finalpage/2026-03-31/1.PDF")
    for value in (None, "https://www1.hkexnews.hk.evil" + HK_PATH,
                  "https://www1.hkexnews.hk" + HK_PATH + "?other.pdf",
                  "https://static.cninfo.com.cn/finalpage/2026-03-31/../1.PDF"):
        assert not asset_events.is_disclosure_url(value)
    with pytest.raises(ValueError, match="size"):
        asset_events.extract_disclosure_text(b"x" * 5_000_001)
    with pytest.raises(TimeoutError):
        asset_events.extract_disclosure_text(b"pdf", timeout=0)


@pytest.mark.parametrize("ordering", ["CNS1", "GB1"])
def test_pdf_glyphs_recovered_only_from_trusted_local_maps(monkeypatch, tmp_path, ordering):
    from app.research import disclosure_pdf

    class Font(dict):
        def get_object(self):
            return self

    class Page(dict):
        def extract_text(self):
            assert b"<0001> <4e00>" in font["/ToUnicode"].get_data()
            return SECTEXT

    table = tmp_path / "cidToUnicode"
    monkeypatch.setitem(disclosure_pdf._TABLES, ordering, table)
    desc = Font({"/CIDSystemInfo": {"/Registry": "Adobe", "/Ordering": ordering}})
    font = Font({"/Encoding": "/Identity-H", "/DescendantFonts": [desc]})
    page = Page({"/Resources": {"/Font": {"/A": font}}})
    pages = [page]
    monkeypatch.setattr("pypdf.PdfReader", lambda _: SimpleNamespace(pages=pages))
    disclosure_pdf._unicode_map.cache_clear()
    try:
        with pytest.raises(ValueError, match="encoding"):
            asset_events.extract_disclosure_text(b"pdf")
        pages.insert(0, SimpleNamespace(extract_text=lambda: SECTEXT))
        assert asset_events.extract_disclosure_text(b"pdf") == SECTEXT
        table.write_text("0000\n4e00\n", encoding="ascii")
        disclosure_pdf._unicode_map.cache_clear()
        pages.pop(0)
        assert asset_events.extract_disclosure_text(b"pdf") == SECTEXT
        original = font["/ToUnicode"]
        assert disclosure_pdf.prepare_page(page)
        assert font["/ToUnicode"] is original
    finally:
        disclosure_pdf._unicode_map.cache_clear()


def test_pdf_stream_and_parser_stop_at_deadline(session, monkeypatch):
    response = _response("pdf")
    session.get.return_value = response
    row = {"source": "HKEX", "url": "https://www1.hkexnews.hk" + HK_PATH}
    now = [100]
    monkeypatch.setattr(asset_events, "monotonic", lambda: now[0])

    def slow_page():
        now[0] += 26
        return SECTEXT

    pages = [SimpleNamespace(extract_text=slow_page), SimpleNamespace(extract_text=pytest.fail)]
    monkeypatch.setattr("pypdf.PdfReader", lambda _: SimpleNamespace(pages=pages))
    with pytest.raises(TimeoutError, match="parsing"):
        asset_events.read_disclosure(row, http=session, timeout=25)
    response.iter_content.assert_called_once_with(8192)
    assert session.get.call_args.kwargs["timeout"] == 5

    def stalled_response(_chunk_size):
        now[0] += 26
        yield b"%PDF"
        pytest.fail("download continued after the deadline")

    response.iter_content.side_effect = stalled_response
    with pytest.raises(TimeoutError, match="download"):
        asset_events.read_disclosure(row, http=session, timeout=25)


def test_hkex_pdf_uses_separate_key_and_skips_late_second_download(session, monkeypatch):
    rows = [{"event_id": str(i), "source": "HKEX", "url": "https://www1.hkexnews.hk" + HK_PATH}
            for i in range(2)]
    now = [100]
    monkeypatch.setattr(filings, "monotonic", lambda: now[0])
    keys = []

    def delayed(source, key, ttl, read):
        keys.append((source, key))
        now[0] += 24
        return {"summary": SECTEXT}, {"status": "available"}

    batch = _batch("00700.HK")
    monkeypatch.setattr(batch.sources, "read", delayed)
    output = filings.enrich_filings(batch, "HKStock", rows, {}, TODAY)
    assert keys == [("hkex", ("hkex_pdf", "0"))]
    assert output[0]["summary"] == SECTEXT and output[1] == rows[1]
    assert batch.provenance["excerpt_1"]["status"] == "timeout"



def test_bad_pdf_keeps_index_and_does_not_gate_other_hkex_requests(session, monkeypatch):
    from pypdf.errors import PdfReadError

    def invalid(*args, **kwargs):
        raise PdfReadError("Unreadable PDF")

    monkeypatch.setattr(asset_events, "read_disclosure", invalid)
    row = {"source": "HKEX", "url": "https://www1.hkexnews.hk" + HK_PATH, "event_id": "example"}
    batch = _batch("00700.HK")
    assert filings.enrich_filings(batch, "HKStock", [row], {}, TODAY) == [row]
    assert "excerpt_0" in batch.gaps
    assert batch.sources.read("hkex", "directory", 60, lambda: "ok")[0] == "ok"


def test_research_sources_gate_documents_and_cache_is_bound_to_revision(session, monkeypatch):
    text = f"<p>Item 1.01 {SECTEXT}</p>"
    session.get.return_value = _response(text)
    batch, doc = _batch(), _index()
    monkeypatch.setenv("RESEARCH_SOURCES", "hkex")
    assert filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY) == [doc]
    session.get.assert_not_called()
    monkeypatch.setenv("RESEARCH_SOURCES", "sec")
    first = filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY)
    assert first[0]["summary"].endswith(SECTEXT)
    assert filings.enrich_filings(batch, "USStock", [doc], ISSUER, TODAY) == first
    assert session.get.call_count == 1
    filings.enrich_filings(batch, "USStock", [{**doc, "revision": "v2"}], ISSUER, TODAY)
    assert session.get.call_count == 2
