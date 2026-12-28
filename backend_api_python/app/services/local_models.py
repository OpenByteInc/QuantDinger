"""Local Ollama endpoints shared by model discovery and inference."""
from pathlib import Path

import requests

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
DOCKER_HOSTS = ("host.docker.internal", "ollama")
LOCAL_BASES = frozenset(f"http://{host}:11434/v1" for host in LOOPBACK_HOSTS + DOCKER_HOSTS)


def in_container():
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def ollama_base_url():
    host = "host.docker.internal" if in_container() else "127.0.0.1"
    return f"http://{host}:11434/v1"


def is_ollama_base(url):
    return url.rstrip("/") in LOCAL_BASES


def local_get(url, **kwargs):
    # Never forward local requests to a system proxy or attach .netrc credentials.
    with requests.Session() as session:
        session.trust_env = False
        return session.get(url, allow_redirects=False, **kwargs)
