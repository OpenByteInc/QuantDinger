"""Offline first-party issuer event tests."""
from datetime import date
from unittest.mock import MagicMock

import pytest

from app.data_providers import us_research
from app.research import capital_events as capital, equity_collector, filing_text


DAY = date(2026, 4, 10)
SEC = "https://www.sec.gov/Archives/edgar/data/12345/000099999926000010/report.htm"
HK = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0410/2026041000001.pdf"


def _filing(form="8-K", **extra):
    return {"form": form, "url": SEC, "source": "sec_edgar", "filing_date": "2026-04-10", **extra}


def _notice(title, summary=""):
    return {"headline": title, "source": "HKEX", "datetime": "2026-04-09T16:01:00Z", "url": HK, "summary": summary}


def _trade(code, footnote=""):
    return f"""<nonDerivativeTransaction>
    <transactionDate><value>2026-04-07</value></transactionDate>
    <transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares><value>100</value>{footnote}</transactionShares>
    <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
    </transactionAmounts></nonDerivativeTransaction>"""


def test_plan_is_not_attributed_to_unrelated_transactions():
    content = f"""<ownershipDocument><documentType>4</documentType>
    <issuer><issuerCik>12345</issuerCik></issuer><aff10b5One>true</aff10b5One>
    <reportingOwner>
    <reportingOwnerId><rptOwnerName>Person A</rptOwnerName></reportingOwnerId>
    <reportingOwnerAddress><rptOwnerStreet1>not_relevant</rptOwnerStreet1></reportingOwnerAddress>
    <reportingOwnerRelationship><isOfficer>1</isOfficer><officerTitle>CFO</officerTitle></reportingOwnerRelationship>
    </reportingOwner><nonDerivativeTable>{_trade("F")}{_trade("S", '<footnoteId id="F1"/>')}</nonDerivativeTable>
    <footnotes><footnote id="F1">Sold pursuant to a Rule 10b5-1 trading plan adopted in March.</footnote></footnotes>
    </ownershipDocument>"""
    detail = filing_text._transactions(content.encode(), "0000012345", DAY, "4")
    row, = capital.capital_events({"sec_filings": [_filing("4", **detail)]})
    assert row["reporting_owners"] == [{"roles": ["isOfficer"], "title": "CFO", "name": "Person A"}]
    assert row["filing_mentions_10b5_1_plan"] and "not_relevant" not in str(row)
    assert "Person A · CFO" in row["excerpt"] and "S · 100 · 10b5-1" in row["excerpt"]
    withholding, sale = row["transactions"]
    assert withholding["action"] == "exercise_price_or_tax_withholding" and "plan_10b5_1" not in withholding
    assert sale["action"] == "sale" and sale["plan_10b5_1"]
    assert row["date"] == "2026-04-10" and sale["date"] == "2026-04-07"


def test_form4_index_alone_and_144_do_not_establish_transactions():
    assert not capital.capital_events({"sec_filings": [_filing("4"), _filing("144")]})
    amendment = _filing("4/A", transactions=[{"code": c} for c in "AMPG"])
    row, = capital.capital_events({"sec_filings": [amendment]})
    assert row["status"] == "amendment"
    assert [x["action"] for x in row["transactions"]] == [
        "grant_or_award", "exercise_or_conversion", "purchase", "gift"
    ]


def test_research_registry_keeps_targeted_items_and_selects_each_document_once(monkeypatch):
    recent = {"form": ["8-K"] * 16, "items": ["2.02"] * 12 + ["3.02, 5.02", "5.02", "1.01", "1.01"],
              "filingDate": ["2026-03-15"] * 12 + ["2025-06-30"] * 4, "primaryDocument": ["report.htm"] * 16,
              "accessionNumber": [f"0000999999-26-{i:06}" for i in range(16)]}
    monkeypatch.setattr(us_research, "_sec_ticker_map", lambda **_: {"ISS": {"cik": 12345}})
    monkeypatch.setattr(us_research, "_request_json", lambda *a, **kw: {"cik": 12345, "filings": {"recent": recent}})
    plain = us_research.fetch_sec_research("ISS")["sec_filings"]
    assert len(plain) == 12 and all("items" not in d for d in plain)
    data = us_research.fetch_sec_research("ISS", include_reports=True)
    assert len(data["sec_filings"]) == 14
    selected = filing_text._candidates("USStock", data["sec_filings"], data["identity"], DAY)
    assert [i for i, _ in selected] == [0, 12, 13]


def test_issuer_actions_beyond_excerpt_and_restricted_officer_item():
    content = ("Item 3.02 The Company issued 120,000 shares of its common stock. "
               "The company announced a new share repurchase program of up to $20 million. "
               + "Disclosure. " * 300 + "During 2025, we repurchased 3 million shares. "
               "Item 5.02 Departure of Directors or Certain Officers; Election of Directors; Appointment of "
               "Certain Officers; Compensatory Arrangements of Certain Officers. ")
    for body, expected in (("Bonus for the Chief Financial Officer.", False),
                           ("The board appointed Ms. X as the new Chief Financial Officer.", True)):
        doc = filing_text._narrative((content + body).encode(), "0000012345", "8-K")
        assert "3 million" not in doc["summary"]
        rows = capital.capital_events({"sec_filings": [_filing(**doc)]})
        assert {r["status"] for r in rows if r["kind"] == "buyback"} == {"program", "executed"}
        assert any(r["kind"] == "issuance" and "120,000" in r["excerpt"] for r in rows)
        assert any(r["kind"] == "executive_change" for r in rows) is expected
    assert not capital.capital_passages("We may repurchase shares. Debt securities were issued.", "10-K")


