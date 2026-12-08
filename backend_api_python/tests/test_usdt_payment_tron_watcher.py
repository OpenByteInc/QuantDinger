from decimal import Decimal
from types import SimpleNamespace

from app.services.usdt_payment.watchers import tron


def test_tron_matches_exact_amount_instead_of_adjacent_suffix(monkeypatch):
    target = 20_004_321
    transfers = [
        {"transaction_id": str(delta), "to": "TestRecipient", "value": str(target + delta)}
        for delta in (-1, 1, 0)
    ]
    transfers.insert(0, {"transaction_id": "CLAIMED", "to": "TestRecipient", "value": str(target)})
    response = SimpleNamespace(status_code=200, json=lambda: {"data": transfers})
    monkeypatch.setattr(tron.requests, "get", lambda *args, **kwargs: response)
    tx, _ = tron.find_incoming("TestRecipient", Decimal("20.004321"), None, {"excluded_tx_hashes": {"claimed"}})
    assert tx is not None
    assert tx.tx_hash == "0"
    assert tx.value_smallest_unit == target
