"""Capital and management disclosures, dated by publication rather than underlying events."""

from datetime import date, datetime, timedelta
import re
from time import monotonic
from zoneinfo import ZoneInfo

from lxml import etree
import requests


_DI_URL = "https://di.hkex.com.hk/di/summary/DSM{}C2.htm"
_ROLE = re.compile(r"\b(?:directors?|chief \w+ officer|CEO|CFO|COO|chairman|president)\b|董事|首席|行政[總总]裁", re.I)
_CHANGE = re.compile(r"\b(?:appointed|appointment|resign(?:ed|ation)|retir(?:ed|ement)|stepping down|"
                     r"elected|will succeed|will transition|removed|change of)\b|委任|[辭辞]任|退任|[變变]更|[罷罢]免", re.I)
_ISSUE = re.compile(r"\b(?:placing of|subscription (?:for|of)|allotment (?:and issue )?of|"
                    r"issue of|rights issue of) (?:up to |[\d,]+ |new |ordinary |additional )*shares\b"
                    r"|[配供]股|配售(?:新股|股份)|[發发]行(?:新股|股份)|[認认][購购](?:新股|股份)", re.I)
_DAILY = re.compile(r"next day disclosure return|翌日披露[報报]表", re.I)
_REPURCHASE = re.compile(
    r"repurchase of shares(?: \([^)]{1,80}\))? date of changes? (\d{1,2} [a-z]+ \d{4}) "
    r"-([\d,]+) [\d.]+ ?% [\d,]+ ([A-Z]{3}) ([\d.]+)", re.I)
_SEC_ACTIONS = (
    ("buyback", "executed", re.compile(
        r"\b(?:we|(?:the )?company|issuer) (?:have |has )?repurchased (?:an aggregate of |approximately )?"
        r"(?:\$\s*)?[\d,]+(?:\.\d+)? (?:million |billion )?(?:of (?:our|its) (?:common )?stock|shares)\b", re.I)),
    ("buyback", "program", re.compile(
        r"\b(?:authori[sz]ed|approved|announced) (?:a |an |the )?(?:new |additional |expanded )?"
        r"(?:(?:[\d.,$]+|billion|million) ){0,3}(?:share|stock) repurchase (?:program|plan)\b", re.I)),
    ("issuance", "issued", re.compile(
        r"\b(?:we|(?:the )?company|issuer) (?:have |has )?issued (?:and sold )?(?:an aggregate of |a total of |approximately )?"
        r"[\d,]+(?:\.\d+)? (?:million |billion )?(?:shares of (?:our |its |the company['’]s )?"
        r"(?:class \w+ )?(?:common|ordinary|preferred)|(?:common|ordinary|preferred) shares)", re.I)),
)
_FORM4_CODES = {
    "P": "purchase", "S": "sale", "F": "exercise_price_or_tax_withholding", "M": "exercise_or_conversion",
    "A": "grant_or_award", "G": "gift", "D": "disposition_to_issuer", "C": "conversion",
}


def ownership_details(root):
    """A filing-wide plan flag does not identify every transaction as prearranged."""
    owners = []
    for node in root.findall("reportingOwner")[:4]:
        name = node.findtext("reportingOwnerId/rptOwnerName", "").strip()
        role = node.find("reportingOwnerRelationship")
        if not name:
            continue
        roles = [key for key in ("isDirector", "isOfficer", "isTenPercentOwner", "isOther")
                 if role is not None and role.findtext(key, "").strip().lower() in ("true", "1")]
        title = role.findtext("officerTitle", "").strip() if role is not None else ""
        owners.append({"name": name[:120], "roles": roles, "title": title[:100]})
    planned = {note.get("id") for note in root.findall("footnotes/footnote")
               if re.search(r"\b(?:pursuant to|under|in accordance with)\b.{0,100}\b10b5-1\b", note.text or "", re.I)}
    details = {"reporting_owners": owners} if owners else {}
    if root.findtext("aff10b5One", "").strip().lower() in ("1", "true") or planned:
        details["filing_mentions_10b5_1_plan"] = True
    return details, planned


def _item_body(text, number):
    # An inline reference such as "Item 1.01 above" does not start a new section.
    item = re.search(r"(?i:\bitem)\s*" + number + r"\b(?=[.:–-]?\s+[A-Z])", text)
    if not item:
        return ""
    return re.split(r"(?i:\bitem)\s*\d+\s*\.\s*\d\d\b(?=[.:–-]?\s+[A-Z])|(?i:\bSIGNATURES?\b)",
                    text[item.end():item.end() + 1400], maxsplit=1)[0]


