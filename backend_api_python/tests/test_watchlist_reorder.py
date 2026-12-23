from app.services.market import watchlist


class _Cursor:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.executed = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


class _Connection:
    def __init__(self, rows=None):
        self.cursor_obj = _Cursor(rows)
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.committed = True


def test_reorder_watchlist_writes_positions_in_payload_order(monkeypatch):
    conn = _Connection()
    monkeypatch.setattr(watchlist, "get_db_connection", lambda: conn)

    updated = watchlist.reorder_watchlist(7, [82, 11, 5])

    assert updated == 3
    assert conn.committed is True
    params = [params for _sql, params in conn.cursor_obj.executed]
    assert params == [(0, 7, 82, 0), (1, 7, 11, 1), (2, 7, 5, 2)]
    for sql, _params in conn.cursor_obj.executed:
        assert "WHERE user_id = ? AND asset_id = ?" in " ".join(sql.split())


def test_reorder_watchlist_drops_invalid_and_duplicate_ids(monkeypatch):
    conn = _Connection()
    monkeypatch.setattr(watchlist, "get_db_connection", lambda: conn)

    updated = watchlist.reorder_watchlist(7, ["11", 11, None, 0, -3, "abc", 5])

    assert updated == 2
    params = [params for _sql, params in conn.cursor_obj.executed]
    assert params == [(0, 7, 11, 0), (1, 7, 5, 1)]


def test_reorder_watchlist_ignores_empty_payload(monkeypatch):
    conn = _Connection()
    monkeypatch.setattr(watchlist, "get_db_connection", lambda: conn)

    assert watchlist.reorder_watchlist(7, []) == 0
    assert watchlist.reorder_watchlist(7, None) == 0
    assert conn.cursor_obj.executed == []
    assert conn.committed is False


def test_list_watchlist_orders_by_manual_position(monkeypatch):
    conn = _Connection(rows=[])
    monkeypatch.setattr(watchlist, "get_db_connection", lambda: conn)
    monkeypatch.setattr(watchlist, "active_product_contexts", lambda asset_ids: {})

    watchlist.list_watchlist(7)

    sql = " ".join(conn.cursor_obj.executed[0][0].split())
    assert "ORDER BY w.sort_order ASC NULLS LAST, w.id DESC" in sql
