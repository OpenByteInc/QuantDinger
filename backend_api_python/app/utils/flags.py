"""Boolean values at environment and JSON boundaries, never authorization checks."""

from collections.abc import Mapping


def _flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return value == 1
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in {"true", "1", "on", "yes"}:
            return True
        if token in {"false", "0", "off", "no"}:
            return False
    return None


def parse_flag(value: object, *, default: bool = False) -> bool:
    result = _flag(value)
    return default if result is None else result


def read_flag(fields: Mapping, name: str, *aliases: str, default: bool = False) -> bool:
    """Use the default only when absent. Reject malformed or conflicting input."""
    values = {_flag(fields[key]) for key in (name, *aliases) if key in fields}
    if None in values or len(values) > 1:
        raise ValueError(f"Invalid or conflicting boolean for {name}")
    return next(iter(values), default)