def _context(text, match):
    # Keep the surrounding period and amounts, including decimal points.
    start = max(text.rfind(". ", 0, match.start()) + 1, match.start() - 110)
    end = text.find(". ", match.end())
    end = end + 1 if end >= 0 else len(text)
    return text[start:min(end, match.end() + 260)].strip()


def capital_passages(text, form):
    """Scan the verified filing body before truncating the MD&A or first Item."""
    result = []
    if form == "8-K" and (body := _item_body(text, r"5\s*\.\s*02")):
        # The standard 5.02 heading also covers compensation-only disclosures.
        body = re.sub(r"^.{0,100}Departure of Directors.{0,280}Compensatory Arrangements.{0,55}Officers\.?",
                      "", body, count=1, flags=re.I).lstrip(". ").rstrip()
        if _ROLE.search(body) and _CHANGE.search(body):
            if len(body) > 500:
                stop = body.rfind(". ", 220, 500)
                body = body[:stop + 1] if stop > 0 else body[:499].rsplit(" ", 1)[0] + "…"
            result.append({"kind": "executive_change", "status": "disclosed", "excerpt": body})
    for kind, status, pattern in _SEC_ACTIONS:
        match = pattern.search(text)
        if match:
            result.append({"kind": kind, "status": status, "excerpt": _context(text, match)})
    if form == "8-K" and not any(row["kind"] == "issuance" for row in result):
        body = _item_body(text, r"3\s*\.\s*02")
        sale = re.search(r"\b(?:company|we|issuer) (?:completed the sale of|sold) [\d,]+ shares of", body, re.I)
        if sale:
            result.append({"kind": "issuance", "status": "unregistered_sale", "excerpt": _context(body, sale)})
    return result


def _hk_passages(title, summary, published):
    if _DAILY.search(title):
        match = _REPURCHASE.search(summary)
        if match:
            try:
                event = datetime.strptime(match[1], "%d %B %Y").date()
            except ValueError:
                return
            if event > published:
                return
            yield {"kind": "buyback", "status": "executed", "excerpt": match.group(0),
                   "scope": "selected_movement_not_total", "event_date": event.isoformat(),
                   "shares": match[2].replace(",", ""),
                   "currency": match[3], "price_per_share": match[4]}
        cancel = re.search(r"Cancellation of shares previously repurchased / redeemed -[\d,]+", summary, re.I)
        if cancel:
            yield {"kind": "buyback", "status": "cancellation_of_previously_acquired_shares",
                   "scope": "selected_movement_not_total", "excerpt": cancel.group(0)}
        return
    if re.search(r"notice of (?:annual |extraordinary )?general meeting|poll results|股[東东].{0,6}大[會会]", title, re.I):
        return
    status = "disclosed"
    if re.search(r"terminat|lapse|withdraw|終止|终止|失效", title, re.I):
        status = "terminated_or_lapsed"
    elif re.search(r"propos|intention|mandate|[擬拟]|建[議议]|意向|授[權权]", title, re.I):
        status = "proposed_or_mandate"
    elif re.search(r"completion of|completed|完成", title, re.I):
        status = "completed"
    if _ROLE.search(title):
        if _CHANGE.search(title):
            yield {"kind": "executive_change", "status": status, "excerpt": title}
        if re.search(r"(?:increase|decrease|change) in shareholding|[增減减]持", title, re.I):
            yield {"kind": "insider_trade", "status": "interest_change", "excerpt": title}
    if re.search(r"repurchase of shares|share (?:repurchase|buy.back)|回[購购](?:股份|公司股份)", title, re.I):
        yield {"kind": "buyback", "status": status, "excerpt": title}
    if _ISSUE.search(title):
        incentive = re.search(r"(?:share |stock )?(?:award|option) scheme|股份[獎奖][勵励]|[購购]股[權权]", title, re.I)
        yield {"kind": "issuance", "status": status, "excerpt": title,
               **({"scope": "employee_plan"} if incentive else {})}


