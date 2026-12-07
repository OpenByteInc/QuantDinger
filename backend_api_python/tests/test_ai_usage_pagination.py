"""Statement pagination, legacy compatibility, and tenant isolation."""
from contextlib import contextmanager
import sqlite3

import pytest

from app.services import ai_token_admin as statements


@pytest.fixture
def statement_db(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE qd_ai_meter_runs(id TEXT PRIMARY KEY, user_id INTEGER, mode TEXT, feature TEXT);
        CREATE TABLE qd_ai_meter_attempts(id TEXT PRIMARY KEY, run_id TEXT, channel TEXT, model TEXT,
            response_model TEXT, usage TEXT, reserved TEXT, charged TEXT, quoted TEXT,
            state TEXT, created_at TEXT, price_snapshot TEXT);
        INSERT INTO qd_ai_meter_runs VALUES ('mine',7,'enforced','test'),('other',8,'enforced','test');
    ''')
    db.executemany('INSERT INTO qd_ai_meter_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
        (f'{i:04}', 'mine' if i <= 105 else 'other', 'test', 'model', None, None,
         '1.000000', '0.000123', '0.000123', 'settled', '2026-12-06 01:00:00', '{}')
        for i in range(1, 119)
    ])
    @contextmanager
    def connect():
        yield db
    monkeypatch.setattr(statements, 'get_db_connection', connect)
    yield db
    db.close()


def test_personal_history_has_no_fifty_record_cutoff(statement_db):
    pages = [statements.usage_statement(7, page=page, page_size=10) for page in range(1, 12)]
    assert all(page['total'] == 105 for page in pages)
    rows = [row for page in pages for row in page['items']]
    assert len(rows) == len({row['id'] for row in rows}) == 105
    assert {row['user_id'] for row in rows} == {7}
    assert rows[0]['id'] == '0105' and rows[-1]['id'] == '0001'
    assert rows[0]['charged'] == '0.000123'
    assert len(pages[-1]['items']) == 5


def test_admin_history_includes_all_users_but_zero_user_is_not_admin(statement_db):
    result = statements.usage_statement(page=2, page_size=100)
    assert result['total'] == 118 and len(result['items']) == 18
    assert statements.usage_statement(0, page=1)['total'] == 0
    assert statements.usage_statement(99, page=1)['items'] == []


@pytest.mark.parametrize('page,size,expected_page,expected_size', [
    ('bad', 'bad', 1, 10), ('-1', '0', 1, 1), ('2', '1000', 2, 100),
    ('9999999999999999999999', '20', 6, 20), (None, 50, 1, 50),
])
def test_pagination_is_bounded_and_out_of_range_pages_are_clamped(statement_db, page, size, expected_page, expected_size):
    result = statements.usage_statement(7, page=page, page_size=size)
    assert (result['page'], result['page_size']) == (expected_page, expected_size)
    assert len(result['items']) <= expected_size


def test_legacy_call_keeps_array_shape_and_limit(statement_db):
    assert len(statements.usage_statement(7)) == 50
    assert len(statements.usage_statement(7, limit=5)) == 5
    assert statements.usage_pagination_options({}) == {}
    assert statements.usage_pagination_options({'page_size': '20'}) == {'page': 1, 'page_size': '20'}
