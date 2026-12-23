"""No network calls in statement comparison tests."""

from datetime import date
from types import SimpleNamespace

import pytest

from app.data_providers.company_research import sec_financials
from app.research import financial_periods as periods


TODAY = date(2026, 4, 10)


def _sec(facts):
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"cik": 1, "facts": facts})

    result = sec_financials("1", TODAY, http_get=fetch)
    assert calls == ["https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json"]
    assert periods.collect_periods(None, "USStock", TODAY, result) == result.get("periods", [])
    return result


def test_sec_uses_the_latest_comparatives_and_keeps_periods_distinct():
    annual = dict(start="2025-01-01", end="2025-12-31", form="10-K", filed="2026-02-01", accn="0000000001-26-000001")
    prior = dict(annual, start="2024-01-01", end="2024-12-31")
    q3 = dict(start="2025-07-01", end="2025-09-30", form="10-Q", filed="2025-10-18", accn="0000000001-25-000002")
    prior_q3 = dict(q3, start="2024-07-01", end="2024-09-30")
    original = dict(prior_q3, filed="2024-10-09", accn="0000000001-24-000002")
    amended = dict(annual, filed="2026-04-11", form="10-K/A", accn="0000000001-26-000002")
    payload = _sec({"us-gaap": {
        "Revenues": {"units": {"USD": [
            dict(annual, val=1200), dict(prior, val=1000), dict(amended, val=2),
            dict(q3, val=300), dict(prior_q3, val=250), dict(original, val=180),
            dict(q3, start="2025-01-01", val=850),
        ]}},
        "NetIncomeLoss": {"units": {"USD": [
            dict(annual, val=120), dict(prior, val=125), dict(q3, val=30), dict(prior_q3, val=-5),
        ]}},
    }})
    assert [row["value"] for row in payload["points"]] == [1000, 1200]
    assert payload["latest_quarter"]["income_statement"]["total_revenue"] == 300
    latest, quarter, older, prior_q = payload["periods"]
    assert latest["period_type"] == "annual" and latest["prior_year_end"] == older["period_end"]
    assert latest["revenue_yoy_pct"] == 20
    assert latest["net_income_yoy_pct"] == -4 and latest["net_margin_change_pp"] == -2.5
    assert latest["source_url"].endswith("/1/000000000126000001/")
    assert quarter["period_type"] == "quarterly"
    assert prior_q["total_revenue"] == quarter["prior_total_revenue"] == 250
    assert quarter["net_income_change"] == 35 and "net_income_yoy_pct" not in quarter
    assert quarter["net_margin_change_pp"] == 12


def test_sec_preserves_half_year_and_never_mixes_local_and_translated_amounts():
    half = dict(start="2025-01-01", end="2025-06-30", form="6-K", filed="2025-08-15", accn="0000000001-25-000003")
    previous = dict(half, start="2024-01-01", end="2024-06-30")
    payload = _sec({"ifrs-full": {
        "Revenue": {"units": {"CNY": [dict(half, val=100), dict(previous, val=80)],
                              "USD": [dict(half, val=15)]}},
        "ProfitLoss": {"units": {"CNY": [dict(half, val=10), dict(previous, val=6)]}},
    }})
    assert "latest_quarter" not in payload
    row, prior = payload["periods"]
    assert row["period_type"] == "interim" and row["currency"] == prior["currency"] == "CNY"
    assert row["net_margin_pct"] == 10 and row["revenue_yoy_pct"] == 25


def test_sec_amendment_does_not_borrow_missing_statement_values():
    current = dict(start="2025-07-01", end="2025-09-30", form="10-Q", filed="2025-10-18", accn="0000000001-25-000001")
    before = dict(current, start="2024-07-01", end="2024-09-30")
    amended = dict(current, form="10-Q/A", filed="2025-12-03", accn="0000000001-25-000002")
    report = _sec({"us-gaap": {
        "Revenues": {"units": {"USD": [dict(current, val=300), dict(before, val=270), dict(amended, val=301)]}},
        "NetIncomeLoss": {"units": {"USD": [dict(current, val=30)]}},
    }})
    row, = report["periods"]
    assert row["total_revenue"] == 301
    assert "net_income" not in row and "revenue_yoy_pct" not in row


