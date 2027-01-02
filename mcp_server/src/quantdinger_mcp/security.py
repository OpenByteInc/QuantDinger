"""Client-side safety rails for the QuantDinger MCP server."""
from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from typing import Any

import httpx

# Keep in sync with backend `agent_v1/_security.py`.
MAX_INDICATOR_CODE_BYTES = 512 * 1024
_MAX_STREAM_ERROR_BYTES = 8192

_SECRET_KEYS = frozenset({
    "apikey", "secretkey", "passphrase", "secret", "password", "privatekey",
    "tradepassword", "apisecret", "appsecret", "encryptedconfig", "smscode",
    "accesstoken", "refreshtoken", "bottoken", "webhooksecret",
    "signingsecret", "clientsecret", "telegrambottoken", "telegramtoken",
    "webhooktoken", "webhooksigningsecret", "authorization",
    "proxyauthorization", "xapikey", "xauthtoken",
})
_SECRET_CONTAINER_KEYS = frozenset({"webhookheaders"})


def assert_code_size(code: str, *, label: str = "Code") -> None:
    if len((code or "").encode("utf-8")) > MAX_INDICATOR_CODE_BYTES:
        raise ValueError(
            f"{label} exceeds {MAX_INDICATOR_CODE_BYTES // 1024} KiB MCP limit"
        )


def assert_indicator_code_size(code: str) -> None:
    assert_code_size(code, label="Indicator code")


def assert_json_dict(name: str, value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value


def redact_secrets(value: Any, *, depth: int = 0, max_depth: int = 6) -> Any:
    if depth > max_depth:
        return "***"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            normalized_key = re.sub(r"[^a-z0-9]+", "", key.lower())
            if normalized_key in _SECRET_KEYS and v not in (None, "", False):
                out[key] = "***"
            elif normalized_key in _SECRET_CONTAINER_KEYS and isinstance(v, str):
                try:
                    parsed = json.loads(v)
                except (ValueError, RecursionError):
                    out[key] = "***" if v.strip() else v
                else:
                    if isinstance(parsed, Mapping):
                        out[key] = json.dumps(
                            redact_secrets(parsed, depth=depth + 1, max_depth=max_depth),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    else:
                        out[key] = "***"
            elif normalized_key in _SECRET_CONTAINER_KEYS and v is not None and not isinstance(v, Mapping):
                out[key] = "***"
            elif isinstance(v, Mapping):
                out[key] = redact_secrets(v, depth=depth + 1, max_depth=max_depth)
            elif isinstance(v, list):
                out[key] = [
                    redact_secrets(item, depth=depth + 1, max_depth=max_depth)
                    for item in v
                ]
            else:
                out[key] = v
        return out
    if isinstance(value, list):
        return [redact_secrets(item, depth=depth + 1, max_depth=max_depth) for item in value]
    return value


def parse_sse_chunk(text: str) -> list[tuple[str, Any]]:
    """Parse one or more SSE frames from a text chunk."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    frames: list[tuple[str, Any]] = []
    for block in normalized.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, sep, value = line.partition(":")
            if not sep:
                continue
            value = value.removeprefix(" ")
            if field == "event":
                event_name = value.strip() or event_name
            elif field == "data":
                data_lines.append(value)
        if not data_lines:
            continue
        event = event_name or "message"
        raw_data = "\n".join(data_lines)
        try:
            payload = json.loads(raw_data)
        except Exception:
            payload = raw_data
        frames.append((event, payload))
    return frames


def _stream_error_body(resp: httpx.Response) -> Any:
    # Only return complete structured errors that can be redacted.
    data = next(resp.iter_bytes(chunk_size=_MAX_STREAM_ERROR_BYTES + 1), b"")
    if len(data) > _MAX_STREAM_ERROR_BYTES:
        return "***"
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        return "***"
    return redact_secrets(body) if isinstance(body, (dict, list)) else "***"


def consume_job_stream(
    client: httpx.Client,
    path: str,
    *,
    since_seq: int = 0,
    max_events: int = 200,
    max_seconds: float = 300.0,
) -> dict[str, Any]:
    """Read job SSE until `result` or safety limits are hit."""
    params = {"since": int(since_seq)} if since_seq else None
    events: list[dict[str, Any]] = []
    result: dict[str, Any] | None = None
    truncated = False
    started = time.monotonic()

    with client.stream("GET", path, params=params) as resp:
        if resp.status_code >= 400:
            return {
                "error": True,
                "status": resp.status_code,
                "body": _stream_error_body(resp),
                "events": events,
            }

        buffer = ""
        pending_cr = ""

        def _consume_frames(frames: list[tuple[str, Any]]) -> bool:
            nonlocal result, truncated
            for event, payload in frames:
                events.append({"event": event, "data": payload})
                if event == "result":
                    result = payload if isinstance(payload, dict) else {"value": payload}
                if len(events) >= max_events and result is None:
                    truncated = True
                    return True
                if result is not None:
                    return True
            return False

        for chunk in resp.iter_text():
            if time.monotonic() - started > max_seconds:
                truncated = True
                break
            if not chunk:
                continue
            combined = pending_cr + chunk
            if combined.endswith("\r"):
                pending_cr = "\r"
                combined = combined[:-1]
            else:
                pending_cr = ""
            buffer += combined.replace("\r\n", "\n").replace("\r", "\n")
            while "\n\n" in buffer:
                part, buffer = buffer.split("\n\n", 1)
                if _consume_frames(parse_sse_chunk(part)):
                    break
            if truncated or result is not None:
                break

        if not truncated and result is None:
            if pending_cr:
                buffer += "\n"
            if buffer.strip():
                _consume_frames(parse_sse_chunk(buffer))

    return {
        "events": events,
        "result": result,
        "truncated": truncated,
        "event_count": len(events),
    }


def poll_job_until_terminal(
    get_job_fn,
    job_id: str,
    *,
    timeout_s: float = 300.0,
    interval_s: float = 2.0,
) -> dict[str, Any]:
    """Poll job snapshot until terminal status or timeout."""
    deadline = time.monotonic() + max(1.0, timeout_s)
    last: Any = None
    while time.monotonic() < deadline:
        last = get_job_fn(job_id)
        if isinstance(last, dict) and last.get("error"):
            return last
        status = (last or {}).get("status") if isinstance(last, dict) else None
        if status in ("succeeded", "failed", "cancelled"):
            return {"job": last, "timed_out": False}
        time.sleep(max(0.5, interval_s))
    return {"job": last, "timed_out": True}
