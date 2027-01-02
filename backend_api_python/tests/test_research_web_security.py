"""Security and redirect-handling regression tests for research_web."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services import research_web


@pytest.mark.parametrize(
    "address",
    [
        "224.0.0.1",
        "ff0e::1",
        "64:ff9b::7f00:1",
        "fe80::1%eth0",
        "2606:4700:4700::1111%eth0",
        "::ffff:127.0.0.1",
        "100.64.0.1",
        "0.0.0.0",
        "240.0.0.1",
    ],
)
def test_public_target_blocks_multicast_reserved_scoped_and_special_ips(monkeypatch, address):
    monkeypatch.setattr(
        research_web.socket,
        "getaddrinfo",
        lambda *a, **k: [(None, None, None, None, (address, 443))],
    )
    with pytest.raises(ValueError, match="public"):
        research_web.public_target("https://example.com/filing")


def test_public_target_blocks_mixed_public_and_private_dns_records(monkeypatch):
    monkeypatch.setattr(
        research_web.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (None, None, None, None, ("93.184.216.34", 443)),
            (None, None, None, None, ("10.0.0.1", 443)),
        ],
    )
    with pytest.raises(ValueError, match="public"):
        research_web.public_target("https://example.com/filing")


@pytest.mark.parametrize(
    "url",
    [
        "https://:@example.com/filing",
        "https://@example.com/filing",
        "https://example.com/filing\r\nX-Injected: 1",
        "https://example.com/filing\nX-Injected: 1",
        "https://example.com/filing path",
        "https://example.com\\@127.0.0.1/filing",
    ],
)
def test_public_target_blocks_empty_userinfo_and_control_characters(monkeypatch, url):
    monkeypatch.setattr(
        research_web.socket,
        "getaddrinfo",
        lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    with pytest.raises(ValueError, match="public HTTPS"):
        research_web.public_target(url)


def test_read_public_document_fails_fast_when_redirect_missing_location(monkeypatch):
    monkeypatch.setattr(research_web, "public_target", lambda url: ("example.com", "93.184.216.34"))
    pool = MagicMock()
    monkeypatch.setattr(research_web.urllib3, "HTTPSConnectionPool", pool)
    response = pool.return_value.request.return_value
    response.status = 302
    response.headers = {}

    with pytest.raises(ValueError, match="missing location"):
        research_web.read_public_document("https://example.com/start")

    assert pool.return_value.request.call_count == 1


def test_read_public_document_allows_valid_public_https_redirect(monkeypatch):
    targets = []

    def fake_target(url: str):
        targets.append(url)
        return ("docs.example.com", "93.184.216.34")

    monkeypatch.setattr(research_web, "public_target", fake_target)
    pool = MagicMock()
    monkeypatch.setattr(research_web.urllib3, "HTTPSConnectionPool", pool)

    redirect_resp = MagicMock()
    redirect_resp.status = 301
    redirect_resp.headers = {"Location": "/final-report"}

    ok_resp = MagicMock()
    ok_resp.status = 200
    ok_resp.headers = {"Content-Type": "text/html; charset=utf-8"}
    ok_resp.read.return_value = b"<html><head><title>Filing</title></head><body><p>Verified filing text.</p></body></html>"

    pool.return_value.request.side_effect = [redirect_resp, ok_resp]

    doc = research_web.read_public_document("https://docs.example.com/initial")
    assert targets == ["https://docs.example.com/initial", "https://docs.example.com/final-report"]
    assert doc["url"] == "https://docs.example.com/final-report"
    assert "Verified filing text." in doc["text"]
