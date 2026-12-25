"""Store unchanged public history once across delayed, immutable snapshots."""
from hashlib import sha256
import json

from app.services.run_share_proof import seal


def pack_history(cur, sid, frame):
    # Chunk from the oldest end so appends only change the final block.
    blocks = {}
    keys = []
    for field in ("trades", "curve"):
        rows = frame.get(field, [])
        history = rows[::-1] if field == "trades" else rows[:-1]
        for start in range(0, len(history), 512):
            part = {field: history[start:start + 512]}
            payload = json.dumps(part, separators=(",", ":"), allow_nan=False)
            digest = sha256(payload.encode()).hexdigest()
            keys.append(digest)
            blocks[digest] = payload
    if not keys:
        seal(frame)
        return

    identity = [frame["referralCode"], "trades" in frame, "curve" in frame, keys]
    frame["historyId"] = sha256(json.dumps(identity).encode()).hexdigest()
    # Hash the exact reconstructed public JSON, never the internal storage layout.
    seal(frame)
    frame["_blocks"] = keys
    if "trades" in frame:
        frame["trades"] = []
    if "curve" in frame:
        frame["curve"] = frame["curve"][-1:]

    cur.execute("SELECT digest FROM qd_run_public_blocks WHERE strategy_id=%s AND digest=ANY(%s)",
                (sid, list(blocks)))
    for row in cur.fetchall():
        blocks.pop(row["digest"])
    if blocks:
        cur.executemany("""INSERT INTO qd_run_public_blocks(strategy_id, digest, payload)
                           VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                        [(sid, digest, payload) for digest, payload in blocks.items()])


def unpack_history(frame, blocks, history):
    keys = frame.pop("_blocks", None)
    if not keys:
        return
    if history and history == frame["historyId"]:
        frame["reuseHistory"] = True
        return
    if len(blocks) != len(keys) or not all(blocks):
        raise ValueError("Incomplete public history")
    if "trades" in frame:
        frame["trades"] = [row for part in reversed(blocks) for row in reversed(part.get("trades", []))]
    if "curve" in frame:
        frame["curve"] = [row for part in blocks for row in part.get("curve", [])] + frame["curve"]
