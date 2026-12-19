"""Offline SEC company facts covering fiscal periods, currency and filing boundaries."""
from datetime import date
from types import SimpleNamespace

import pytest

from app.data_providers.company_research import sec_financials


def fact(start, end, value, *, filed="2025-10-20", form="10-Q", acc="0000001234-25-000010"):
    return {"start": start, "end": end, "val": value, "filed": filed, "form": form, "accn": acc}


def financials(concepts, taxonomy="us-gaap", cutoff="2025-11-15", cik=1234):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "cik": cik, "facts": {taxonomy: {k: {"units": v} for k, v in concepts.items()}},
        })

    result = sec_financials("1234", date.fromisoformat(cutoff), http_get=get)
    assert calls == ["https://data.sec.gov/api/xbrl/companyfacts/CIK0000001234.json"]
    return result


def test_cutoff_before_annual_restatement_keeps_original_and_fiscal_53_week_period():
    first = fact("2023-10-01", "2024-10-05", 100, filed="2024-11-15", form="10-K", acc="0000001234-24-000004")
    revised = dict(first, filed="2025-12-02", form="10-K/A", val=150, accn="0000001234-25-000012")
    concepts = {"Revenues": {"USD": [revised, first, dict(first, accn="", val=111, filed="2025-08-01")]}}
    assert financials(concepts)["points"][0]["value"] == 100
    amended = financials(concepts, cutoff="2025-12-02")
    assert [p["value"] for p in amended["points"]] == [150]
    assert "latest_quarter" not in amended
    assert not financials(concepts, cutoff="2024-11-14")
    assert not financials(concepts, cik=4321)


@pytest.mark.parametrize("form", ["10-K", "20-F", "40-F"])
def test_only_explicit_final_quarter_from_an_annual_report(form):
    annual = fact("2024-07-01", "2025-06-30", 1000, form=form)
    earlier = dict(annual, start="2025-01-01", end="2025-03-31", val=200)
    final = dict(annual, start="2025-04-01", val=300)
    assert "latest_quarter" not in financials({"Revenues": {"USD": [annual, earlier]}})
    result = financials({"Revenues": {"USD": [annual, earlier, final]}})
    assert result["points"][0]["value"] == 1000
    assert result["latest_quarter"]["income_statement"] == {"total_revenue": 300}


def test_foreign_issuer_preserves_one_revenue_currency_and_same_filing_comparatives():
    annual = fact("2024-01-01", "2024-12-31", 1000, form="20-F", filed="2025-04-10", acc="0000001234-25-000001")
    q3 = fact("2025-07-01", "2025-09-30", 250, form="6-K")
    prior = dict(q3, start="2024-07-01", end="2024-09-30", val=200)
    data = financials({
        "Revenue": {"CNY": [annual, dict(annual, start="2023-01-01", end="2023-12-31", val=800),
                             q3, prior, dict(q3, start="2025-01-01", val=777)],
                    "USD": [dict(annual, val=130), dict(q3, val=35)]},
        "ProfitLoss": {"CNY": [dict(q3, val=-20)]},
        "CurrentAssets": {"CNY": [dict(q3, start=None, val=750)]},
        "CurrentLiabilities": {"USD": [dict(q3, start=None, val=55)]},
    }, "ifrs-full")
    assert data["unit"] == "CNY"
    assert [row["value"] for row in data["points"]] == [800, 1000]
    quarter = data["latest_quarter"]
    assert quarter["currency"] == "CNY" and quarter["form"] == "6-K"
    assert quarter["income_statement"] == {"total_revenue": 250, "net_income": -20}
    assert quarter["balance_sheet"] == {"current_assets": 750}
    assert quarter["derived"]["revenue_growth"] == 25
    assert quarter["source_url"].endswith("/1234/000000123425000010/")


def test_amendment_does_not_borrow_previous_filing_income_or_comparatives():
    q3 = fact("2025-07-01", "2025-09-30", 250)
    corrected = dict(q3, accn="0000001234-25-000011", filed="2025-11-01", form="10-Q/A", val=255)
    data = financials({
        "Revenues": {"USD": [q3, corrected, dict(q3, start="2024-07-01", end="2024-09-30", val=200)]},
        "NetIncomeLoss": {"USD": [dict(q3, val=30)]},
    })
    quarter = data["latest_quarter"]
    assert quarter["income_statement"] == {"total_revenue": 255}
    assert "derived" not in quarter and "prior_year_quarter" not in quarter


def test_ytd_only_and_earlier_comparison_cannot_substitute_for_a_current_quarter():
    ytd = fact("2025-01-01", "2025-09-30", 700)
    prior = dict(ytd, start="2024-07-01", end="2024-09-30", val=200)
    assert not financials({"Revenues": {"USD": [ytd, prior]}})
    assert not financials({"Revenues": {"EUR": [ytd], "USD": [prior]}})
    assert not financials({"Revenues": {"shares": [prior], "USD": [None, dict(prior, val="NaN")]}})
    assert not financials({})
