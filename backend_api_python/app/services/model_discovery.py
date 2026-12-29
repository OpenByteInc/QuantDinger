"""Bounded model discovery for local, operator-configured and public endpoints."""
import ipaddress
import os
import socket
from contextlib import contextmanager
from urllib.parse import quote, unquote, urlsplit

import certifi
import urllib3

from app.services.ai_token_pricing import MeteringError
from app.services.llm_transport import remote_llm_session
from app.services.local_models import is_ollama_base, local_get


def _configured_bases(provider):
    from app.services.llm import LLMProvider, PROVIDER_CONFIGS

    kind = LLMProvider(provider)
    yield PROVIDER_CONFIGS[kind].get("base_url", "")
    yield os.getenv(f"{kind.value.upper()}_BASE_URL", "").strip().rstrip("/")
    if kind == LLMProvider.CUSTOM:
        yield os.getenv("CUSTOM_API_URL", "").strip().rstrip("/")


def _catalog_path(path):
    # Only send origin-form paths to the pinned host. Reject ambiguous separators and traversal.
    if not path:
        return "/models"
    segments = []
    for raw in path.removeprefix("/").split("/"):
        segment = unquote(raw)
        if (segment in {"", ".", ".."} or not segment.isprintable()
                or any(char in segment for char in "/\\%?#:")):
            raise MeteringError("model_discovery_url_required")
        segments.append(quote(segment, safe=""))
    return "/" + "/".join(segments) + "/models"


def _public_target(base):
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or "\\" in base):
        raise MeteringError("model_discovery_url_required")
    path = _catalog_path(parsed.path)
    host = parsed.hostname.encode("idna").decode("ascii")
    port = parsed.port if parsed.port is not None else 443
    if not port or "%" in host or any(ord(c) <= 32 for c in host):
        raise MeteringError("model_discovery_url_required")
    addresses = [ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise MeteringError("model_discovery_url_required")
    return host, port, str(addresses[0]), path


@contextmanager
def _public_catalog(base, headers):
    # Pin the checked address for this request and verify TLS against the original hostname.
    try:
        host, port, address, path = _public_target(base)
        authority = f"[{host}]" if ":" in host else host
        if port != 443:
            authority += f":{port}"
        with urllib3.HTTPSConnectionPool(
            address, port=port, server_hostname=host, assert_hostname=host,
            cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
            timeout=urllib3.Timeout(connect=5, read=20),
        ) as pool:
            with pool.request("GET", path, headers={**headers, "Host": authority},
                              redirect=False, retries=False, preload_content=False) as response:
                yield response.status, response.stream(65536, decode_content=True)
    except (urllib3.exceptions.TimeoutError, TimeoutError):
        raise MeteringError("model_discovery_timeout") from None
    except (OSError, urllib3.exceptions.HTTPError):
        raise MeteringError("model_discovery_network") from None


@contextmanager
def model_catalog_response(channel, headers):
    base = channel["base_url"].rstrip("/")
    provider = channel["provider"]
    options = dict(headers=headers, timeout=(5, 20), stream=True)
    if provider == "ollama" or (provider == "custom" and is_ollama_base(base)):
        with local_get(base + "/models", **options) as response:
            yield response.status_code, response.iter_content(65536)
        return
    configured = next((url for url in _configured_bases(provider) if url and url == base), None)
    if not configured:
        with _public_catalog(base, headers) as result:
            yield result
        return
    with remote_llm_session() as session, session.get(
        configured + "/models", allow_redirects=False, **options
    ) as response:
        yield response.status_code, response.iter_content(65536)
