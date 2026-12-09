"""Visibility checks must precede every generated preview response."""
import base64
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from flask import Flask

from app.routes import indicator
from app.services.indicator_preview_storage import save_indicator_preview


@pytest.fixture
def preview(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICATOR_PREVIEW_DIR", str(tmp_path))
    url, path = save_indicator_preview(
        user_id=7, indicator_id=19,
        image_data="data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xffprivate-chart").decode(),
    )
    row = {"user_id": 7, "publish_to_community": 0, "review_status": "pending"}
    cursor = MagicMock()
    cursor.fetchone.side_effect = lambda: row or None
    connection = MagicMock()
    connection.cursor.return_value = cursor

    @contextmanager
    def connect():
        yield connection

    monkeypatch.setattr(indicator, "get_db_connection", connect)
    monkeypatch.setattr(indicator, "verify_token", lambda token: {
        "owner": {"user_id": 7, "_verified_user_role": "user"},
        "other": {"user_id": 8, "_verified_user_role": "user", "role": "admin"},
        "admin": {"user_id": 9, "_verified_user_role": "admin"},
    }.get(token))
    app = Flask(__name__)
    app.add_url_rule("/api/indicator/preview-images/<filename>", view_func=indicator.get_indicator_preview_image)
    return app.test_client(), url, path, row, cursor


@pytest.mark.parametrize("token", [None, "other", "expired"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_private_preview_denies_anonymous_other_users_and_invalid_sessions(preview, token, method):
    client, url, _, _, _ = preview
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    response = client.open(url, method=method, headers=headers)
    assert response.status_code == 404
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("token", ["owner", "admin"])
def test_owner_and_reviewer_can_read_private_preview_without_public_cache(preview, token):
    client, url, path, _, cursor = preview
    with client.get(url, headers={"Authorization": f"Bearer {token}"}) as response:
        assert response.status_code == 200
        assert response.data == path.read_bytes()
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "Authorization" in response.headers["Vary"]
    sql, params = cursor.execute.call_args.args
    assert params == (19, 7, url)
    assert "preview_image = ?" in sql and "is_buy" in sql


@pytest.mark.parametrize("review_status", [None, "", "approved"])
def test_public_preview_is_revoked_on_unpublish_even_for_conditional_requests(preview, review_status):
    client, url, _, row, _ = preview
    row.update(publish_to_community=1, review_status=review_status)
    with client.get(url) as response:
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
    row["publish_to_community"] = 0
    response = client.get(url, headers={"If-Modified-Since": "Wed, 09 Dec 2099 00:00:00 GMT"})
    assert response.status_code == 404


@pytest.mark.parametrize("review_status", ["pending", "rejected"])
def test_unapproved_published_previews_are_not_public(preview, review_status):
    client, url, _, row, _ = preview
    row.update(publish_to_community=1, review_status=review_status)
    assert client.get(url).status_code == 404


def test_orphan_file_is_not_public_or_accessible_to_owner(preview):
    client, url, path, row, _ = preview
    row.clear()
    assert path.exists()
    assert client.get(url, headers={"Authorization": "Bearer owner"}).status_code == 404


def test_database_failure_does_not_fall_back_to_public_file(preview):
    client, url, _, _, cursor = preview
    cursor.execute.side_effect = RuntimeError("database unavailable")
    response = client.get(url)
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"


def test_invalid_filename_never_reaches_storage_or_database(preview):
    client, _, _, _, cursor = preview
    assert client.get("/api/indicator/preview-images/other-file.jpg").status_code == 404
    cursor.execute.assert_not_called()
