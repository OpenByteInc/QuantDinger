"""Observe actual Requests proxy selection without opening a socket."""

import os
from unittest.mock import patch

import pytest
import requests

from app.services import model_discovery
from app.services.llm import LLMService
from app.services.llm_transport import remote_llm_get
from app.utils import config_loader


BASE = "https://model.invalid/v1"
SYSTEM = "http://system.invalid:8100"
EXPLICIT = "http://explicit.invalid:8101"


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def send(session, request, **kwargs):
        calls.append((request.method, session.trust_env, requests.utils.select_proxy(request.url, kwargs["proxies"])))
        response = requests.Response()
        response.url = request.url
        response.status_code = 200
        response._content = b'{"data":[]}'
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(config_loader, "_config_cache", None)
    monkeypatch.setattr(config_loader, "_load_env_files_once", lambda: None)
    monkeypatch.setattr(model_discovery, "_configured_bases", lambda provider: [BASE])
    with patch.dict(os.environ, {"HTTPS_PROXY": SYSTEM, "PROXY_URL": SYSTEM}, clear=True):
        yield calls


def post(base, stream):
    service = object.__new__(LLMService)
    with service._llm_post(
        base + "/chat/completions", headers={}, json_payload={}, timeout=1, stream=stream
    ) as response:
        if stream:
            response._quantdinger_llm_session.close()


@pytest.mark.parametrize("inherit,proxy,expected", [
    ("", "", None),
    ("false", "", None),
    ("0", "", None),
    (" ON ", "", SYSTEM),
    ("false", EXPLICIT, EXPLICIT),
    ("true", EXPLICIT, EXPLICIT),
])
def test_proxy_policy_applies_to_regular_streaming_and_configured_gets(sent, inherit, proxy, expected):
    os.environ.update(LLM_USE_SYSTEM_PROXY=inherit, LLM_PROXY_URL=proxy)
    post(BASE, False)
    post(BASE, True)
    remote_llm_get(BASE + "/models", timeout=1)
    channel = {"base_url": BASE, "provider": "openai"}
    with model_discovery.model_catalog_response(channel, {}) as (status, chunks):
        assert status == 200
        assert b"".join(chunks) == b'{"data":[]}'
    assert sent == [(method, expected == SYSTEM, expected) for method in ("POST", "POST", "GET", "GET")]


def test_local_models_always_bypass_both_proxies(sent):
    os.environ.update(LLM_USE_SYSTEM_PROXY="true", LLM_PROXY_URL=EXPLICIT, HTTP_PROXY=SYSTEM)
    post("http://127.0.0.1:11434/v1", False)
    assert sent == [("POST", False, None)]
