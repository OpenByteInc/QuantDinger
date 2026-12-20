"""Period, unit and provenance checks for isolated macro comparisons."""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app.data_providers.macro_series import MacroSeriesProvider
from app.research import macro_changes as macro


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(macro, "utc", lambda: datetime(2026, 1, 15, 16, tzinfo=timezone.utc))


def _bls(monkeypatch, prices=(), payrolls=()):
    fetch = Mock(return_value={"series": [
        {"seriesID": "CUUR0000SA0", "data": list(prices)},
        {"seriesID": "CES0000000001", "data": list(payrolls)},
        {"seriesID": "irrelevant", "data": list(prices)},
    ]})
    monkeypatch.setattr(MacroSeriesProvider, "fetch_bls_series", fetch)
    rows = macro._bls()
    fetch.assert_called_once()
    assert set(fetch.call_args.args[0]) == {"CUUR0000SA0", "CES0000000001"}
    assert fetch.call_args.args[1:] == (2024, 2026)
    return rows


def _point(year, month, value, note=None):
    return {"year": str(year), "period": f"M{month:02}", "value": value, "footnotes": [{"code": note}]}


def test_bls_matches_exact_months_in_one_request_and_preserves_release_notes(monkeypatch):
    prices = [
        _point(2024, 12, "300"), _point(2025, 11, "309"), _point(2025, 12, "306"),
        _point(2026, 1, "399"), _point(2025, 13, "320"),
    ]
    payrolls = [
        _point(2025, 12, "152012", "P"), _point(2024, 12, "150000"),
        _point(2025, 11, "152128", "R"),
    ]
    cpi, jobs = _bls(monkeypatch, prices, payrolls)
    assert cpi["period"] == jobs["period"] == "2025-12"
    assert cpi["previous_period"] == "2025-11" and cpi["previous_value"] == 309
    assert cpi["year_ago_period"] == "2024-12" and cpi["year_ago_value"] == 300
    assert cpi["mom_pct"] == -0.9709 and cpi["yoy_pct"] == 2
    assert cpi["seasonally_adjusted"] is False and "mom_change_thousands" not in cpi
    assert jobs["unit"] == "thousand_persons" and jobs["seasonally_adjusted"] is True
    assert jobs["mom_change_thousands"] == -116 and jobs["yoy_change_thousands"] == 2012
    assert jobs["footnotes"] == [{"code": "P"}] and jobs["previous_footnotes"] == [{"code": "R"}]
    assert "yoy_pct" not in jobs and jobs["source_url"].endswith("CES0000000001")


@pytest.mark.parametrize("missing", ["nan", "inf", "0", False, None, "-", "-2"])
def test_invalid_observation_cannot_stand_in_for_comparison_month(monkeypatch, missing):
    points = [_point(2025, 12, 150), _point(2025, 11, missing), _point(2025, 10, 140)]
    cpi, jobs = _bls(monkeypatch, points, points)
    for row in (cpi, jobs):
        assert row["value"] == 150
        assert not any(key.startswith(("mom", "yoy", "previous", "year_ago")) for key in row)


def test_january_baseline_and_conflicting_comparators(monkeypatch):
    points = [
        _point(2025, 1, 300), _point(2024, 12, 300), _point(2024, 1, 290), _point(2024, 1, 299),
        _point(1, 1, "3"), None,
    ]
    cpi, = _bls(monkeypatch, points)
    assert cpi["previous_period"] == "2024-12" and cpi["mom_pct"] == 0
    assert "yoy_pct" not in cpi and "year_ago_value" not in cpi


def _hibor(records):
    response = Mock()
    response.json.return_value = {"result": {"records": records}}
    get = Mock(return_value=response)
    result = macro.fetch_hibor(http_get=get)
    get.assert_called_once()
    assert get.call_args.args[0].endswith("/daily-figures-interbank-liquidity")
    assert get.call_args.kwargs["params"]["sortby"] == "end_of_date"
    response.raise_for_status.assert_called_once()
    return result


def test_hibor_compares_observation_dates_and_same_tenor_in_basis_points():
    rates = _hibor([
        {"end_of_date": "2026-01-09", "hibor_fixing_1m": 3.04567, "hibor_overnight": 0},
        {"end_of_date": "2026-01-12", "hibor_fixing_1m": 3.03456, "hibor_overnight": -0.0021},
        {"end_of_date": "2026-01-17", "hibor_fixing_1m": 8},
        {"end_of_date": "bad", "hibor_fixing_1m": 8},
    ])
    assert rates["source"] == "hkma_open_api"
    assert rates["end_of_day"] == rates["as_of"] == "2026-01-12"
    assert rates["previous_end_of_day"] == "2026-01-09"
    assert rates["previous_one_month_pct"] == 3.04567 and rates["one_month_pct"] == 3.03456
    assert rates["one_month_change_bps"] == -1.111
    assert rates["overnight_change_bps"] == -0.21
    assert rates["three_month_pct"] is None and rates["twelve_month_pct"] is None


def test_no_substitution_of_intraday_movements_or_neighbouring_tenors_for_fixing():
    rates = _hibor([
        {"end_of_date": "2026-01-08", "hibor_fixing_1m": 3},
        {"end_of_date": "2026-01-09", "hibor_overnight": 2, "hibor_change": 0.2, "disc_win_base_rate": 5},
        {"end_of_date": "2026-01-12", "hibor_fixing_1m": 3.7, "hibor_overnight": 2.1},
    ])
    assert rates["previous_end_of_day"] == "2026-01-09"
    assert rates["overnight_change_bps"] == 10
    assert "previous_one_month_pct" not in rates and "one_month_change_bps" not in rates


def test_hibor_handles_single_fixing_and_missing_tenors_without_guessing():
    rates = _hibor([{"end_of_date": "2026-01-16", "hibor_fixing_1m": 0, "hibor_overnight": "nan"}])
    assert rates["one_month_pct"] == 0 and rates["overnight_pct"] is None
    assert "one_month_change_bps" not in rates and "previous_end_of_day" not in rates
    assert not _hibor([{"end_of_date": "2026-01-16", "hibor_fixing_1m": False}])
