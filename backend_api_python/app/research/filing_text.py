"""Bounded issuer disclosures for the isolated research worker."""

from datetime import date, datetime, timedelta
import json
import re
from time import monotonic

from lxml import etree
import requests

from .equity_context import digest

_SEC_FILE = re.compile(
    r"https://www\.sec\.gov/Archives/edgar/data/([1-9][0-9]{0,9})/([0-9]{18})/"
    r"(xslF345X[0-9]+/)?([a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,140}\.(?:htm|html|xml))"
)
_ISSUER = ("8-K", "6-K")
_PERIODIC = ("10-Q", "10-K", "20-F")
_OWNERSHIP = ("4", "4/A")
_MATERIAL = re.compile(
    r"盈利|溢利|虧損|亏损|業績|业绩|收購|收购|出售|合併|合并|派息|配售|內幕|内幕|交易|業務|业务"
    r"|RESULTS|PROFIT|ACQUISITION|DISPOSAL|DIVIDEND|INSIDE INFORMATION|PLACEMENT", re.I
)
_MAX_BYTES = 10_000_000


_HKEX_HOST = "https://www1.hkexnews.hk"
_HKEX_PDF = re.compile(r"/listedco/listconews/(?:sehk|gem)/[0-9]{4}/[0-9]{4}/[0-9]{10,20}(?:_c)?\.pdf", re.I)


