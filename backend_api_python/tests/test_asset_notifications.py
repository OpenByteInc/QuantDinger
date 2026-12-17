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


@pytest.fixture
def notifier(monkeypatch):
    from unittest.mock import Mock
    from app.services.signal_notifier import SignalNotifier
    channels = Mock()
    for channel in book.REPORT_TARGETS:
        method = "_notify_" + channel
        monkeypatch.setattr(SignalNotifier, method, getattr(channels, method))
    return channels


def test_only_selected_channels_receive_reports(monkeypatch, notifier):
    from unittest.mock import Mock
    from app.services import portfolio_monitor_notifications as routing
    from app.services.asset_overview import insights

    notifier._notify_email.side_effect = RuntimeError()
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


def test_daily_schedule_uses_local_date_and_does_not_bill_retroactively():
    from datetime import datetime
    from app.services.asset_overview import report_schedule as schedule

    def at(raw):
        return int(datetime.fromisoformat(raw + "+00:00").timestamp())

    data = dict(settings(True), op="settings", consent=True, reportTime="07:30", reportTimeZone="Asia/Shanghai")
    state, _ = book.edit(book.empty(), data, set())
    schedule.on_save(book.empty(), state, at("2026-12-16T09:00"))
    assert state["liveReportFrom"] == "2026-12-17"
    assert storage.reports_due(state, snapshot(), "2026-12-16", None) == []
    assert schedule.due_day(state, at("2026-12-16T23:29")) is None
    assert schedule.next_refresh(state, at("2026-12-16T23:29")) == at("2026-12-16T23:30")
    day = schedule.due_day(state, at("2026-12-16T23:30"))
    assert day == "2026-12-17"
    assert storage.reports_due(state, snapshot(), day, None) == [False]
    assert storage.reports_due(state, snapshot(), day, day) == []
    assert schedule.due_day({}, at("2026-12-16T23:30")) == "2026-12-16"
    changed, _ = book.edit(state, dict(data, reportTime="18:00"), set())
    schedule.on_save(state, changed, at("2026-12-17T00:00"))
    assert storage.reports_due(changed, snapshot(), day, day) == []
    for change in [dict(reportTime=t) for t in ("24:00", "6:15", "12:60", None)] + [
            dict(reportTimeZone="No/Zone"), dict(reportTimeZone="../UTC"), dict(reportTimeZone=[])]:
        with pytest.raises(book.Invalid):
            book.edit(state, dict(data, **change), set())


def test_schedule_dst_and_midnight():
    from datetime import datetime
    from app.services.asset_overview.report_schedule import due_day
    state = dict(reportTimeZone="America/New_York", reportTime="02:30")
    assert due_day(state, datetime.fromisoformat("2026-03-08T07:01+00:00").timestamp()) == "2026-03-08"
    state["reportTime"] = "01:30"
    for hour in ("05", "06"):
        assert due_day(state, datetime.fromisoformat(f"2026-11-01T{hour}:31+00:00").timestamp()) == "2026-11-01"
    state["reportTime"] = "23:59"
    assert due_day(state, datetime.fromisoformat("2026-12-17T05:01+00:00").timestamp()) == "2026-12-16"


def test_report_channel_formatting_is_safe_and_readable(monkeypatch, notifier):
    from app.services import portfolio_monitor_notifications as routing
    from app.services.asset_overview import insights, report_format

    targets = dict(telegram="chat", email="mail", discord="server", webhook="url")
    monkeypatch.setattr(routing, "resolve_notification_delivery", lambda *_: {"targets": targets})
    state = dict(reportChannels=[*targets, "browser"], locale="en-US", reportTimeZone="Asia/Shanghai")
    body = "Live · 2026-12-17T00:04:47+00:00\nA & B <script>\n[Orders] 1 < 3\n[Shares]\n@everyone"
    insights.deliver(9, "Live · AI daily report", body, state)
    email = notifier._notify_email.call_args.kwargs
    assert "08:04" in email["body_text"] and "T00:" not in email["body_text"]
    assert "<script>" not in email["body_html"] and "&lt;script&gt;" in email["body_html"]
    assert "Orders</h2>" in email["body_html"] and "Shares\n@everyone" in email["body_text"]
    telegram = notifier._notify_telegram.call_args.kwargs
    assert telegram["parse_mode"] == "HTML" and "<b>Orders</b>" in telegram["text"]
    assert telegram["text"].count("Live") == 1 and "A &amp; B" in telegram["text"]
    assert "Live" not in notifier._notify_browser.call_args.kwargs["message"]
    assert notifier._notify_webhook.call_args.kwargs["payload"]["message"] == body
    discord = notifier._notify_discord.call_args.kwargs["payload"]
    assert discord["event"] == "qd.portfolio_daily" and "@everyone" not in discord["message"]
    long = report_format.telegram("Title", "", [("", "<&" * 5000)])
    assert len(long) <= 3900 and long.endswith("…</b>") and "&am…" not in long


def test_refresh_reserves_after_local_time_and_manual_refresh_never_bills(monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime
    from unittest.mock import Mock
    from app.services.asset_overview import insights

    state = dict(book.empty(), daily=True, reportTime="15:45", reportTimeZone="Asia/Shanghai")
    db = Mock()
    cur = db.cursor.return_value
    for name in ("get_db_connection", "get_db_transaction"):
        monkeypatch.setattr(storage, name, lambda: nullcontext(db))
    monkeypatch.setattr(storage, "history_point", lambda *_: None)
    monkeypatch.setattr(storage, "roll_days", lambda *_: None)
    model = Mock(return_value="Brief")
    notify = Mock()
    monkeypatch.setattr(storage, "generate_report", model)
    monkeypatch.setattr(insights, "notify", notify)
    slot = int(datetime.fromisoformat("2026-12-17T15:45:00+08:00").timestamp())

    def refresh(at, *results, manual=False):
        cur.fetchone.side_effect = results
        monkeypatch.setattr(storage, "snapshot", lambda *_, **__: dict(snapshot(), at=at))
        storage._finish_refresh(1, manual, 9, dict(snapshot={}, version=3), state, [])

    refresh(slot - 30, dict(last_report=""))
    assert cur.execute.call_args.args[1][0] == slot
    refresh(slot, dict(last_report=""), manual=True)
    model.assert_not_called()
    refresh(slot + 10, dict(last_report=""), dict(report={}), dict(user_id=1))
    assert any("SET last_report=" in c.args[0] and c.args[1][0] == "2026-12-17"
               for c in cur.execute.call_args_list)
    refresh(slot + 300, dict(last_report="2026-12-17"))
    model.assert_called_once()
    notify.assert_called_once()


def test_discord_report_uses_daily_embed_not_order_fields(monkeypatch):
    from unittest.mock import Mock
    from app.services import signal_notifier
    monkeypatch.setattr(signal_notifier, "_validate_outbound_http_url", lambda url, **_: (url, None))
    notifier = signal_notifier.SignalNotifier.__new__(signal_notifier.SignalNotifier)
    post = Mock(return_value=(True, ""))
    monkeypatch.setattr(notifier, "_post_discord_embed", post)
    notifier._notify_discord(url="https://discord.com/api/webhooks/test", fallback_text="text",
                             payload={"event": "qd.portfolio_daily", "title": "Report", "message": "Analysis"})
    embed = post.call_args.kwargs["embed"]
    assert embed["title"] == "Report" and embed["description"] == "Analysis" and "fields" not in embed
