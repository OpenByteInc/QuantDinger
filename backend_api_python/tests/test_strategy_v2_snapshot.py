import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.services.strategy_v2.snapshot import MarketDataSnapshotStore, canonical_frame_bytes


def test_snapshot_round_trip_is_content_addressed_and_exact(tmp_path):
    index = pd.date_range("2026-01-01", periods=3, freq="4h")
    frame = pd.DataFrame({
        "open": [100.1, 101.2, 102.3],
        "high": [101.1, 102.2, 103.3],
        "low": [99.1, 100.2, 101.3],
        "close": [100.8, 101.9, 102.7],
        "volume": [10.0, 11.0, 12.0],
    }, index=index)
    store = MarketDataSnapshotStore(tmp_path)

    first = store.save(frame)
    second = store.save(frame.copy())
    restored = store.load(first["snapshotId"])

    assert first == second
    assert canonical_frame_bytes(restored) == canonical_frame_bytes(frame)
    assert len(list(tmp_path.glob("*.json.gz"))) == 1


def test_concurrent_saves_of_same_data_are_atomic(tmp_path, monkeypatch):
    from app.services.strategy_v2 import snapshot

    data = pd.DataFrame({name: [10.] for name in ('open', 'high', 'low', 'close', 'volume')},
                        index=pd.to_datetime(['2026-01-05']).as_unit('ns'))
    store = MarketDataSnapshotStore(tmp_path)
    ready = Barrier(2)
    replace = snapshot.os.replace

    def simultaneous_publish(source, target):
        ready.wait(timeout=10)
        replace(source, target)

    monkeypatch.setattr(snapshot.os, 'replace', simultaneous_publish)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: store.save(data), range(2)))
    assert results[0] == results[1]
    pd.testing.assert_frame_equal(store.load(results[0]['snapshotId']), data)
    assert len(list(tmp_path.iterdir())) == 1