@pytest.mark.parametrize("previous_end,adjacent", [("2025-06-30", True), ("2025-06-27", False)])
def test_sec_requires_contiguous_quarters_and_separates_change_from_prior_year(previous_end, adjacent):
    q3 = dict(start="2025-07-01", end="2025-09-30", form="10-Q", filed="2025-10-18", accn="0000000001-25-000003")
    q2 = dict(q3, start="2025-04-01", end=previous_end, filed="2025-07-15", accn="0000000001-25-000002")
    prior = dict(q3, start="2024-07-01", end="2024-09-30")
    report = _sec({"us-gaap": {
        "Revenues": {"units": {"USD": [dict(q3, val=120), dict(q2, val=100), dict(prior, val=80)]}},
        "NetIncomeLoss": {"units": {"USD": [dict(q3, val=12), dict(q2, val=15), dict(prior, val=6)]}},
    }})
    row = report["periods"][0]
    assert row["revenue_yoy_pct"] == 50 and row["net_income_yoy_pct"] == 100
    assert row["net_margin_change_pp"] == 2.5 and row["prior_year_end"] == "2024-09-30"
    if adjacent:
        assert row["prior_quarter_end"] == previous_end and row["prior_quarter_total_revenue"] == 100
        assert row["revenue_qoq_pct"] == 20 and row["net_income_qoq_pct"] == -20
        assert row["net_margin_qoq_change_pp"] == -5
    else:
        assert "revenue_qoq_pct" not in row and "prior_quarter_end" not in row


def _series(name, *values, ticker="0012.HK", currency="HKD", period="12M"):
    return {
        "meta": {"symbol": [ticker], "type": [name]},
        name: [{"asOfDate": end, "periodType": period, "currencyCode": currency,
                "reportedValue": {"raw": value}} for end, value in values],
    }


def test_hk_fetches_once_and_preserves_currency_precision_and_report_type(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        results = [
            _series("annualOperatingRevenue", ("2024-12-31", 400), ("2025-12-31", 480), currency="CNY"),
            _series("annualNetIncome", ("2024-12-31", 40), ("2025-12-31", 36), currency="CNY"),
            _series("quarterlyOperatingRevenue", ("2025-06-30", 250), period="6M", currency="CNY"),
        ]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"timeseries": {"result": results}})

    def fetch(name, provider, fn, ttl):
        assert (name, provider, ttl) == ("financial_periods", "yahoo", 21600)
        return fn()

    original = periods._hk_periods
    monkeypatch.setattr(periods, "_hk_periods", lambda code, today: original(code, today, http_get=get))
    batch = SimpleNamespace(symbol="00012.HK", fetch=fetch)
    latest, half, prior = periods.collect_periods(batch, "HKStock", TODAY)
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url.endswith("/0012.HK") and kwargs["allow_redirects"] is False
    assert kwargs["params"]["symbol"] == "0012.HK"
    assert latest["period_type"] == "annual" and latest["currency"] == "CNY"
    assert latest["revenue_basis"] == "OperatingRevenue" and latest["net_margin_change_pp"] == -2.5
    assert latest["prior_year_end"] == prior["period_end"] and latest["revenue_yoy_pct"] == 20
    assert half["period_type"] == "interim" and "filed" not in half and "net_margin_pct" not in half


@pytest.mark.parametrize("currency,tag", [("HKD", "TotalRevenue"), ("CNY", "OperatingRevenue")])
def test_hk_does_not_infer_growth_across_currency_or_revenue_concept(currency, tag):
    rows = periods._yahoo_rows([
        _series("annualOperatingRevenue", ("2024-12-31", 500)),
        _series("annual" + tag, ("2025-12-31", 650), currency=currency),
    ], "0012.HK", TODAY)
    assert len(rows) == 2 and "revenue_yoy_pct" not in rows[0]


def test_hk_quarterly_changes_skip_missing_quarters_and_same_date_full_year_totals():
    rows = periods._yahoo_rows([
        _series("quarterlyOperatingRevenue", ("2026-03-31", 120), ("2025-12-31", 100),
                ("2025-06-30", 80), ("2025-03-31", 60), period="3M"),
        _series("annualOperatingRevenue", ("2025-12-31", 360)),
    ], "0012.HK", TODAY)
    assert rows[0]["prior_quarter_end"] == "2025-12-31" and rows[0]["revenue_qoq_pct"] == 20
    assert rows[0]["prior_year_end"] == "2025-03-31" and rows[0]["revenue_yoy_pct"] == 100
    assert all("revenue_qoq_pct" not in row for row in rows if row["period_end"] == "2025-12-31")


def test_hk_rejects_wrong_identity_future_rows_conflicts_and_invalid_units():
    rows = periods._yahoo_rows([
        _series("annualNetIncome", ("2025-12-31", 50), ticker="0013.HK"),
        _series("annualTotalRevenue", ("2026-06-30", 501), ("2025-12-31", 650), ("2025-12-31", 655)),
        _series("annualNetIncome", ("2024-12-31", 50), currency=""),
        _series("quarterlyTotalRevenue", ("2025-03-31", "nan"), ("2025-06-30", None), period="3M"),
        _series("annualTotalRevenue", ("2024-06-30", 250), period="6M"),
        _series("annualOperatingRevenue", ("2025-09-30", 120), period="9M"),
    ], "0012.HK", TODAY)
    assert rows == []
    assert periods._hk_periods("FOO", TODAY, http_get=pytest.fail) == []
    assert periods.collect_periods(None, "CNStock", TODAY) == []