def _hk_query(session, endpoint, params):
    deadline = monotonic() + 8
    with session.get(_HKEX_HOST + "/search/" + endpoint, params=params, timeout=8,
                     stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            return ""
        result = bytearray()
        for chunk in response.iter_content(8192):
            if monotonic() >= deadline or len(result) + len(chunk) > 500_000:
                return ""
            result.extend(chunk)
    return result.decode("utf-8-sig").strip()


def _hk_id(session, code):
    text = _hk_query(session, "prefix.do", {
        "callback": "callback", "lang": "EN", "type": "A", "name": code, "market": "SEHK",
    })
    if not text.startswith("callback(") or not text.endswith(");"):
        return None
    info = json.loads(text[len("callback("):-2]).get("stockInfo") or []
    ids = {str(item["stockId"]) for item in info if item.get("code") == code
           and re.fullmatch(r"[0-9]{1,12}", str(item.get("stockId")))}
    return ids.pop() if len(ids) == 1 else None


def _hk_notices(session, code, stock_id, today):
    from app.data_providers.asset_events import clean_text, published_at

    params = {
        "sortDir": 0, "sortByOptions": "DateTime", "category": 0, "market": "SEHK",
        "stockId": stock_id, "documentType": -1, "searchType": 1, "title": "",
        "fromDate": (today - timedelta(days=30)).strftime("%Y%m%d"), "toDate": today.strftime("%Y%m%d"),
        "t1code": -2, "t2Gcode": -2, "t2code": -2, "rowRange": 20, "lang": "EN",
    }
    text = _hk_query(session, "titleSearchServlet.do", params)
    result = json.loads(text or "{}").get("result") or []
    rows = []
    for row in (json.loads(result) if isinstance(result, str) else result)[:20]:
        path = str(row.get("FILE_LINK") or "")
        if code not in clean_text(row.get("STOCK_CODE")).split() or not _HKEX_PDF.fullmatch(path):
            continue
        try:
            stamp = datetime.strptime(str(row.get("DATE_TIME")), "%d/%m/%Y %H:%M")
        except ValueError:
            continue
        rows.append({"headline": clean_text(row.get("TITLE"))[:450],
                     "datetime": published_at(stamp.isoformat(), "Asia/Hong_Kong"),
                     "source": "HKEX", "url": _HKEX_HOST + path,
                     "event_kind": "issuer_disclosure", "asset_relevance": "direct",
                     "evidence_depth": "filing_index"})
    return rows


def fetch_hk_documents(batch, today, zone):
    """Fall back to official issuer search only for an empty or unavailable feed."""
    from app.data_providers.asset_events import fetch_disclosures
    from .equity_collector import _events, utc

    rows = batch.fetch("disclosures", "cninfo", lambda: fetch_disclosures("HKStock", batch.symbol))
    documents = _events(rows, utc(), 30, zone=zone)[:8]
    if documents:
        return documents
    code = batch.symbol.split(".")[0]
    with requests.Session() as session:
        stock_id = batch.fetch("hkex_id", "hkex", lambda: _hk_id(session, code), 86400)
        if not stock_id:
            return []
        rows = batch.fetch("hkex_search", "hkex", lambda: _hk_notices(session, code, stock_id, today))
    documents = _events(rows, utc(), 30, zone=zone)[:8]
    if documents:
        prior = batch.provenance["disclosures"]
        batch.provenance["disclosures"] = {**batch.provenance["hkex_search"], "primary": prior}
        if "disclosures" in batch.gaps:
            batch.gaps.remove("disclosures")
    return documents


def _archive(doc, company):
    """Match the issuer and accession independently of the submitting agent's CIK."""
    target = _SEC_FILE.fullmatch(str(doc.get("url") or ""))
    accession = str(doc.get("accession_number") or "")
    if not target or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        return None
    cik, path, stylesheet, filename = target.groups()
    if doc.get("source") != "sec_edgar" or cik.zfill(10) != str(company.get("cik")).zfill(10):
        return None
    if accession.replace("-", "") != path or ".." in filename:
        return None
    if doc["form"] in _OWNERSHIP:
        # The xsl prefix serves a rendered viewer. Read its original XML instead.
        if not filename.endswith(".xml"):
            return None
    elif stylesheet or filename.endswith(".xml"):
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{path}/{filename}"


def _transactions(data, cik, filing_date, form):
    root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
    if (root.tag != "ownershipDocument" or root.findtext("documentType", "").strip() != form
            or root.findtext("issuer/issuerCik", "").strip().zfill(10) != cik):
        return None
    rows = []
    for kind in ("nonDerivative", "derivative"):
        for item in root.iterfind(f"{kind}Table/{kind}Transaction"):
            stamp = item.findtext("transactionDate/value", "").strip()
            code = item.findtext("transactionCoding/transactionCode", "").strip()
            amounts = item.find("transactionAmounts")
            try:
                transaction_day = date.fromisoformat(stamp)
            except ValueError:
                continue
            if amounts is None or not re.fullmatch("[A-Z]", code) or transaction_day > filing_date:
                continue
            side = amounts.findtext("transactionAcquiredDisposedCode/value", "").strip()
            shares = amounts.findtext("transactionShares/value", "").strip()
            price = amounts.findtext("transactionPricePerShare/value", "").strip()
            if side not in ("A", "D") or not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", shares):
                continue
            row = {"date": stamp, "code": code, "side": side, "shares": shares, "kind": kind,
                   "security": " ".join(item.findtext("securityTitle/value", "").split())[:100]}
            if re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", price):
                row["price"] = price
            rows.append(row)
            if len(rows) == 6:
                break
        if len(rows) == 6:
            break
    if not rows:
        return None
    return {"transactions": rows, "summary": " | ".join(
        " ".join(f"{key}={value}" for key, value in row.items()) for row in rows
    )}


def _narrative(data, cik, form):
    root = etree.fromstring(data, etree.HTMLParser(no_network=True, remove_comments=True))
    if root is None:
        return None
    for node in root.xpath('//*[@name]'):
        name = node.get("name", "").lower()
        if name in ("dei:entitycentralindexkey", "dei:documenttype"):
            value = "".join(node.itertext()).strip()
            if name == "dei:entitycentralindexkey" and value.zfill(10) != cik:
                return None
            if name == "dei:documenttype" and value != form:
                return None
    for node in list(root.iter()):
        if (node.tag in ("script", "style", "head", "ix:header", "ix:hidden", "xbrli:context", "xbrli:unit")
                or node.get("hidden") is not None or node.get("aria-hidden") == "true"
                or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style", ""), re.I)):
            if node.getparent() is not None:
                node.getparent().remove(node)
    text = " ".join(" ".join(root.itertext()).split())
    if form in _PERIODIC:
        # Skip the table of contents and internal links to the MD&A section.
        heading = re.compile(r"\b(?:Item\s+(?:2|5|7)\s*[.:–-]?\s*)?"
                             r"(?:Management.{0,6} Discussion and Analysis|Operating and Financial Review)", re.I)
        candidates = [m for m in heading.finditer(text)
                      if not re.search(r"\bitem\s+[0-9]", text[m.end():m.end() + 150], re.I)]
        start = next((m.start() for m in candidates if m.group().lower().startswith("item")), None)
        if start is None:
            start = next((m.start() for m in candidates if m.start() > 0.08 * len(text)), None)
    elif form == "8-K":
        match = re.search(r"\bItem\s+[1-8]\s*\.\s*[0-9]{2}\b", text, re.I)
        start = match.start() if match else None
    else:
        match = re.search(r"\b(?:Explanatory Note|Information Contained in this Report|"
                          r"Press Release|On (?:January|February|March|April|May|June|July|August|September|October|November|December)"
                          r" [0-9]{1,2},? [0-9]{4})\b", text, re.I)
        start = match.start() if match else None
    if start is None:
        return None
    summary = re.split(r"\bSIGNATURES?\b", text[start:start + 3000], maxsplit=1)[0].strip()
    return {"summary": summary} if len(summary) >= 100 else None


def _sec_excerpt(session, url, doc, cik, deadline):
    from app.data_providers.us_research import _SEC_USER_AGENT

    remaining = deadline - monotonic()
    if remaining <= 0:
        return None
    try:
        with session.get(url, headers={"User-Agent": _SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"},
                         timeout=min(remaining, 5), allow_redirects=False, stream=True) as response:
            response.raise_for_status()
            if response.status_code != 200:
                return None
            body = bytearray()
            for chunk in response.iter_content(8192):
                if monotonic() >= deadline or len(body) + len(chunk) > _MAX_BYTES:
                    return None
                body.extend(chunk)
        form = doc["form"]
        if form in _OWNERSHIP:
            result = _transactions(bytes(body), cik, date.fromisoformat(doc["filing_date"]), form)
        else:
            result = _narrative(bytes(body), cik, form)
    except (requests.Timeout, ValueError, etree.LxmlError):
        # A single unreadable or oversized filing must not trip the SEC data circuit.
        return None
    if not result or monotonic() >= deadline:
        return None
    return {**result, "excerpt_truncated": True, "evidence_depth": "document_excerpt"}


def _candidates(market, documents, company, today):
    if market == "HKStock":
        # Prefer material issuer updates to repetitive changes in outstanding shares.
        indices = sorted(range(len(documents)), key=lambda i: not _MATERIAL.search(str(documents[i].get("headline"))))
        return [(i, documents[i].get("url")) for i in indices[:2]]
    if market != "USStock":
        return []
    selected = []
    for forms in (_ISSUER, _OWNERSHIP, _PERIODIC):
        for i, doc in enumerate(documents):
            if doc.get("form") not in forms:
                continue
            try:
                age = (today - date.fromisoformat(doc["filing_date"])).days
            except (KeyError, ValueError, TypeError):
                continue
            if 0 <= age <= 180 and (url := _archive(doc, company)):
                selected.append((i, url))
                break
    return selected


def _hk_excerpt(session, doc, deadline):
    from pypdf.errors import PyPdfError
    from app.data_providers.asset_events import read_disclosure

    remaining = deadline - monotonic()
    if remaining <= 0:
        return None
    try:
        data = read_disclosure(doc, http=session, timeout=remaining)
    except requests.HTTPError as exc:
        if getattr(exc.response, "status_code", None) not in (404, 410):
            raise
        return None
    except (TimeoutError, requests.Timeout, ValueError, PyPdfError):
        return None
    return {key: data[key] for key in ("summary", "evidence_depth", "excerpt_pages", "document_pages", "excerpt_truncated")
            if key in data}


def enrich_filings(batch, market, documents, company, today):
    """Keep the original index immutable. Every excerpt retains its source event and filing date."""
    result = list(documents)
    hk = market == "HKStock"
    deadline = monotonic() + 25
    with requests.Session() as session:
        for i, url in _candidates(market, documents, company, today):
            doc = documents[i]
            source = ("hkex" if doc.get("source") == "HKEX" else "cninfo_pdf") if hk else "sec"
            key = f"excerpt_{i}"

            def fetch():
                if hk:
                    return _hk_excerpt(session, doc, deadline)
                return _sec_excerpt(session, url, doc, str(company["cik"]).zfill(10), deadline)

            if deadline - monotonic() >= 2:
                cache_key = ("hkex_pdf", doc["event_id"]) if source == "hkex" else ("filing", url, doc.get("revision"))
                excerpt, meta = batch.sources.read(source, cache_key, 3600, fetch)
            else:
                excerpt, meta = None, {"status": "timeout"}
            batch.provenance[key] = {**meta, "provider": source}
            if not excerpt:
                batch.gaps.append(key)
                continue
            enriched = {**doc, **excerpt}
            result[i] = {**enriched, "revision": digest(enriched)}
    return result
