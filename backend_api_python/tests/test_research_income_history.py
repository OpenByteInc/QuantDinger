"""Offline checks of statement units, cumulative periods and trailing arithmetic."""

from datetime import date
from types import SimpleNamespace

import pytest

from app.data_providers.company_research import sec_financials
from app.research import financial_periods as periods


TODAY = date(2026, 12, 20)
SYMBOL = "01234.HK"


def _statement(start, end, kind, revenue, profit, owners, *, unit="人民币", standard="IFRS"):
    common = {"SECUCODE": SYMBOL, "START_DATE": start, "REPORT_DATE": end, "FISCAL_YEAR": "12-31"}
    meta = {**common, "REPORT_TYPE": kind, "CURRENCY": unit, "ACCOUNT_STANDARD": standard}
    code = {"一季报": "003", "中报": "002", "三季报": "004", "年报": "001"}[kind]
    items = [
        {**common, "DATE_TYPE_CODE": code, "STD_ITEM_NAME": name, "STD_ITEM_CODE": item, "AMOUNT": value}
        for name, item, value in (("营运收入", "004001999", revenue), ("除税后溢利", "004012999", profit),
                                  ("股东应占溢利", "004025002", owners))
    ]
    return meta, items


def _read(monkeypatch, statements, fallback=None):
    calls = []

    def get(url, *, params, timeout, allow_redirects):
        assert url == "https://datacenter.eastmoney.com/securities/api/data/v1/get"
        assert timeout == (4, 5) and not allow_redirects and SYMBOL in params["filter"]
        if params["reportName"] == "RPT_CUSTOM_HKF10_APPFN_INCOME_SUMMARY":
            rows = [{"REPORT_LIST": [meta for meta, _ in statements]}]
        else:
            assert params["reportName"] == "RPT_HKF10_FN_INCOME_PC"
            rows = [item for _, income in statements for item in income]
        return SimpleNamespace(status_code=200, content=b"{}", raise_for_status=lambda: None,
                               json=lambda: {"result": {"data": rows}})

    def fetch(dataset, source, fn, ttl):
        assert ttl == 21600
        calls.append((dataset, source))
        if source == "yahoo":
            assert fallback is not None
            return fallback
        return fn()

    monkeypatch.setattr(periods.requests, "get", get)
    batch = SimpleNamespace(symbol=SYMBOL, fetch=fetch)
    rows = periods.collect_periods(batch, "HKStock", TODAY, include_hk_reports=True)
    return rows, calls


def test_h1_preserves_statement_currency_and_separates_consolidated_from_owners(monkeypatch):
    statements = [
        _statement("2026-01-01", "2026-06-30", "中报", 1400, 42, 40),
        _statement("2025-01-01", "2025-12-31", "年报", 3900, 900, 855),
        _statement("2025-01-01", "2025-06-30", "中报", 2000, 840, 800),
    ]
    rows, calls = _read(monkeypatch, statements)
    assert calls == [("hk_report_periods", "eastmoney"), ("hk_income", "eastmoney")]
    h1, annual, prior = rows
    assert annual["period_type"] == "annual" and h1["period_type"] == prior["period_type"] == "interim"
    assert h1["currency"] == "CNY" and "filed" not in h1 and "revenue_qoq_pct" not in h1
    assert h1["revenue_yoy_pct"] == -30 and h1["net_income_yoy_pct"] == -95
    assert h1["attributable_net_income"] == 40 and h1["net_margin_change_pp"] == -39
    ttm = h1["ttm"]
    assert (ttm["period_start"], ttm["period_end"]) == ("2025-07-01", "2026-06-30")
    assert (ttm["total_revenue"], ttm["net_income"], ttm["attributable_net_income"]) == (3300, 102, 95)


def test_ytd_never_becomes_a_standalone_quarter_without_contiguous_inputs(monkeypatch):
    statements = []
    for year in (2025, 2026):
        for end, kind, value in [("03-31", "一季报", 80), ("06-30", "中报", 180),
                                 ("09-30", "三季报", 300 if year == 2026 else 280), ("12-31", "年报", 420)]:
            statements.append(_statement(f"{year}-01-01", f"{year}-{end}", kind, value, 3, 2))
    rows, _ = _read(monkeypatch, statements)
    q3, q2, half = rows[:3]
    assert q3["period_type"] == q2["period_type"] == "quarterly"
    assert q3["period_start"] == "2026-07-01" and q3["total_revenue"] == 120
    assert q3["revenue_qoq_pct"] == q3["revenue_yoy_pct"] == 20
    assert q3["ttm"]["total_revenue"] == 440 and q3["ttm"]["currency"] == "CNY"
    assert q2["total_revenue"] == 100 and half["total_revenue"] == 180
    assert not any(r["period_end"] > TODAY.isoformat() for r in rows)
    incomplete, _ = _read(monkeypatch, [statements[4], statements[6]], fallback=[])
    assert len(incomplete) == 1 and incomplete[0]["period_end"] == "2026-03-31"


@pytest.mark.parametrize("change", [{"CURRENCY": "港元"}, {"ACCOUNT_STANDARD": "other"}])
def test_no_cross_currency_or_cross_taxonomy_arithmetic(monkeypatch, change):
    earlier = _statement("2025-01-01", "2025-06-30", "中报", 100, 10, 10)
    earlier[0].update(change)
    rows, _ = _read(monkeypatch, [
        earlier, _statement("2025-01-01", "2025-12-31", "年报", 250, 13, 14),
        _statement("2026-01-01", "2026-06-30", "中报", 150, 15, 14),
    ])
    assert "revenue_yoy_pct" not in rows[0] and "ttm" not in rows[0]


