"""Hash public run snapshots and verify downloaded files offline with Python alone."""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import math

VERSION = "qd-run-sha256-v1"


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


def verify_export(frame):
    """Check the exported frame without connecting to an API or a database."""
    proof = frame["proof"]
    meta = {k: v for k, v in proof.items() if k != "digest"}
    if meta["version"] != VERSION or _hash({**frame, "proof": meta}) != proof["digest"]:
        raise ValueError("Snapshot digest mismatch")
    if "trades" not in frame:
        if "head" in meta:
            raise ValueError("Missing trades")
        return
    offset, anchor = meta["offset"], meta["anchor"]
    if type(offset) is not int or offset < 0 or (offset and not frame.get("earlierTrades")):
        raise ValueError("Invalid trade offset")
    if not offset and anchor != _hash([VERSION, frame["referralCode"]]):
        raise ValueError("Invalid trade anchor")
    if _advance(anchor, offset, reversed(frame["trades"])) != meta["head"]:
        raise ValueError("Trade chain mismatch")


def verify_history(saved, latest):
    """New fills are prepended. Every previously published fill must remain in order."""
    verify_export(saved)
    verify_export(latest)
    if (saved["referralCode"] != latest["referralCode"] or not saved.get("trades")
            or "trades" not in latest or latest.get("earlierTrades")
            or datetime.fromisoformat(saved["asOf"]) > datetime.fromisoformat(latest["asOf"])):
        raise ValueError("Need comparable snapshots and a full current history")
    old, new = saved["trades"], latest["trades"]
    if saved.get("earlierTrades"):
        matches = any(new[i:i + len(old)] == old for i, row in enumerate(new) if row == old[0])
    else:
        matches = new[-len(old):] == old
    if not matches:
        raise ValueError("Published trade history differs")
    return len(old)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("saved", type=Path)
    parser.add_argument("latest", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        first = json.loads(args.saved.read_text(encoding="utf-8"))
        if args.latest:
            count = verify_history(first, json.loads(args.latest.read_text(encoding="utf-8")))
            print(f"Both snapshots verified. {count} previously saved trades match.")
        else:
            verify_export(first)
            print("Snapshot verified", first["proof"]["digest"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        parser.error(str(error))
