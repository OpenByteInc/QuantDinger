"""Reproducible commitments to already public data. No claim of independent attestation."""
from decimal import Decimal
from hashlib import sha256
import json
import math

VERSION = "qd-run-sha256-v1"
TRADE_WINDOW = 50


def _canonical(value):
    """Compact sorted JSON using the browser's shortest round-trip number format."""
    if isinstance(value, dict):
        return "{" + ",".join(_canonical(k) + ":" + _canonical(value[k]) for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_canonical, value)) + "]"
    if type(value) in (int, float):
        n = float(value)
        if not math.isfinite(n):
            raise ValueError("Invalid snapshot number")
        if not n:
            return "0"
        if 1e-6 <= abs(n) < 1e21:
            return format(Decimal(repr(n)), "f").removesuffix(".0")
        return repr(n).replace("e-0", "e-")
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _hash(value):
    return sha256(_canonical(value).encode("utf-8")).hexdigest()


def _advance(head, offset, rows):
    for seq, trade in enumerate(rows, offset + 1):
        head = _hash([VERSION, seq, head, trade])
    return head


def seal(frame, previous=None):
    """Carry the chain across a rolling window only when its public overlap is intact."""
    proof = {"version": VERSION}
    if "trades" in frame:
        rows = frame["trades"][::-1]
        offset, anchor = 0, _hash([VERSION, frame["referralCode"]])
        old = previous or {}
        prior = old.get("proof") or {}
        if (frame.get("earlierTrades") and prior.get("version") == VERSION
                and old.get("referralCode") == frame["referralCode"] and "head" in prior):
            before = old["trades"][::-1]
            for start in range(len(before)):
                if before[start:] == rows[:len(before) - start]:
                    anchor = _advance(prior["anchor"], prior["offset"], before[:start])
                    offset = prior["offset"] + start
                    break
        proof.update(offset=offset, anchor=anchor, head=_advance(anchor, offset, rows))
    frame["proof"] = proof
    proof["digest"] = _hash(frame)
