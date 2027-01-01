"""Bounded public-document reader for research, with pinned public DNS targets."""
from __future__ import annotations

import ipaddress
import socket
import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

import certifi
import urllib3
from bs4 import BeautifulSoup

from app.data_providers.asset_events import extract_disclosure_text, is_disclosure_url


def _is_public_unicast_address(address: str) -> bool:
    if not address or "%" in address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_private
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None and not _is_public_unicast_address(str(ip.ipv4_mapped)):
            return False
        if ip.sixtofour is not None and not _is_public_unicast_address(str(ip.sixtofour)):
            return False
        if ip.teredo is not None and any(not _is_public_unicast_address(str(addr)) for addr in ip.teredo):
            return False
    return True


def public_target(url: str) -> tuple[str, str]:
    if not url or "\\" in url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Only public HTTPS documents are permitted")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Only public HTTPS documents are permitted")
    if parsed.port not in (None, 443):
        raise ValueError("Nonstandard document port")
    host = parsed.hostname.encode("idna").decode("ascii")
    addresses = {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not _is_public_unicast_address(address) for address in addresses):
        raise ValueError("Document host must resolve only to public addresses")
    return host, sorted(addresses)[0]


def document_excerpt(text: str, query: str, limit: int = 14000) -> str:
    if len(text) <= limit or not query:
        return text[:limit]
    terms = list(dict.fromkeys(re.findall(r"[a-zA-Z]{3,}", query.lower())))[:12]
    chunks = [(index, text[index:index + 1800]) for index in range(0, len(text), 1500)]
    ranked = sorted(chunks, key=lambda item: sum(len(re.findall(r"\b" + re.escape(term) + r"\b", item[1], re.I)) for term in terms), reverse=True)
    chosen = sorted(ranked[:7])
    return "\n[... excerpt ...]\n".join(chunk for _, chunk in chosen)[:limit]


def read_public_document(url: str, *, timeout: float = 8.0, max_bytes: int = 5_000_000, query: str = "") -> dict:
    deadline = monotonic() + timeout
    for _ in range(3):
        host, address = public_target(url)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Document deadline exceeded")
        parsed = urlsplit(url)
        pool = urllib3.HTTPSConnectionPool(
            address, port=443, server_hostname=host, assert_hostname=host,
            cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
            timeout=urllib3.Timeout(connect=min(3, remaining), read=remaining),
        )
        response = None
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            response = pool.request("GET", path, headers={"Host": host,
                "User-Agent": "QuantDinger Research support@quantdinger.com"},
                redirect=False, retries=False, preload_content=False)
            if response.status in {301, 302, 303, 307, 308}:
                location = str(response.headers.get("Location") or "").strip()
                if not location:
                    raise ValueError("Document redirect missing location")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f"Document HTTP {response.status}")
            content_type = response.headers.get("Content-Type", "").lower()
            disclosure = is_disclosure_url(url)
            if not disclosure and not any(kind in content_type for kind in ("text/", "json", "xml")):
                raise ValueError("Unsupported document content type")
            body = response.read(max_bytes + 1, decode_content=True)
            if len(body) > max_bytes:
                raise ValueError("Document exceeds size limit")
            if disclosure:
                if not body.startswith(b"%PDF-"):
                    raise ValueError("Invalid disclosure response")
                text = extract_disclosure_text(body, timeout=deadline - monotonic())
                return {"url": url, "title": parsed.path.rsplit("/", 1)[-1], "text": text,
                        "links": [], "truncated": True, "evidence_kind": "document_excerpt"}
            soup = BeautifulSoup(body, "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else host
            for node in soup.select('[hidden], [aria-hidden="true"], [style]'):
                if node.attrs is not None and (node.has_attr("hidden") or node.get("aria-hidden") == "true"
                        or re.search(r"display\s*:\s*none", node.get("style", ""), re.I)):
                    node.decompose()
            for node in soup.find_all(lambda tag: tag.name in {"ix:header", "ix:hidden", "xbrli:context", "xbrli:unit"}):
                node.decompose()
            for node in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                node.decompose()
            links = []
            for anchor in soup.select("a[href]"):
                target = urljoin(url, anchor.get("href", ""))
                if target.startswith("https://") and not target.startswith(url + "#"):
                    links.append({"title": anchor.get_text(" ", strip=True)[:100], "url": target})
                if len(links) >= 30:
                    break
            text = soup.get_text(" ", strip=True)
            return {"url": url, "title": title[:200], "text": document_excerpt(text, query), "links": links,
                    "truncated": len(text) > 14000, "evidence_kind": "document_excerpt"}
        finally:
            if response is not None:
                response.close()
            pool.close()
    raise ValueError("Document redirect limit exceeded")
