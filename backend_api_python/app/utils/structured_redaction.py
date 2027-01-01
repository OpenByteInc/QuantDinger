"""Structured secret detection, redaction, and masked-update helpers."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Collection


MASKED_SECRET = "***"

# Keys are stored in separator-free lowercase form so one entry covers snake_case,
# kebab-case, dotted, spaced, and camelCase spellings.
SENSITIVE_KEY_NAMES = frozenset({
    "apikey",
    "secretkey",
    "secret",
    "passphrase",
    "password",
    "privatekey",
    "tradepassword",
    "apisecret",
    "appsecret",
    "encryptedconfig",
    "smscode",
    "accesstoken",
    "refreshtoken",
    "bottoken",
    "webhooksecret",
    "signingsecret",
    "clientsecret",
    "telegrambottoken",
    "telegramtoken",
    "webhooktoken",
    "webhooksigningsecret",
    "authorization",
    "proxyauthorization",
    "xapikey",
    "xauthtoken",
})
SENSITIVE_CONTAINER_KEY_NAMES = frozenset({"webhookheaders"})

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_sensitive_key(key: Any) -> str:
    """Normalize a structured key without losing camelCase equivalence."""
    return _NON_ALNUM_RE.sub("", str(key or "").lower())


def is_sensitive_key(key: Any, *, extra_keys: Collection[str] = ()) -> bool:
    normalized = normalize_sensitive_key(key)
    return normalized in SENSITIVE_KEY_NAMES or normalized in extra_keys


def is_masked_secret(value: Any) -> bool:
    return isinstance(value, str) and value.strip() in {MASKED_SECRET, "<redacted>"}


def _try_parse_json_container(raw: str) -> tuple[bool, Any]:
    try:
        return True, json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False, None


def _split_header_pair(entry: Any) -> tuple[str, Any] | None:
    if isinstance(entry, (list, tuple)) and len(entry) == 2 and isinstance(entry[0], str):
        return entry[0], entry[1]
    return None


def _split_header_line(entry: str) -> tuple[str, str, str] | None:
    name, sep, val = entry.partition(":")
    if sep and name.strip():
        return name, sep, val
    return None


def _redact_container_entry(
    entry: Any,
    *,
    depth: int,
    max_depth: int,
    mask: str,
    extra_keys: Collection[str],
) -> Any:
    pair = _split_header_pair(entry)
    if pair is not None:
        key, val = pair
        if is_sensitive_key(key, extra_keys=extra_keys) and val not in (None, "", False):
            return (key, mask)
        return (
            key,
            redact_structured_secrets(
                val,
                depth=depth + 1,
                max_depth=max_depth,
                mask=mask,
                extra_keys=extra_keys,
            ),
        )
    if isinstance(entry, str):
        if not entry.strip():
            return entry
        line = _split_header_line(entry)
        if line is None:
            return mask
        name, sep, val = line
        if is_sensitive_key(name, extra_keys=extra_keys):
            return f"{name}{sep} {mask}" if val.strip() else entry
        return entry
    return redact_structured_secrets(
        entry,
        depth=depth + 1,
        max_depth=max_depth,
        mask=mask,
        extra_keys=extra_keys,
    )


def _redact_container_sequence(
    item: list | tuple,
    *,
    depth: int,
    max_depth: int,
    mask: str,
    extra_keys: Collection[str],
) -> list | tuple:
    entries = [
        _redact_container_entry(
            entry,
            depth=depth,
            max_depth=max_depth,
            mask=mask,
            extra_keys=extra_keys,
        )
        for entry in item
    ]
    return tuple(entries) if isinstance(item, tuple) else entries


def _redact_mapping_entry(
    key: Any,
    item: Any,
    *,
    depth: int,
    max_depth: int,
    mask: str,
    extra_keys: Collection[str],
) -> Any:
    if is_sensitive_key(key, extra_keys=extra_keys):
        return mask if item not in (None, "", False) else item
    normalized_key = normalize_sensitive_key(key)
    if normalized_key in SENSITIVE_CONTAINER_KEY_NAMES:
        if isinstance(item, str):
            ok, parsed = _try_parse_json_container(item)
            if ok and isinstance(parsed, Mapping):
                redacted = redact_structured_secrets(
                    parsed,
                    depth=depth + 1,
                    max_depth=max_depth,
                    mask=mask,
                    extra_keys=extra_keys,
                )
                return json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
            return mask if item.strip() else item
        if isinstance(item, (list, tuple)):
            return _redact_container_sequence(
                item,
                depth=depth,
                max_depth=max_depth,
                mask=mask,
                extra_keys=extra_keys,
            )
    return redact_structured_secrets(
        item,
        depth=depth + 1,
        max_depth=max_depth,
        mask=mask,
        extra_keys=extra_keys,
    )


def redact_structured_secrets(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = 8,
    mask: str = MASKED_SECRET,
    extra_keys: Collection[str] = (),
) -> Any:
    """Return a copy with credential fields masked, failing closed at depth."""
    if depth > max_depth:
        return mask if isinstance(value, (Mapping, list, tuple)) else value
    if isinstance(value, Mapping):
        return {
            key: _redact_mapping_entry(
                key,
                item,
                depth=depth,
                max_depth=max_depth,
                mask=mask,
                extra_keys=extra_keys,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            redact_structured_secrets(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                mask=mask,
                extra_keys=extra_keys,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            redact_structured_secrets(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                mask=mask,
                extra_keys=extra_keys,
            )
            for item in value
        )
    return value


def _container_entry_contains_secret(
    entry: Any,
    *,
    extra_keys: Collection[str],
    depth: int,
    max_depth: int,
) -> bool:
    pair = _split_header_pair(entry)
    if pair is not None:
        key, val = pair
        if is_sensitive_key(key, extra_keys=extra_keys):
            return val not in (None, "", False)
        return contains_structured_secret(val, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth)
    if isinstance(entry, str):
        if not entry.strip():
            return False
        line = _split_header_line(entry)
        if line is None:
            return True
        name, _sep, val = line
        return is_sensitive_key(name, extra_keys=extra_keys) and bool(val.strip())
    return contains_structured_secret(entry, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth)


def _container_contains_secret(
    item: Any,
    *,
    extra_keys: Collection[str],
    depth: int,
    max_depth: int,
) -> bool:
    if isinstance(item, str):
        if not item.strip():
            return False
        ok, parsed = _try_parse_json_container(item)
        if not ok:
            return True
        if isinstance(parsed, Mapping):
            return contains_structured_secret(parsed, extra_keys=extra_keys, depth=depth, max_depth=max_depth)
        return True
    if isinstance(item, (list, tuple)):
        return any(
            _container_entry_contains_secret(
                entry,
                extra_keys=extra_keys,
                depth=depth,
                max_depth=max_depth,
            )
            for entry in item
        )
    return contains_structured_secret(item, extra_keys=extra_keys, depth=depth, max_depth=max_depth)


def contains_structured_secret(
    value: Any,
    *,
    extra_keys: Collection[str] = (),
    depth: int = 0,
    max_depth: int = 8,
) -> bool:
    if depth > max_depth:
        return isinstance(value, (Mapping, list, tuple)) and bool(value)
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized_key = normalize_sensitive_key(key)
            if is_sensitive_key(key, extra_keys=extra_keys):
                if item not in (None, "", False):
                    return True
            elif normalized_key in SENSITIVE_CONTAINER_KEY_NAMES:
                if _container_contains_secret(
                    item,
                    extra_keys=extra_keys,
                    depth=depth + 1,
                    max_depth=max_depth,
                ):
                    return True
            elif contains_structured_secret(item, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(
            contains_structured_secret(item, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth)
            for item in value
        )
    return False


def _strip_container_entry(
    entry: Any,
    *,
    depth: int,
    max_depth: int,
    extra_keys: Collection[str],
) -> tuple[bool, Any]:
    pair = _split_header_pair(entry)
    if pair is not None:
        key, val = pair
        if is_sensitive_key(key, extra_keys=extra_keys):
            return False, None
        return True, (
            key,
            strip_structured_secrets(
                val,
                extra_keys=extra_keys,
                depth=depth + 1,
                max_depth=max_depth,
            ),
        )
    if isinstance(entry, str):
        if not entry.strip():
            return True, entry
        line = _split_header_line(entry)
        if line is None or is_sensitive_key(line[0], extra_keys=extra_keys):
            return False, None
        return True, entry
    return True, strip_structured_secrets(
        entry,
        extra_keys=extra_keys,
        depth=depth + 1,
        max_depth=max_depth,
    )


def _strip_container_sequence(
    item: list | tuple,
    *,
    depth: int,
    max_depth: int,
    extra_keys: Collection[str],
) -> list | tuple:
    kept = []
    for entry in item:
        keep, cleaned = _strip_container_entry(
            entry,
            depth=depth,
            max_depth=max_depth,
            extra_keys=extra_keys,
        )
        if keep:
            kept.append(cleaned)
    return tuple(kept) if isinstance(item, tuple) else kept


def _strip_sensitive_container(
    item: Any,
    *,
    depth: int,
    max_depth: int,
    extra_keys: Collection[str],
) -> tuple[bool, Any]:
    if isinstance(item, str):
        if not item.strip():
            return True, item
        ok, parsed = _try_parse_json_container(item)
        if ok and isinstance(parsed, Mapping):
            stripped = strip_structured_secrets(
                parsed,
                extra_keys=extra_keys,
                depth=depth,
                max_depth=max_depth,
            )
            return True, json.dumps(stripped, ensure_ascii=False, separators=(",", ":"))
        return False, None
    if isinstance(item, (list, tuple)):
        return True, _strip_container_sequence(
            item,
            depth=depth,
            max_depth=max_depth,
            extra_keys=extra_keys,
        )
    return True, strip_structured_secrets(
        item,
        extra_keys=extra_keys,
        depth=depth + 1,
        max_depth=max_depth,
    )


def _strip_mapping_entry(
    key: Any,
    item: Any,
    *,
    depth: int,
    max_depth: int,
    extra_keys: Collection[str],
) -> tuple[bool, Any]:
    if is_sensitive_key(key, extra_keys=extra_keys):
        return False, None
    if normalize_sensitive_key(key) in SENSITIVE_CONTAINER_KEY_NAMES:
        return _strip_sensitive_container(
            item,
            depth=depth + 1,
            max_depth=max_depth,
            extra_keys=extra_keys,
        )
    return True, strip_structured_secrets(
        item,
        extra_keys=extra_keys,
        depth=depth + 1,
        max_depth=max_depth,
    )


def strip_structured_secrets(
    value: Any,
    *,
    extra_keys: Collection[str] = (),
    depth: int = 0,
    max_depth: int = 8,
) -> Any:
    if isinstance(value, Mapping):
        output: dict[Any, Any] = {}
        for key, item in value.items():
            keep, cleaned = _strip_mapping_entry(
                key,
                item,
                depth=depth,
                max_depth=max_depth,
                extra_keys=extra_keys,
            )
            if keep:
                output[key] = cleaned
        return output
    if isinstance(value, list):
        return [
            strip_structured_secrets(item, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth)
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            strip_structured_secrets(item, extra_keys=extra_keys, depth=depth + 1, max_depth=max_depth)
            for item in value
        )
    return value


def preserve_masked_secrets(
    incoming: Any,
    existing: Any,
    *,
    extra_keys: Collection[str] = (),
) -> Any:
    """Keep stored secrets when an update omits or echoes a redacted value."""
    if not isinstance(incoming, Mapping) or not isinstance(existing, Mapping):
        return incoming

    output = dict(incoming)
    incoming_by_name = {normalize_sensitive_key(key): key for key in incoming}

    for existing_key, existing_value in existing.items():
        normalized = normalize_sensitive_key(existing_key)
        incoming_key = incoming_by_name.get(normalized)

        if normalized in SENSITIVE_CONTAINER_KEY_NAMES:
            if incoming_key is None:
                output[existing_key] = existing_value
                continue
            candidate = output[incoming_key]
            if candidate in (None, "", False) or is_masked_secret(candidate):
                output[incoming_key] = existing_value
                continue
            incoming_headers = _parse_mapping(candidate)
            existing_headers = _parse_mapping(existing_value)
            if incoming_headers is not None and existing_headers is not None:
                preserved = preserve_masked_secrets(
                    incoming_headers,
                    existing_headers,
                    extra_keys=extra_keys,
                )
                output[incoming_key] = (
                    json.dumps(preserved, ensure_ascii=False, separators=(",", ":"))
                    if isinstance(candidate, str)
                    else preserved
                )
            continue

        if is_sensitive_key(existing_key, extra_keys=extra_keys):
            if incoming_key is None:
                if existing_value not in (None, "", False):
                    output[existing_key] = existing_value
                continue
            candidate = output[incoming_key]
            if candidate in (None, "", False) or is_masked_secret(candidate):
                output[incoming_key] = existing_value
            continue

        if incoming_key is not None and isinstance(output[incoming_key], Mapping):
            output[incoming_key] = preserve_masked_secrets(
                output[incoming_key],
                existing_value,
                extra_keys=extra_keys,
            )
            continue

        if incoming_key is None and isinstance(existing_value, Mapping):
            preserved = preserve_masked_secrets({}, existing_value, extra_keys=extra_keys)
            if preserved:
                output[existing_key] = preserved

    return output


def _parse_mapping(value: Any) -> Mapping[Any, Any] | None:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None
