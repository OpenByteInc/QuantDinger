"""Admin visibility must not weaken personal Agent Token ownership checks."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.routes import agent_v1
from app.routes.agent_v1 import admin
from app.services import agent_token_service as service
from app.utils import auth


@pytest.fixture(autouse=True)
def identities(monkeypatch):
    identities = {"admin-jwt": (42, "admin"), "user-jwt": (7, "user"), "viewer-jwt": (8, "viewer")}

    def verify(token):
        if token not in identities:
            return None
        user_id, role = identities[token]
        return {"user_id": user_id, "_verified_user_role": role, "_verified_username": role}

    monkeypatch.setattr(auth, "verify_token", verify)
    monkeypatch.setattr(agent_v1, "is_agent_gateway_enabled", lambda: True)


def headers(token="admin-jwt"):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("method,path", [
    ("get", "/admin/tokens"), ("get", "/admin/audit"),
    ("delete", "/admin/tokens/3"), ("post", "/admin/tokens"),
])
@pytest.mark.parametrize("token,status", [("user-jwt", 403), ("viewer-jwt", 403), ("qd_agent_test_only", 401), (None, 401)])
def test_admin_operations_reject_non_admins_before_query(client, monkeypatch, method, path, token, status):
    def forbidden(*args, **kwargs):
        pytest.fail("Unauthorized request reached the admin service")
    for name in ("list_admin_agent_records", "revoke_admin_agent_token", "issue_agent_token"):
        monkeypatch.setattr(admin, name, forbidden)
    response = getattr(client, method)("/api/agent/v1" + path, headers=headers(token) if token else {})
    assert response.status_code == status


@pytest.mark.parametrize("query", ["page=0", "page=no", "page_size=-1", "user_id=0", "user_id=no", "search=" + "a" * 201])
def test_invalid_filters_are_rejected(client, monkeypatch, query):
    monkeypatch.setattr(admin, "list_admin_agent_records", lambda *a, **kw: pytest.fail("Invalid filter reached SQL"))
    assert client.get("/api/agent/v1/admin/tokens?" + query, headers=headers()).status_code == 400


def test_pagination_and_legacy_array_contract(client, monkeypatch):
    calls = []
    def listing(kind, **kwargs):
        calls.append((kind, kwargs))
        return {"items": [{"id": 3, "user_id": 8, "username": "bob"}], "page": kwargs["page"], "page_size": kwargs["page_size"], "total": 3}
    monkeypatch.setattr(admin, "list_admin_agent_records", listing)
    response = client.get("/api/agent/v1/admin/tokens?page=2&page_size=999&user_id=8&search=bob", headers=headers()).get_json()
    assert response["data"][0]["user_id"] == 8
    assert response["pagination"] == {"page": 2, "page_size": 500, "total": 3}
    assert calls[-1] == ("tokens", {"page": 2, "page_size": 500, "user_id": 8, "search": "bob"})
    client.get("/api/agent/v1/admin/tokens", headers=headers())
    assert calls[-1][1]["page_size"] is None
    client.get("/api/agent/v1/admin/audit?limit=30", headers=headers())
    assert calls[-1][1]["page_size"] == 30
    client.get("/api/agent/v1/admin/audit?limit=30&page_size=10", headers=headers())
    assert calls[-1][1]["page_size"] == 10


@pytest.fixture
def postgres(monkeypatch):
    dsn = os.getenv("TEST_AGENT_ADMIN_DSN")
    if not dsn:
        pytest.skip("Set TEST_AGENT_ADMIN_DSN to an isolated PostgreSQL test database")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    raw = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        init = (Path(__file__).resolve().parents[1] / "migrations/init.sql").read_text(encoding="utf-8")
        with raw.cursor() as cur:
            cur.execute("CREATE TEMP TABLE qd_users (id integer PRIMARY KEY, username text)")
            cur.execute("INSERT INTO qd_users VALUES (42, 'admin'), (7, 'alice'), (8, 'bob')")
            for table in ("qd_agent_tokens", "qd_agent_audit"):
                start = init.index(f"CREATE TABLE IF NOT EXISTS {table} (")
                ddl = init[start:init.index("\n);", start) + 3].replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE")
                cur.execute(ddl)
            cur.execute("""
                INSERT INTO qd_agent_tokens (id, user_id, name, token_prefix, token_hash, status, expires_at)
                VALUES (1,42,'research','prefix1','secret-hash1','active',NULL),
                       (2,7,'research','prefix2','secret-hash2','active',CURRENT_TIMESTAMP - INTERVAL '1 day'),
                       (3,8,'research','prefix3','secret-hash3','active',NULL),
                       (4,7,'literal%_bot','prefix4','secret-hash4','revoked',NULL)
            """)
            cur.execute("""
                INSERT INTO qd_agent_audit (user_id, agent_token_id, agent_name, route, method, scope_class, status_code, request_summary)
                VALUES (42,1,'research','/api/agent/v1/whoami','GET','R',200,'{"secret":"private"}'),
                       (7,2,'research','/api/agent/v1/whoami','GET','R',200,'{}'),
                       (8,3,'research','/api/agent/v1/whoami','GET','R',403,'{}'),
                       (999,NULL,'deleted-owner','/api/agent/v1/whoami','GET','R',401,'{}')
            """)
        raw.commit()

        @contextmanager
        def connection():
            try:
                yield SimpleNamespace(cursor=raw.cursor, commit=raw.commit)
            except Exception:
                raw.rollback()
                raise

        monkeypatch.setattr(service, "get_db_connection", connection)
        monkeypatch.setattr(service, "ensure_agent_gateway_schema", lambda: None)
        yield raw
    finally:
        raw.close()


@pytest.mark.parametrize("kind", ["tokens", "audit"])
def test_admin_sees_all_owners_with_real_pagination(client, postgres, kind):
    path = f"/api/agent/v1/admin/{kind}"
    first = client.get(path + "?page=1&page_size=2", headers=headers()).get_json()
    second = client.get(path + "?page=2&page_size=2", headers=headers()).get_json()
    assert first["pagination"]["total"] == second["pagination"]["total"] == 4
    rows = first["data"] + second["data"]
    assert [r["id"] for r in rows] == [4, 3, 2, 1]
    assert {r["user_id"] for r in rows} >= {42, 7, 8}
    assert rows[-1]["username"] == "admin"
    for row in rows:
        assert not {"token", "token_hash", "request_summary", "response_summary"} & row.keys()
    if kind == "tokens":
        assert rows[2]["status"] == "expired"
        assert rows[0]["status"] == "revoked"
    else:
        assert rows[0]["username"] is None
    beyond = client.get(path + "?page=9&page_size=2", headers=headers()).get_json()
    assert beyond["data"] == [] and beyond["pagination"]["total"] == 4


@pytest.mark.parametrize("kind", ["tokens", "audit"])
def test_admin_owner_and_literal_search_filters(client, postgres, kind):
    path = f"/api/agent/v1/admin/{kind}"
    for search in ("BOB", "8"):
        data = client.get(path, query_string={"search": search}, headers=headers()).get_json()
        assert data["pagination"]["total"] == 1
        assert data["data"][0]["user_id"] == 8
    rows = client.get(path + "?user_id=7&search=research", headers=headers()).get_json()["data"]
    assert len(rows) == 1 and rows[0]["user_id"] == 7
    for query in ("' OR 1=1 --", "not-found"):
        assert client.get(path, query_string={"search": query}, headers=headers()).get_json()["data"] == []
    literal = client.get(path, query_string={"search": "%_"}, headers=headers()).get_json()["data"]
    assert len(literal) == (1 if kind == "tokens" else 0)


@pytest.mark.parametrize("token,expected", [("user-jwt", [4, 2]), ("admin-jwt", [1])])
def test_personal_list_and_revoke_stay_owner_scoped(client, postgres, token, expected):
    rows = client.get("/api/agent/v1/me/tokens?user_id=8", headers=headers(token)).get_json()["data"]
    assert [row["id"] for row in rows] == expected
    audit = client.get("/api/agent/v1/me/audit?user_id=8", headers=headers(token)).get_json()["data"]
    assert len(audit) == 1 and audit[0]["id"] == (2 if token == "user-jwt" else 1)
    denied = client.delete("/api/agent/v1/me/tokens/3", headers=headers(token))
    assert denied.status_code == 404
    with postgres.cursor() as cur:
        cur.execute("SELECT status FROM qd_agent_tokens WHERE id=3")
        assert cur.fetchone()["status"] == "active"
    assert client.delete(f"/api/agent/v1/me/tokens/{expected[0]}", headers=headers(token)).status_code == 200


def test_admin_can_revoke_another_owners_token(client, postgres):
    response = client.delete("/api/agent/v1/admin/tokens/3", headers=headers())
    assert response.status_code == 200
    with postgres.cursor() as cur:
        cur.execute("SELECT status FROM qd_agent_tokens WHERE id=3")
        assert cur.fetchone()["status"] == "revoked"
    assert client.delete("/api/agent/v1/admin/tokens/99999", headers=headers()).status_code == 404


def test_admin_list_openapi_documents_scope_and_pagination():
    root = Path(__file__).resolve().parents[2]
    spec = json.loads((root / "docs/agent/agent-openapi.json").read_text(encoding="utf-8"))
    for kind in ("tokens", "audit"):
        operation = spec["paths"][f"/api/agent/v1/admin/{kind}"]["get"]
        assert operation["security"] == [{"HumanJWT": []}]
        expected = {"page", "page_size", "search", "user_id", "scope"}
        expected.update({"status", "paper_only"} if kind == "tokens" else {"method", "result"})
        assert expected <= {p["name"] for p in operation["parameters"]}
        props = operation["responses"]["200"]["content"]["application/json"]["schema"]["properties"]
        assert props["data"]["type"] == "array"
        assert {"user_id", "username"} <= props["data"]["items"]["properties"].keys()
        assert {"total", "page", "page_size"} <= props["pagination"]["properties"].keys()


@pytest.mark.parametrize("kind,query", [
    ("tokens", {"scope": "R,W"}), ("audit", {"scope": "X"}),
    ("tokens", {"status": "deleted"}), ("tokens", {"paper_only": "yes"}),
    ("audit", {"method": "get"}), ("audit", {"result": "200"}),
    ("audit", {"scope": "' OR 1=1 --"}), ("tokens", {"status": "active'--"}),
])
def test_invalid_type_filters_do_not_reach_sql(client, monkeypatch, kind, query):
    monkeypatch.setattr(admin, "list_admin_agent_records", lambda *a, **kw: pytest.fail("Invalid filter reached SQL"))
    response = client.get(f"/api/agent/v1/admin/{kind}", query_string=query, headers=headers())
    assert response.status_code == 400


@pytest.fixture
def filtered_postgres(postgres):
    with postgres.cursor() as cur:
        cur.execute("UPDATE qd_agent_tokens SET scopes='R,W,B,N,C,T' WHERE id=1")
        cur.execute("UPDATE qd_agent_tokens SET scopes='R,B' WHERE id=2")
        cur.execute("UPDATE qd_agent_tokens SET scopes='T', paper_only=false WHERE id=3")
        cur.execute("UPDATE qd_agent_tokens SET paper_only=false WHERE id=4")
        cur.execute("UPDATE qd_agent_audit SET scope_class='W', method='POST', status_code=201, route='/api/agent/v1/strategy-sources' WHERE id=2")
        cur.execute("UPDATE qd_agent_audit SET scope_class='B', method='POST', status_code=429, route='/api/agent/v1/backtest/run' WHERE id=3")
        cur.execute("UPDATE qd_agent_audit SET scope_class='T', method='PATCH', status_code=503 WHERE id=4")
    postgres.commit()
    return postgres


@pytest.mark.parametrize("kind,query,ids", [
    ("tokens", {"scope": "R"}, [4, 2, 1]),
    ("tokens", {"scope": "B"}, [2, 1]),
    ("tokens", {"scope": "C"}, [1]),
    ("tokens", {"scope": "N", "status": "active"}, [1]),
    ("tokens", {"status": "expired"}, [2]),
    ("tokens", {"status": "active"}, [3, 1]),
    ("tokens", {"status": "revoked", "paper_only": "false"}, [4]),
    ("tokens", {"scope": "T", "status": "active", "paper_only": "false", "search": "bob"}, [3]),
    ("tokens", {"scope": "T", "status": "active", "paper_only": "true"}, [1]),
    ("tokens", {"scope": "B", "user_id": 8}, []),
    ("audit", {"method": "POST"}, [3, 2]),
    ("audit", {"scope": "B", "method": "POST", "result": "429", "search": "backtest/run"}, [3]),
    ("audit", {"result": "4xx"}, [3]),
    ("audit", {"result": "5xx"}, [4]),
    ("audit", {"result": "2xx"}, [2, 1]),
    ("audit", {"result": "3xx"}, []),
    ("audit", {"method": "GET", "scope": "T"}, []),
    ("audit", {"scope": "W", "user_id": 7, "search": "strategy-sources"}, [2]),
    ("audit", {"search": "api/agent/v1/%"}, []),
])
def test_filters_match_count_and_pages_in_postgres(client, filtered_postgres, kind, query, ids):
    actual = []
    for page in range(1, len(ids) + 2):
        response = client.get(f"/api/agent/v1/admin/{kind}",
                              query_string={**query, "page": page, "page_size": 1}, headers=headers())
        assert response.status_code == 200
        payload = response.get_json()
        assert payload["pagination"]["total"] == len(ids)
        actual.extend(row["id"] for row in payload["data"])
    assert actual == ids
