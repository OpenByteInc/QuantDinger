"""Period-matched changes for the isolated equity research worker."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from .equity_context import utc
from .fundamentals import finite_number


_BLS_SERIES = {
    "CUUR0000SA0": ("CPI-U", "index_1982_84_100", False),
    "CES0000000001": ("nonfarm_payroll_level", "thousand_persons", True),
}
_MONTHS = {f"M{i:02}": i for i in range(1, 13)}
_HKMA_LIQUIDITY_URL = (
    "https://api.hkma.gov.hk/public/market-data-and-statistics/"
    "daily-monetary-statistics/daily-figures-interbank-liquidity"
)
_TENORS = {"overnight": "hibor_overnight", "one_month": "hibor_fixing_1m"}


def _monthly_points(rows, today):
    points = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        month = _MONTHS.get(str(row.get("period")))
        year = str(row.get("year"))
        value = finite_number(row.get("value"))
        if not month or len(year) != 4 or not year.isdecimal() or not value or value < 0:
            continue
        if not today.year - 2 <= int(year) <= today.year:
            continue
        period = date(int(year), month, 1)
        if period >= today.replace(day=1):
            continue
        # A duplicate with different values has no unambiguous revision order.
        point = (value, row.get("footnotes"))
        if period in points and points[period] != point:
            points[period] = None
        else:
            points[period] = point
    return points


def _bls():
    from app.data_providers.macro_series import MacroSeriesProvider

    today = utc().astimezone(ZoneInfo("America/New_York")).date()
    # Early in the year the prior December's YoY baseline is two calendar years back.
    raw = MacroSeriesProvider().fetch_bls_series(_BLS_SERIES, today.year - 2, today.year)
    result = []
    for series in raw.get("series") or []:
        if not isinstance(series, dict):
            continue
        code = str(series.get("seriesID"))
        if code not in _BLS_SERIES:
            continue
        points = _monthly_points(series.get("data") or [], today)
        if not points or points[max(points)] is None:
            continue
        period = max(points)
        value, notes = points[period]
        name, unit, adjusted = _BLS_SERIES[code]
        current = {
            "series": code, "metric": name, "unit": unit, "seasonally_adjusted": adjusted,
            "value": value, "period": period.isoformat()[:7], "footnotes": notes,
            "source_url": "https://data.bls.gov/timeseries/" + code,
        }
        for prefix, comparison, base in (
            ("previous", "mom", (period - timedelta(days=1)).replace(day=1)),
            ("year_ago", "yoy", period.replace(year=period.year - 1)),
        ):
            if not points.get(base):
                continue
            prior, prior_notes = points[base]
            current[prefix + "_period"] = base.isoformat()[:7]
            current[prefix + "_value"] = prior
            current[prefix + "_footnotes"] = prior_notes
            if code == "CUUR0000SA0":
                current[comparison + "_pct"] = round((value / prior - 1) * 100, 4)
            else:
                current[comparison + "_change_thousands"] = round(value - prior, 3)
        result.append(current)
    return result


def fetch_hibor(*, http_get=None, timeout=6.0):
    """Compare consecutive HKMA observations of the same rate, never intraday moves."""
    import requests

    response = (http_get or requests.get)(
        _HKMA_LIQUIDITY_URL,
        params={"pagesize": 5, "sortby": "end_of_date", "sortorder": "desc"},
        timeout=timeout,
    )
    response.raise_for_status()
    records = (response.json().get("result") or {}).get("records") or []
    today = utc().astimezone(ZoneInfo("Asia/Hong_Kong")).date()
    observations = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        try:
            day = date.fromisoformat(str(row.get("end_of_date")))
        except ValueError:
            continue
        if day > today:
            continue
        rates = {key: finite_number(row.get(column)) for key, column in _TENORS.items()}
        if not any(rate is not None for rate in rates.values()):
            continue
        if day in observations and rates != observations[day]:
            observations[day] = None
        else:
            observations[day] = rates
    if not observations:
        return {}
    latest, *prior = sorted(observations, reverse=True)
    if not observations[latest]:
        return {}
    result = {
        "end_of_day": latest.isoformat(), "as_of": latest.isoformat(),
        "source": "hkma_open_api", "source_url": _HKMA_LIQUIDITY_URL,
        "three_month_pct": None, "twelve_month_pct": None,
    }
    for tenor, rate in observations[latest].items():
        result[tenor + "_pct"] = rate
        if rate is None or not prior or not observations[prior[0]]:
            continue
        previous = observations[prior[0]][tenor]
        if previous is not None:
            result["previous_end_of_day"] = prior[0].isoformat()
            result["previous_" + tenor + "_pct"] = previous
            result[tenor + "_change_bps"] = round((rate - previous) * 100, 3)
    return result
