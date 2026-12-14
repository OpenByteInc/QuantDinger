"""Single-origin Agent Gateway transport. No redirects, retries or ambient credentials."""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import ssl
from urllib.parse import urlencode, urlsplit

PREFIX = "/api/agent/v1"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_SECRET_KEYS = {
    "apikey", "secretkey", "passphrase", "secret", "password", "privatekey", "secretaccesskey",
    "accesstoken", "refreshtoken", "bottoken", "webhooksecret", "signingsecret", "token",
    "clientsecret", "telegrambottoken", "telegramtoken", "webhooktoken", "webhooksigningsecret",
    "authorization", "proxyauthorization", "xapikey", "xauthtoken", "webhookheaders", "webhookurl",
    "agenttoken", "tokenhash", "apisecret", "sessioncookie", "cookie", "setcookie",
}


class Failure(Exception):
    def __init__(self, message, exit_code=2, **details):
        super().__init__(message)
        self.exit_code = exit_code
        self.details = details


def sanitize(value):
    if isinstance(value, dict):
        return {
            key: "***" if re.sub("[^a-z0-9]", "", key.lower()) in _SECRET_KEYS else sanitize(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"(?i)(?:qd_agent_|bearer\s+)[^\s\"',}]+", "***", value)
    return value


def _origin(url):
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        if not host or not host.isascii() or port == 0 or parsed.username is not None:
            raise ValueError
        if parsed.path not in ("", "/") or any(ch in url for ch in "?#\\%") or re.search(r"[\s\x00-\x1f]", url):
            raise ValueError
        if parsed.scheme == "http" and host != "localhost" and not ipaddress.ip_address(host).is_loopback:
            raise ValueError
        if parsed.scheme not in ("http", "https"):
            raise ValueError
    except ValueError:
        raise Failure("Set QUANTDINGER_BASE_URL to an HTTPS origin or a local HTTP origin, without a path.") from None
    return parsed.scheme, host, port


def strict_json(text):
    def invalid(value):
        raise ValueError("Non-finite JSON number")

    def number(value):
        result = float(value)
        return result if math.isfinite(result) else invalid(value)

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj

    return json.loads(text, parse_constant=invalid, parse_float=number, object_pairs_hook=unique)


class Gateway:
    def __init__(self, *, public=False):
        self.scheme, self.host, self.port = _origin(os.getenv("QUANTDINGER_BASE_URL", "").strip())
        self.token = "" if public else os.getenv("QUANTDINGER_AGENT_TOKEN", "").strip()
        if not public and not re.fullmatch(r"qd_agent_[a-zA-Z0-9_-]+", self.token):
            raise Failure("Set QUANTDINGER_AGENT_TOKEN to a scoped Agent Token from My Agent / MCP / CLI.")
        try:
            self.timeout = float(os.getenv("QUANTDINGER_TIMEOUT_S", "60"))
            if not 0 < self.timeout <= 3600:
                raise ValueError
        except ValueError:
            raise Failure("QUANTDINGER_TIMEOUT_S must be positive and at most 3600.") from None

    def request(self, path, *, params=None, body=None, key=None, timeout=None):
        url = PREFIX + path
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": "application/json", "User-Agent": "quantdinger-cli"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if key:
            headers["Idempotency-Key"] = key
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        factory = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        conn = factory(self.host, self.port, timeout=min(self.timeout, timeout or self.timeout))
        try:
            conn.request("GET" if body is None else "POST", url, body=content, headers=headers)
            response = conn.getresponse()
            status = response.status
            if 300 <= status < 400:
                raise Failure("Gateway redirect refused. Check QUANTDINGER_BASE_URL.", 3, status=status)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException) as exc:
            reason = "TLS verification failed" if isinstance(exc, ssl.SSLError) else "Gateway connection failed or timed out"
            hint = ". Outcome unknown. Check state and reuse the same key if retrying." if key else "."
            raise Failure(reason + hint, 3) from None
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise Failure("Gateway response exceeds 32 MiB. Request a smaller page or section.", 3)
        try:
            obj = strict_json(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            obj = None
        if not isinstance(obj, dict):
            raise Failure(f"Invalid Gateway JSON (HTTP {status}).", 3, status=status)
        if path == "/health" and status == 200 and obj.get("status") == "ok" and obj.get("service") == "quantdinger-agent-gateway":
            return obj
        code = obj.get("code")
        if not 200 <= status < 300 or type(code) is not int or code != 0 or "data" not in obj:
            message = obj.get("message")
            if not isinstance(message, str) or code in (None, 0) and status < 300:
                message = "Invalid Agent Gateway response"
            if status == 501 and path == "/quick-trade/orders":
                message = "Live order unavailable. Check the server trading switches with 'qd capabilities'."
            elif status >= 500:
                message = "Agent Gateway server error"
            raise Failure(message[:400], 3, status=status, code=code if type(code) is int else None,
                          retriable=obj.get("retriable") is True)
        return obj["data"]
