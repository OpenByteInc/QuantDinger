import pytest

from app.services.asset_overview import book, storage


def settings(daily=False, **values):
    return dict(dict(daily=daily, alerts=False, syncAlerts=False, threshold=30), **values)


def snapshot():
    return dict(accounts=[dict(id="a", name="A", paper=False, total=100),
                          dict(id="b", name="B", paper=True, total=100)],
                alerts=["stock:A"], missing=[], paper=dict(alerts=["stock:B"], missing=[]))


def test_independent_settings_and_consent():
    state = book.empty()
    payload = dict(settings(), op="settings", paperNotifications=settings(True, alerts=True, threshold=10))
    with pytest.raises(book.Invalid):
        book.edit(state, payload, set())
    state, _ = book.edit(state, dict(payload, consent=True), set())
    assert not state["daily"] and not state["alerts"]
    assert book.notifications(state, True) == payload["paperNotifications"]
    state, _ = book.edit(state, dict(settings(), op="settings"), set())
    assert book.notifications(state, True)["daily"]
    with pytest.raises(book.Invalid):
        book.edit(state, dict(payload, daily=True), set())
    for invalid in (None, {}, settings("true"), settings(threshold=101), settings(syncAlerts=1)):
        with pytest.raises(book.Invalid):
            book.edit(state, dict(payload, paperNotifications=invalid), set())
    state, _ = book.edit(state, dict(payload, paperNotifications=settings()), set())
    assert not book.notifications(state, True)["daily"]


def test_each_scope_reserves_one_attempt_per_utc_day():
    state = dict(book.empty(), daily=True)
    fresh = snapshot()
    day = "2026-12-13"
    assert storage.reports_due(state, fresh, day, None) == [False]
    state["paperNotifications"] = settings(True)
    assert storage.reports_due(state, fresh, day, day) == [True]
    state["paperLastReport"] = day
    assert storage.reports_due(state, fresh, day, day) == []
    assert storage.reports_due(state, fresh, day, None) == [False]
    assert storage.reports_due(state, fresh, "2026-12-14", day) == [False, True]
    fresh["missing"] = ["a"]
    fresh["paper"]["missing"] = ["b"]
    assert storage.reports_due(state, fresh, "2026-12-14", day) == []
    fresh["accounts"].append(dict(id="c", paper=True, total=60))
    assert storage.reports_due(state, fresh, "2026-12-14", day) == [True]


@pytest.mark.parametrize("raw", ["", None, " ", "null", "[]", "bad json", '{"default_channels": 2}'])
def test_first_overview_load_with_unconfigured_profile(monkeypatch, raw):
    from contextlib import nullcontext
    from unittest.mock import Mock

    db = Mock()
    cur = db.cursor.return_value
    cur.fetchone.side_effect = [None, {"email": "", "notification_settings": raw}]
    cur.fetchall.return_value = []
    monkeypatch.setattr(storage, "get_db_connection", lambda: nullcontext(db))
    result = storage.load(7, include_events=False)
    assert not result["pending"] and not result["needsSync"] and not result["busy"]
    assert result["version"] == 0 and result["config"] == book.empty()
    assert result["delivery"] == {"available": ["browser"], "selected": ["browser"]}
    assert not result["snapshot"] and not result["credentials"]


def test_report_channels_are_explicit_and_scoped_to_the_user():
    from unittest.mock import Mock

    settings_row = {"default_channels": ["telegram", "webhook"], "telegram_chat_id": "private"}
    cur = Mock()
    cur.fetchone.return_value = dict(email="private@example.org", notification_settings=settings_row)
    assert storage.delivery_options(cur, 7, {}) == {
        "available": ["browser", "email", "telegram"], "selected": ["browser", "telegram"]}
    cur.execute.assert_called_once_with("SELECT email, notification_settings FROM qd_users WHERE id=%s", (7,))
    data = dict(settings(), op="settings", reportChannels=["email", "email"])
    state, _ = book.edit(book.empty(), data, set())
    assert book.report_channels(state, settings_row) == ["email"]
    state, _ = book.edit(state, dict(data, reportChannels=[]), set())
    assert book.report_channels(state, settings_row) == []
    for bad in (None, "email", ["unsupported"], [{"url": "x"}]):
        with pytest.raises(book.Invalid):
            book.edit(state, dict(data, reportChannels=bad), set())


def test_only_selected_channels_receive_reports(monkeypatch):
    from unittest.mock import Mock
    from app.services import portfolio_monitor_notifications as routing, signal_notifier
    from app.services.asset_overview import insights

    notifier = Mock()
    notifier._notify_email.side_effect = RuntimeError()
    monkeypatch.setattr(signal_notifier, "SignalNotifier", lambda: notifier)
    resolve = Mock(return_value={"channels": ["browser", "email", "phone"],
                                 "targets": {"email": "address", "phone": "number", "webhook": "endpoint"}})
    monkeypatch.setattr(routing, "resolve_notification_delivery", resolve)
    insights.deliver(7, "report", "body", {"reportChannels": []})
    resolve.assert_not_called()
    insights.deliver(7, "report", "body", {"reportChannels": ["email", "phone", "discord"]})
    notifier._notify_email.assert_called_once()
    notifier._notify_phone.assert_called_once()
    notifier._notify_browser.assert_not_called()
    notifier._notify_webhook.assert_not_called()
    notifier._notify_discord.assert_not_called()
    insights.deliver(7, "report", "body", {"reportChannels": ["browser", "webhook"]})
    notifier._notify_browser.assert_called_once()
    notifier._notify_webhook.assert_called_once()


def test_snapshot_reuse_requires_current_version_and_no_valuation_change():
    state = dict(book.empty(), accounts=[dict(id="x", name="Renamed", group="Group")])
    def current():
        return dict(version=3, snapshot=dict(version=3, at=101, accounts=[
            dict(id="x", name="Old", rows=[dict(id="p")], total=12)]))
    for op in ("settings", "targets", "rename"):
        cached = storage.reuse_snapshot(current(), state, dict(op=op, id="x"))
        assert cached["version"] == 4 and cached["at"] == 101
        assert cached["accounts"][0]["total"] == 12
        if op == "rename":
            assert cached["accounts"][0]["name"] == "Renamed"
            assert cached["accounts"][0]["rows"][0]["group"] == "Group"
        assert storage.reuse_snapshot(dict(current(), version=4), state, dict(op=op)) is None
    for op in ("save", "import", "toggle", "flow", "delete"):
        assert storage.reuse_snapshot(current(), state, dict(op=op)) is None
