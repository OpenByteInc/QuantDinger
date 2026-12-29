"""Proxy policy for trusted remote model endpoints using Requests."""

import os

import requests

from app.utils.config_loader import load_addon_config
from app.utils.flags import parse_flag


def remote_llm_session() -> requests.Session:
    config = load_addon_config().get("llm", {})
    proxy = str(config.get("proxy_url") or os.getenv("LLM_PROXY_URL", "")).strip()
    inherit = config.get("use_system_proxy", os.getenv("LLM_USE_SYSTEM_PROXY"))
    session = requests.Session()
    session.trust_env = not proxy and parse_flag(inherit)
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    return session


def remote_llm_get(url: str, **kwargs) -> requests.Response:
    with remote_llm_session() as session:
        return session.get(url, **kwargs)