def _di_rows(content, day):
    page = etree.fromstring(content, etree.HTMLParser(no_network=True, encoding="utf-8"))
    if page is None:
        return {}
    rows = {}
    for tr in page.iterfind(".//tr"):
        cols = tr.findall("td")
        if len(cols) != 11:
            continue
        serial, _, code, security, name, stamp, reason, shares, price = [
            " ".join(" ".join(cell.itertext()).split())[:140] for cell in cols[:9]]
        if not re.fullmatch(r"DA\d{8}[EC]\d{5}", serial) or not re.fullmatch(r"\d{5}", code):
            continue
        try:
            event = datetime.strptime(stamp, "%d/%m/%Y").date()
        except ValueError:
            continue
        if event > day or not name:
            continue
        reason = reason.replace(" ", "")
        status = {"1101(L)": "purchase", "1201(L)": "sale", "1705(L)": "appointment",
                  "1706(L)": "cessation"}.get(reason, "interest_notice")
        kind = "executive_change" if status in ("appointment", "cessation") else "insider_trade"
        rows.setdefault(code, []).append({
            "kind": kind, "status": status, "date": day.isoformat(), "event_date": event.isoformat(),
            "source": "hkex_di", "source_url": _DI_URL.format(day.strftime("%Y%m%d")),
            "title": "Form 3A " + serial, "basis": "director_notice",
            "excerpt": " · ".join((name, security, stamp, reason, shares, price)),
            "reason_code": reason, "name": name, "interest_shares": shares, "average_price": price,
        })
    return rows


def _di_fetch(day):
    deadline = monotonic() + 4
    with requests.get(_DI_URL.format(day.strftime("%Y%m%d")), stream=True, timeout=4,
                      allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            return {}
        body = bytearray()
        for chunk in response.iter_content(8192):
            if monotonic() > deadline or len(body) + len(chunk) > 1_500_000:
                return {}
            body.extend(chunk)
    return _di_rows(bytes(body), day)


def collect_director_interests(batch, today):
    """Reuse two recent HKEX daily summaries across all HK symbols."""
    code = batch.symbol.split(".")[0]
    days = [today - timedelta(days=i) for i in range(5)]
    rows = []
    for day in [d for d in days if d.weekday() < 5][:2]:
        data, meta = batch.sources.read("hkex", ("di_day", day.isoformat()), 21600, lambda d=day: _di_fetch(d))
        batch.provenance["di_" + day.isoformat()] = {**meta, "provider": "hkex_di"}
        rows.extend((data or {}).get(code, []))
    return rows[:4]


def _ownership_excerpt(doc, trades):
    lines = [" · ".join(filter(None, (owner["name"], owner.get("title"))))
             for owner in doc.get("reporting_owners", [])]
    for trade in trades:
        quantity = trade.get("shares", "")
        if trade.get("price"):
            quantity += " × " + trade["price"]
        lines.append(" · ".join(filter(None, (trade.get("date"), trade["code"], trade.get("security"),
                                               quantity, "10b5-1" if trade.get("plan_10b5_1") else ""))))
    return " | ".join(lines)


def capital_events(payload: dict) -> list[dict]:
    """Collect first-party evidence only. No trade direction from filing counts or routine forms."""
    rows = list(payload.get("director_interests") or [])
    for doc in (payload.get("sec_filings") or payload.get("hkex_announcements") or []):
        url = doc.get("url") or ""
        form = doc.get("form")
        title = str(doc.get("headline") or (f"Form {form}" if form else ""))[:300]
        summary = doc.get("summary") or ""
        if not url.startswith("https://"):
            continue
        try:
            if form:
                published = date.fromisoformat(doc["filing_date"])
            else:
                published = datetime.fromisoformat(doc["datetime"].replace("Z", "+00:00")).astimezone(
                    ZoneInfo("Asia/Hong_Kong")).date()
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
        base = {"source": doc.get("source"), "source_url": url, "date": published.isoformat(), "title": title}
        if form in ("4", "4/A"):
            trades = [{**x, "action": _FORM4_CODES.get(x["code"], "other")} for x in doc.get("transactions", [])]
            if trades:
                rows.append({**base, "kind": "insider_trade", "status": "amendment" if form == "4/A" else "filed",
                             "basis": "ownership_filing", "excerpt": _ownership_excerpt(doc, trades), "transactions": trades,
                             **{k: doc[k] for k in ("reporting_owners", "filing_mentions_10b5_1_plan") if k in doc}})
            continue
        if form:
            events = doc.get("capital_passages") or capital_passages(summary, form)
        else:
            events = _hk_passages(title, summary, published)
        for event in events:
            basis = "filing_title" if event["excerpt"] == title else "filing"
            rows.append({**base, "basis": basis, **event})
    rows.sort(key=lambda row: row["date"], reverse=True)
    return rows[:8]
