"""Aggregate public recruiting-board observations. No applicants or employment estimates."""

from collections import Counter
from datetime import datetime, timezone
from functools import partial
import json
from time import monotonic

import requests

from .equity_context import allowed, canonical, utc


# A ticker is not a board token. Match the employer returned on each posting as well.
_BOARDS = {
    "ABNB": ("airbnb", "Airbnb"),
    "AFRM": ("affirm", "Affirm"),
    "APP": ("applovin", "AppLovin"),
    "ASAN": ("asana", "Asana"),
    "COIN": ("coinbase", "Coinbase"),
    "DASH": ("doordashusa", "DoorDash USA"),
    "DDOG": ("datadog", "Datadog"),
    "DUOL": ("duolingo", "Duolingo"),
    "GTLB": ("gitlab", "GitLab"),
    "HOOD": ("robinhood", "Robinhood"),
    "LYFT": ("lyft", "Lyft"),
    "NET": ("cloudflare", "Cloudflare"),
    "NTES": ("neteasegames", "NetEase Games"),
    "PINS": ("pinterest", "Pinterest"),
    "RBLX": ("roblox", "Roblox"),
    "RDDT": ("reddit", "Reddit"),
    "XPEV": ("xpengmotors", "XPENG"),
    "01211.HK": ("byd", "BYD North America"),
    "02665.HK": ("seyond", "Seyond"),
    "09868.HK": ("xpengmotors", "XPENG"),
    "09999.HK": ("neteasegames", "NetEase Games"),
}
_APPLE = "https://jobs.apple.com/en-us/search?page=1"
_TENCENT = "https://careers.tencent.com/tencentcareer/api/post/Query?pageIndex=1&pageSize=20&language=en-us"


def _body(url):
    deadline = monotonic() + 5
    with requests.get(url, timeout=(2, 3), stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected job board response")
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 2_000_000 or monotonic() > deadline:
                raise ValueError("Job board response exceeds budget")
    return data.decode("utf-8")


def _examples(labels):
    values = (" ".join(label.split())[:80] for label in labels if isinstance(label, str) and label.strip())
    return [name for name, _ in Counter(values).most_common(4)]


def _summary(source, url, title, total, rows, roles, locations, *, unique=None, display_url=None):
    if type(total) is not int or not 0 <= total <= 1_000_000 or not isinstance(rows, list):
        return None
    if len(rows) > total or bool(total) != bool(rows):
        return None
    return {
        "source": source, "source_url": url, "display_url": display_url or url,
        "title": title, "as_of": utc().isoformat(),
        "basis": "distinct_internal_job_ids" if unique is not None else "search_result_postings",
        "count": total if unique is None else unique, "observed_postings": total,
        "scope": "public_board_only_not_hires_or_headcount",
        "sample_size": len(rows), "roles": _examples(roles), "locations": _examples(locations),
    }


def _greenhouse(board, name):
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
    payload = json.loads(_body(url))
    rows = payload["jobs"]
    if not isinstance(rows, list) or payload["meta"]["total"] != len(rows):
        return None
    ids = set()
    for row in rows:
        job_id = row.get("internal_job_id")
        if row.get("company_name") != name or type(job_id) is not int or job_id <= 0:
            return None
        ids.add(job_id)
    display = "https://www.asana.com/jobs" if board == "asana" else f"https://job-boards.greenhouse.io/{board}"
    return _summary("greenhouse", url, name, len(rows), rows,
                    (row.get("title") for row in rows),
                    ((row.get("location") or {}).get("name") for row in rows), unique=len(ids), display_url=display)


def _apple():
    # The public search page embeds escaped JSON. Use only the unfiltered result.
    body = _body(_APPLE)
    if r'\"queryParams\":{\"page\":\"1\"}' not in body or r'\"filters\":{}' not in body:
        return None
    results, sep, tail = body.partition(r'\"searchResults\":')[2].partition(r',\"totalRecords\":')
    if not sep:
        return None
    total = json.loads(tail.partition(",")[0])
    rows = json.loads(json.loads('"' + results + '"'))
    return _summary("apple_careers", _APPLE, "Apple", total, rows,
                    (r.get("postingTitle") for r in rows),
                    (loc.get("name") for r in rows for loc in r.get("locations", [])))


def _tencent():
    payload = json.loads(_body(_TENCENT))
    if payload.get("Code") != 200:
        return None
    data = payload["Data"]
    rows = data["Posts"]
    return _summary("tencent_careers", _TENCENT, "Tencent", data["Count"], rows,
                    (r.get("RecruitPostName") for r in rows), (r.get("LocationName") for r in rows),
                    display_url="https://careers.tencent.com/en-us/search.html")


def collect_hiring(market, symbol, sources):
    """Share board reads across users and dual listings, without guessing unsupported employers."""
    if not allowed("SOURCES", "hiring"):
        return None, {"status": "disabled"}
    try:
        code = canonical(market, symbol)
        if code == "AAPL":
            board, loader = "apple_careers", _apple
        elif code == "00700.HK":
            board, loader = "tencent_careers", _tencent
        elif code in _BOARDS:
            board, name = _BOARDS[code]
            loader = partial(_greenhouse, board, name)
        else:
            return None, {"status": "unsupported"}
        data, meta = sources.read("hiring", ("hiring", board), 21600, loader)
        if not data:
            return None, {**meta, "provider": "hiring"}
        return {**data, "market": market, "symbol": code}, {**meta, "provider": data["source"]}
    except Exception as exc:
        return None, {"status": "failed", "provider": "hiring", "error": type(exc).__name__}


def _as_of(row):
    try:
        stamp = datetime.fromisoformat(row["as_of"].replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def with_trend(current, history):
    """Compare real observations of the same board, never turn unavailable data into zero."""
    if not current or not (now := _as_of(current)):
        return current
    keys = ("market", "symbol", "source", "source_url", "basis", "scope")
    dated = {}
    for row in history or ():
        if not isinstance(row, dict) or any(row.get(k) != current.get(k) for k in keys):
            continue
        prior = _as_of(row)
        count = row.get("count")
        if not prior or type(count) is not int or count < 0:
            continue
        days = (now.date() - prior.date()).days
        if 1 <= days <= 45 and (days not in dated or prior > dated[days][0]):
            dated[days] = (prior, count)
    comparisons = []
    for days in sorted(dated)[:3]:
        prior, count = dated[days]
        delta = current["count"] - count
        comparisons.append({"prior_as_of": prior.isoformat(), "prior_count": count, "days_between": days,
                            "change": delta, "change_pct": round(delta * 100 / count, 2) if count else None})
    return {**current, "comparisons": comparisons}
