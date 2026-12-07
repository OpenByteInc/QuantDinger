import socket

import pytest

from app.services import signal_notifier as notifier_module
from app.services.signal_notifier import (
    SignalNotifier,
    _detect_webhook_dialect,
    _validate_outbound_http_url,
)


class _Response:
    status_code = 200
    text = "{}"


def _public_dns(*_args, **_kwargs):
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("93.184.216.34", 443),
        )
    ]


def test_outbound_webhook_rejects_private_and_loopback_addresses(monkeypatch):
    monkeypatch.delenv("SIGNAL_WEBHOOK_ALLOW_PRIVATE_HOSTS", raising=False)
    monkeypatch.setattr(
        notifier_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 80))
        ],
    )

    validated, error = _validate_outbound_http_url("http://localhost/internal")

    assert validated == ""
    assert error == "webhook_private_address_blocked"


def test_outbound_webhook_rejects_embedded_credentials(monkeypatch):
    monkeypatch.setattr(notifier_module.socket, "getaddrinfo", _public_dns)

    validated, error = _validate_outbound_http_url("https://user:password@example.com/hook")

    assert validated == ""
    assert error == "webhook_credentials_not_allowed"


def test_vendor_detection_requires_real_hostname_and_path():
    assert _detect_webhook_dialect("https://discord.com/api/webhooks/1/token") == "discord"
    assert _detect_webhook_dialect("https://discord.com.attacker.example/api/webhooks/1/token") == "generic"
    assert _detect_webhook_dialect("https://attacker.example/discord.com/api/webhooks/1") == "generic"


def test_webhook_delivery_blocks_private_target_before_request(monkeypatch):
    monkeypatch.delenv("SIGNAL_WEBHOOK_ALLOW_PRIVATE_HOSTS", raising=False)
    monkeypatch.setattr(
        notifier_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.7", 443))
        ],
    )

    def unexpected_post(*_args, **_kwargs):
        raise AssertionError("private webhook must not be requested")

    monkeypatch.setattr(notifier_module.requests, "post", unexpected_post)

    ok, error = SignalNotifier()._notify_webhook(
        url="https://internal.example/hook",
        payload={"event": "test"},
    )

    assert not ok
    assert error == "webhook_private_address_blocked"


def test_webhook_delivery_disables_redirects(monkeypatch):
    monkeypatch.setattr(notifier_module.socket, "getaddrinfo", _public_dns)
    calls = []

    def capture_post(*args, **kwargs):
        calls.append((args, kwargs))
        return _Response()

    monkeypatch.setattr(notifier_module.requests, "post", capture_post)

    ok, error = SignalNotifier()._notify_webhook(
        url="https://example.com/hook",
        payload={"event": "test"},
    )

    assert ok
    assert error == ""
    assert calls[0][1]["allow_redirects"] is False


def test_discord_channel_rejects_lookalike_host(monkeypatch):
    monkeypatch.setattr(notifier_module.socket, "getaddrinfo", _public_dns)

    ok, error = SignalNotifier()._notify_discord(
        url="https://discord.com.attacker.example/api/webhooks/1/token",
        payload={"event": "test"},
        fallback_text="test",
    )

    assert not ok
    assert error == "webhook_host_not_allowed"


@pytest.mark.parametrize(
    ("channel", "url", "status_code", "body", "public_error"),
    [
        ("webhook", "https://open.feishu.cn/hook", 200, '{"code": 1, "msg": "private-provider-detail"}', "vendor_error"),
        ("webhook", "https://example.com/hook", 400, "private-provider-detail", "http_400"),
        ("discord", "https://discord.com/api/webhooks/1/sample", 400, "private-provider-detail", "http_400"),
    ],
)
def test_delivery_reports_safe_error_without_logging_provider_details(
    monkeypatch, caplog, channel, url, status_code, body, public_error,
):
    response = _Response()
    response.status_code = status_code
    response.text = body
    monkeypatch.setattr(notifier_module.socket, "getaddrinfo", _public_dns)
    monkeypatch.setattr(notifier_module.requests, "post", lambda *args, **kwargs: response)

    with caplog.at_level("INFO", logger=notifier_module.__name__):
        result = SignalNotifier()._deliver_channels(
            strategy_id=17, symbol="AAPL", signal_type="open_long",
            cfg={"targets": {channel: url, "webhook_headers": {"X-Private-Header": "sample-value"}}},
            channels=[channel], payload={"event": "qd.profile_test"}, rendered={},
        )

    assert result == {channel: {"ok": False, "error": public_error}}
    assert "strategy_id=17" in caplog.text
    assert "private-provider-detail" not in caplog.text
    assert "X-Private-Header" not in caplog.text


def test_webhook_connection_failure_does_not_log_transport_details(monkeypatch, caplog):
    monkeypatch.setattr(notifier_module.socket, "getaddrinfo", _public_dns)

    def fail_connection(*args, **kwargs):
        raise notifier_module.requests.exceptions.ConnectionError("private-transport-detail")

    monkeypatch.setattr(notifier_module.requests, "post", fail_connection)

    result = SignalNotifier()._notify_webhook(url="https://example.com/hook", payload={})

    assert result == (False, "connection_error")
    assert "webhook.connection_error" in caplog.text
    assert "private-transport-detail" not in caplog.text
