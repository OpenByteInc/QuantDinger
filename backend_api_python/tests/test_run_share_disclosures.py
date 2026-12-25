import json
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256

import pytest

from app.services import strategy_share as service
from app.services.run_share_details import _review, disclosed_names, position
from app.services.run_share_proof import _canonical, seal


@pytest.mark.parametrize("missing", service.REVIEW_GRANT)
def test_analysis_requires_explicit_grants(missing):
    visible = service.REVIEW_GRANT - {missing}
    if missing == "decisionDetails":
        assert service.preferences(dict(fields=list(visible)))
    else:
        with pytest.raises(ValueError):
            service.preferences(dict(fields=list(visible)))


def test_public_review_projects_only_display_fields():
    entry = dict(state="ready", action="rebalance", at="2026-12-23T11:45:00Z", trigger="initial",
                 outlook="Market momentum.", targets=[["HKStock:01044.HK", 22.3]], minutes=90,
                 rationale=[["HKStock:01044.HK", "Retest support"], ["USStock:TEST", "secret: private"]],
                 watch={"USStock:W": 3}, levels={"USStock:W": {"above": 42}},
                 assessment={"lesson": "Wait for confirmation", "internal": "private"},
                 execution=[dict(symbol="01044.HK", status="filled", filled=500, price=22.4, order_id="private")],
                 notes="private", prompt="private", model="private", ref="private", credits="private")
    view = _review(entry, None)
    assert "private" not in json.dumps(view)
    assert view["changes"] == [{"symbol": "01044.HK", "target": 22.3}]
    assert view["analysis"]["outlook"] == "Market momentum."
    assert view["analysis"]["orders"][0]["filled"] == 500
    assert view["analysis"]["levels"] == [["W", "above", 42]]
    bad = _review(dict(entry, state="failed", issue="provider"), None)
    assert bad["action"] == "failed" and bad["issue"] == "review_provider" and "analysis" not in bad


def test_position_and_execution_reconcile_without_counting_open_pnl_twice():
    holding = dict(symbol="01044.HK", size=500, entry_price=22.4, current_price=21.98, side="long",
                   credential_id=77, unrealized_pnl=999)
    assert position(holding, 49751.58, "HKStock", False) == dict(symbol="01044.HK", side="long", weight=22.09)
    detail = position(holding, 49751.58, "HKStock", True)
    assert detail["marketValue"] == 10990 and detail["quantity"] == 500 and detail["changePct"] == -1.875
    assert detail["unrealizedPnl"] == -210
    assert position(dict(holding, side="short"), 1000, "HKStock", True)["unrealizedPnl"] == 210
    assert position(dict(holding, current_price=None), 1000, "HKStock", True)["unrealizedPnl"] is None
    row = dict(symbol="01044.HK", type="open_long", price=22.4, amount=500, profit=None, value=11200,
               commission_quote=38.42, fee_status="actual", created_at=datetime.now(timezone.utc))
    fill = service._trade(row, True)
    assert fill["grossPnl"] is None and round(fill["netImpact"] + detail["unrealizedPnl"], 2) == -248.42
    assert service._trade(dict(row, type="reduce_long", profit=100), True)["netImpact"] == 61.58
    assert service._trade(dict(row, type="reduce_long"), True)["netImpact"] is None
    assert service._trade(dict(row, fee_status="pending", commission_quote=0), True)["netImpact"] is None


def test_window_carries_public_prefix_and_snapshot_binds_timestamp():
    first = dict(asOf="2026-01-01", referralCode="ref", trades=[{"price": i} for i in range(50, 0, -1)])
    seal(first)
    next_frame = dict(asOf="2026-01-02", referralCode="ref", earlierTrades=True,
                      trades=[{"price": i} for i in range(52, 2, -1)])
    seal(next_frame, first)
    full = dict(asOf="2026-01-02", referralCode="ref", trades=[{"price": i} for i in range(52, 0, -1)])
    seal(full)
    assert next_frame["proof"]["offset"] == 2
    assert next_frame["proof"]["head"] == full["proof"]["head"]
    changed = deepcopy(first)
    changed["asOf"] = "2026-01-03"
    seal(changed)
    assert changed["proof"]["head"] == first["proof"]["head"]
    assert changed["proof"]["digest"] != first["proof"]["digest"]
    changed["trades"].reverse()
    seal(changed)
    assert changed["proof"]["head"] != first["proof"]["head"]
    hidden = dict(asOf="2026-01-01", referralCode="ref")
    seal(hidden)
    assert set(hidden["proof"]) == {"version", "digest"}


def test_catalog_lookup_scopes_names_to_visible_instruments_and_leaves_trade_chain_stable():
    from unittest.mock import Mock

    cur = Mock()
    cur.fetchall.return_value = [
        dict(symbol="01044", name="HENGAN", name_zh="恒安国际", name_en="HENGAN"),
        dict(symbol="00175", name="GEELY", name_zh="吉利汽车", name_en="GEELY"),
    ]
    frame = dict(referralCode="ref", trades=[dict(symbol="01044.HK")], positions=[dict(symbol="1044")],
                 decisions=[dict(changes=[dict(symbol="03690.HK")], analysis=dict(
                     reasons=[["00175.HK", "Test"]], levels=[["00700.HK", "above", 430]],
                     orders=[dict(symbol="00005.HK")], watch=[["00006.HK", 4]]))])
    assert disclosed_names(cur, "HKStock", {}) == {}
    assert disclosed_names(cur, "Crypto", frame) == {}
    cur.execute.assert_not_called()
    names = disclosed_names(cur, "HKStock", frame)
    assert cur.execute.call_args.args[1] == ("HKStock", ["00005", "00006", "00175", "00700", "01044", "03690"])
    assert names["01044.HK"] == names["1044"]
    assert names["1044"]["en"] == "HENGAN"
    assert names["00175.HK"]["zh-CN"] == "吉利汽车"
    assert names["00175.HK"]["zh-TW"] == "吉利汽車"
    assert "03690.HK" not in names
    seal(frame)
    before = frame["proof"]
    frame["symbolNames"] = names
    seal(frame)
    assert frame["proof"]["digest"] != before["digest"]
    assert frame["proof"]["head"] == before["head"]


def test_shared_browser_vector():
    data = dict(asOf="2026-12-24T10:00:00Z", referralCode="rs_test", name="Test ✓",
                trades=[dict(price=22.40, quantity=500, grossPnl=None, fee=38.42),
                        dict(price=0.00000012, quantity=0.000004, fee=0)],
                curve=[[0.0, -0.0, 1e-6, 1e-7, 1e20, 1e21]])
    seal(data)
    assert _canonical(data["curve"]) == "[[0,0,0.000001,1e-7,100000000000000000000,1e+21]]"
    digest = data["proof"].pop("digest")
    assert digest == sha256(_canonical(data).encode()).hexdigest()
