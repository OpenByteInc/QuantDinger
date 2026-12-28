"""Local Ollama endpoints shared by model discovery and inference."""
from pathlib import Path
from urllib.parse import urlunsplit

import requests


def _endpoints(scheme, hosts):
    return tuple(urlunsplit((scheme, f"{host}:11434", "/v1", "", "")) for host in hosts)


# Stock Ollama speaks HTTP. Only offer Docker aliases over HTTP inside a container.
_DOCKER_HOSTS = ("host.docker.internal", "ollama")
LOOPBACK_BASES = _endpoints("http", ("127.0.0.1", "localhost", "[::1]"))
DOCKER_HTTP_BASES = _endpoints("http", _DOCKER_HOSTS)
_DOCKER_TLS_BASES = _endpoints("https", _DOCKER_HOSTS)
_LOCAL_BASES = frozenset(LOOPBACK_BASES + DOCKER_HTTP_BASES + _DOCKER_TLS_BASES)


def in_container():
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def ollama_base_urls():
    return (DOCKER_HTTP_BASES if in_container() else ()) + LOOPBACK_BASES + _DOCKER_TLS_BASES


def ollama_base_url():
    return ollama_base_urls()[0]


def is_ollama_base(url):
    # Recognize saved endpoints even after moving the backend out of Docker.
    return url.rstrip("/") in _LOCAL_BASES


def local_session(base_url, headers):
    base = base_url.rstrip("/")
    if base not in ollama_base_urls():
        raise requests.ConnectionError("Local model endpoint is not available in this environment")
    if base in DOCKER_HTTP_BASES and any(key.lower() in {"authorization", "x-goog-api-key"} for key in headers):
        raise requests.ConnectionError("Docker HTTP model endpoints cannot receive credentials")
    session = requests.Session()
    # Do not inherit system proxies or .netrc credentials. Keep TLS verification enabled.
    session.trust_env = False
    return session


def local_get(url, **kwargs):
    base = next((item for item in ollama_base_urls() if item + "/models" == url), None)
    if not base:
        raise requests.ConnectionError("Unknown local model catalog endpoint")
    with local_session(base, kwargs.get("headers") or {}) as session:
        return session.get(base + "/models", allow_redirects=False, **kwargs)
