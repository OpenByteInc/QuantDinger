"""Starter assets are catalog-backed and seeded only on account creation."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import oauth_service, user_service, builtin_indicators


def test_seed_is_catalog_backed_idempotent_and_tenant_scoped():
    db = sqlite3.connect(':memory:')
    db.create_function('NOW', 0, lambda: '2026-12-06')
    db.executescript('''
        CREATE TABLE qd_market_assets (id INTEGER PRIMARY KEY, market TEXT, symbol TEXT,
            is_active INTEGER, product_type TEXT);
        CREATE TABLE qd_watchlist (user_id INTEGER, asset_id INTEGER, created_at TEXT,
            updated_at TEXT, UNIQUE(user_id, asset_id));
        INSERT INTO qd_market_assets VALUES
            (1, 'Crypto', 'BTC/USDT', 1, 'crypto'),
            (2, 'Crypto', 'ETH/USDT', 0, 'crypto'),
            (3, 'Crypto', 'SOL/USDT', 1, 'stock_perpetual'),
            (4, 'USStock', 'AAPL', 1, 'usstock'),
            (5, 'HKStock', '00700', 1, 'hkstock'),
            (6, 'CNStock', '600519', 1, 'cnstock'),
            (7, 'Forex', 'EURUSD', 1, 'forex');
        INSERT INTO qd_watchlist VALUES (20, 99, 'old', 'old');
    ''')
    try:
        user_service._seed_default_watchlist(db, 10)
        user_service._seed_default_watchlist(db, 10)
        assert db.execute('SELECT asset_id FROM qd_watchlist WHERE user_id=10 ORDER BY asset_id').fetchall() == [(1,), (4,), (5,), (6,), (7,)]
        assert db.execute('SELECT asset_id FROM qd_watchlist WHERE user_id=20').fetchall() == [(99,)]
    finally:
        db.close()


def test_starter_set_has_common_assets_without_expiring_futures():
    pairs = [(market, symbol) for market, symbol, _ in user_service._DEFAULT_WATCHLIST]
    assert len(pairs) == len(set(pairs)) == 21
    assert {market for market, _ in pairs} == {'Crypto', 'USStock', 'HKStock', 'CNStock', 'Forex'}
    assert ('USStock', 'QQQ') in pairs
    assert ('Crypto', 'QQQ/USDT') not in pairs


def test_failed_seed_rolls_back_and_closes_cursor():
    db = MagicMock()
    db.cursor.return_value.execute.side_effect = RuntimeError('catalog unavailable')
    with pytest.raises(RuntimeError):
        user_service._seed_default_watchlist(db, 1)
    db.rollback.assert_called_once()
    db.cursor.return_value.close.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize('mode', ['new', 'linked', 'existing_email'])
def test_oauth_only_seeds_new_accounts(monkeypatch, mode):
    db = MagicMock()
    db.__enter__.return_value = db
    cur = db.cursor.return_value
    cur.lastrowid = 42
    user = {'id': 7, 'username': 'existing', 'role': 'user', 'status': 'active'}
    cur.fetchone.side_effect = ({'linked': [{'user_id': 7}, user], 'existing_email': [None, user], 'new': [None, None, None, None]})[mode]
    monkeypatch.setattr(oauth_service, 'get_db_connection', lambda: db)
    monkeypatch.setattr(user_service, 'get_user_service', lambda: SimpleNamespace(hash_password=lambda value: 'hash'))
    seed = MagicMock()
    monkeypatch.setattr(user_service, '_seed_default_watchlist', seed)
    monkeypatch.setattr(builtin_indicators, 'seed_builtin_indicators_for_new_user', lambda *args: None)
    monkeypatch.setenv('CREDITS_REGISTER_BONUS', '0')
    service = oauth_service.OAuthService.__new__(oauth_service.OAuthService)
    success, result = service.get_or_create_user_from_oauth({'provider': 'github', 'provider_user_id': 'test', 'email': 'test@example.test', 'name': 'Test'})
    assert success, result
    if mode == 'new':
        seed.assert_called_once_with(db, 42)
    else:
        seed.assert_not_called()


def test_password_registration_also_seeds_defaults(monkeypatch):
    db = MagicMock()
    db.__enter__.return_value = db
    db.cursor.return_value.lastrowid = 42
    monkeypatch.setattr(user_service, 'get_db_connection', lambda: db)
    monkeypatch.setattr(builtin_indicators, 'seed_builtin_indicators_for_new_user', lambda *args: None)
    seed = MagicMock()
    monkeypatch.setattr(user_service, '_seed_default_watchlist', seed)
    service = user_service.UserService()
    monkeypatch.setattr(service, 'get_user_by_username', lambda name: None)
    monkeypatch.setattr(service, 'hash_password', lambda password: 'hash')
    monkeypatch.setattr(service, 'mark_password_changed', lambda user_id: None)
    assert service.create_user(username='test-user', password='test-password') == 42
    seed.assert_called_once_with(db, 42)