def test_equity_sale_requires_numeric_shares_and_filing_item():
    entry = "The company completed the sale of 312,500 shares of common stock."
    assert not capital.capital_passages(entry, "8-K")
    sale, = capital.capital_passages("Item 3.02 Unregistered Sales. See Item 1.01 above. " + entry, "8-K")
    assert sale["status"] == "unregistered_sale"
    issue, = capital.capital_passages("The Company issued a total of 3,200 shares of its common stock.", "8-K")
    assert issue["status"] == "issued" and issue["excerpt"].startswith("The Company")
    assert not capital.capital_passages("Item 3.02 The company issued a press release.", "8-K")


def test_hk_daily_return_only_real_movements_not_template_or_cancellations():
    notice = _notice("Next Day Disclosure Return", "Notes: In the case of a share repurchase or redemption")
    assert not capital.capital_events({"hkex_announcements": [notice]})
    notice["summary"] = "Cancellation of shares previously repurchased / redeemed -54,000 -- -54,000 New"
    cancellation, = capital.capital_events({"hkex_announcements": [notice]})
    assert cancellation["status"] == "cancellation_of_previously_acquired_shares"
    notice["summary"] = ("Repurchase of shares (shares held as treasury shares) "
                         "Date of changes 9 April 2026 -12,100 0.002 % 12,100 HKD 20.98")
    row, = capital.capital_events({"hkex_announcements": [notice]})
    assert row["date"] == "2026-04-10" and row["source_url"] == HK
    assert row["event_date"] == "2026-04-09"
    assert row["shares"] == "12100" and row["price_per_share"] == "20.98" and row["currency"] == "HKD"
    assert row["status"] == "executed" and row["scope"] == "selected_movement_not_total"
    notice["summary"] = notice["summary"].replace("9 April", "11 April")
    assert not capital.capital_events({"hkex_announcements": [notice]})
    docs = [_notice("Interim results"), _notice("Annual report"), notice, _notice("Next Day Disclosure Return")]
    assert [i for i, _ in filing_text._candidates("HKStock", docs, {}, DAY)] == [0, 1, 2]


@pytest.mark.parametrize("title, kind, status", [
    ("Proposed placing of new shares under general mandate", "issuance", "proposed_or_mandate"),
    ("Termination of subscription for shares", "issuance", "terminated_or_lapsed"),
    ("完成配售新股份", "issuance", "completed"),
    ("委任執行董事", "executive_change", "disclosed"),
    ("Resignation of Chief Executive Officer", "executive_change", "disclosed"),
    ("Increase in shareholding by an executive director", "insider_trade", "interest_change"),
    ("建議回購股份", "buyback", "proposed_or_mandate"),
])
def test_hk_title_is_not_an_execution(title, kind, status):
    row, = capital.capital_events({"hkex_announcements": [_notice(title)]})
    assert (row["kind"], row["status"], row["basis"]) == (kind, status, "filing_title")


def _di_row(code, reason, stamp="09/04/2026"):
    return f"""<tr><td>DA20260409E00111</td><td>Issuer</td><td>{code}</td><td>Ordinary</td>
        <td>Director</td><td>{stamp}</td><td><span>{reason}</span>(L)</td><td>1,100(L)</td>
        <td>HKD 15</td><td>Previous</td><td>Current</td></tr>"""


def test_hk_director_notices_are_shared_but_separated_by_code_and_event_date(monkeypatch):
    page = ("<table>" + _di_row("00001", "1101") + _di_row("00002", "1201") + _di_row("00002", "1711")
            + _di_row("00001", "1201", "11/04/2026") + "</table>").encode()
    assert not capital._di_rows(b"<html>unavailable</html>", DAY)
    requests = MagicMock(side_effect=lambda day: capital._di_rows(page, day))
    monkeypatch.setattr(capital, "_di_fetch", requests)
    monkeypatch.setenv("RESEARCH_SOURCES", "hkex")
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    sources = equity_collector.Sources()
    for symbol, expected in (("00001.HK", ["purchase"]), ("00002.HK", ["sale", "interest_notice"])):
        notices = capital.collect_director_interests(equity_collector._Batch(symbol, sources), DAY)
        rows = [x for x in capital.capital_events({"director_interests": notices}) if x["date"] == "2026-04-10"]
        assert [r["status"] for r in rows] == expected
        assert rows[0]["event_date"] == "2026-04-09" and rows[0]["source_url"].endswith("DSM20260410C2.htm")
    assert requests.call_count == 2 and "hkex_di" in sources.calls and "hkex" not in sources.calls
    monkeypatch.setenv("RESEARCH_SOURCES", "")
    assert not capital.collect_director_interests(equity_collector._Batch("00001.HK", sources), DAY)
    assert requests.call_count == 2