def test_identity_period_dates_and_concepts_fail_closed(monkeypatch):
    current = _statement("2026-01-01", "2026-06-30", "中报", 120, 12, 10)
    current[1][0]["SECUCODE"] = "00001.HK"
    current[1][1]["STD_ITEM_NAME"] = "股东应占溢利"
    future = _statement("2026-01-01", "2026-09-30", "三季报", 400, 16, 12)
    future[0]["NOTICE_DATE"] = "2026-12-21"
    partial = _statement("2025-04-01", "2025-06-30", "中报", 40, 1, 2)
    rows, _ = _read(monkeypatch, [current, future, partial])
    assert len(rows) == 1 and rows[0]["attributable_net_income"] == 10
    assert "net_income" not in rows[0] and "total_revenue" not in rows[0]


@pytest.mark.parametrize("unit", ["美元", "港元", None])
def test_unconfirmed_conversion_falls_back_without_relabelling(monkeypatch, unit):
    unknown = _statement("2026-01-01", "2026-06-30", "中报", 120, 10, 9, unit=unit)
    fallback = [{"source": "yahoo", "currency": "USD"}]
    rows, calls = _read(monkeypatch, [unknown], fallback=fallback)
    assert rows == fallback and calls == [("hk_report_periods", "eastmoney"), ("financial_periods", "yahoo")]


def test_limited_quarter_history_still_uses_same_date_interim_for_ttm(monkeypatch):
    rows, _ = _read(monkeypatch, [
        _statement("2025-01-01", "2025-06-30", "中报", 100, 10, 10),
        _statement("2025-01-01", "2025-12-31", "年报", 250, 13, 14),
        _statement("2026-01-01", "2026-03-31", "一季报", 70, 4, 4),
        _statement("2026-01-01", "2026-06-30", "中报", 150, 15, 14),
    ])
    assert rows[0]["period_type"] == "quarterly" and rows[0]["ttm"]["total_revenue"] == 300
    assert rows[0]["ttm"]["method"] == "annual_plus_current_interim_minus_prior_interim"


def test_more_recent_yahoo_quarter_is_retained_without_recomputing_across_providers(monkeypatch):
    annual = _statement("2025-01-01", "2025-12-31", "年报", 1000, 120, 100)
    fallback = [{"source": "yahoo", "currency": "CNY", "period_type": "quarterly",
                 "period_end": "2026-03-31", "total_revenue": 300}]
    rows, _ = _read(monkeypatch, [annual], fallback=fallback)
    assert rows[0] == fallback[0] and rows[1]["source"] == "eastmoney"


@pytest.mark.parametrize("quarter", ["2026-03-31", "2026-06-30", "2026-09-30"])
def test_provider_ttm_uses_original_currency_and_never_substitutes_for_h1(quarter):
    def series(tag, end, kind):
        return {"meta": {"symbol": ["1234.HK"], "type": [tag]}, tag: [
            {"asOfDate": end, "periodType": kind, "currencyCode": "HKD", "reportedValue": {"raw": 10}},
        ]}

    rows = periods._yahoo_rows([
        series("quarterlyTotalRevenue", quarter, "3M"),
        series("trailingTotalRevenue", "2026-06-30", "TTM"),
        series("trailingNetIncome", "2026-06-30", "6M"),
        series("annualTotalRevenue", "2025-12-31", "12M"),
    ], "1234.HK", TODAY)
    assert rows[0]["period_type"] == ("ttm" if quarter < "2026-06-30" else "quarterly")
    if quarter == "2026-06-30":
        assert rows[1]["period_type"] == "ttm"
    assert all(r["period_type"] != "interim" and r["currency"] == "HKD" for r in rows)


@pytest.mark.parametrize("gap", [False, True])
def test_sec_ttm_requires_a_contiguous_q4_bridge(gap):
    rows = []
    for i, (start, end, form, filed, value) in enumerate([
        ("2025-01-01", "2025-03-31", "10-Q", "2025-04-10", 100),
        ("2025-04-01", "2025-06-30", "10-Q", "2025-07-10", 120),
        ("2025-07-02" if gap else "2025-07-01", "2025-09-30", "10-Q", "2025-10-10", 130),
        ("2025-01-01", "2025-12-31", "10-K", "2026-01-16", 500),
        ("2026-01-01", "2026-03-31", "10-Q", "2026-04-15", 180),
        ("2026-04-01", "2026-06-30", "10-Q", "2026-12-21", 300),
    ]):
        rows.append(dict(start=start, end=end, form=form, filed=filed, val=value, accn=f"0000000001-26-{i:06d}"))
    data = {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)
    periods_ = sec_financials("1", TODAY, http_get=lambda *a, **k: response)["periods"]
    latest = periods_[0]
    assert latest["period_end"] == "2026-03-31"
    if gap:
        assert "ttm" not in latest and "prior_quarter_end" not in latest
    else:
        assert latest["ttm"]["total_revenue"] == 580
        assert latest["revenue_yoy_pct"] == 80 and latest["revenue_qoq_pct"] == 20
